"""Spec tests for the two-bench sealed-forecast trial-swap ledger.

The rules under test (两台试换等候预测):

* forecasts are sealed before a round scores and retries never overwrite;
* a round scores only after both benches' actuals arrive;
* a swap needs >= 4 common blind rounds and strict MAE improvement on both
  benches;
* after one candidate takes over, the other candidates pair with the successor
  and pre-swap common rounds still count;
* concurrent swaps are judged against the model actually displaced and every
  decision carries a readable pairing basis.

Only ``src.domain.trial`` (standard library) is exercised; no PostgreSQL or
Redis is needed.  Run from ``backend/``::

    /opt/solo2611/python/bin/pytest tests/test_trial_swap.py -v
    python -m unittest tests.test_trial_swap -v
"""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from src.domain import trial as t


def make_rounds(ledger, scenario, models=None, seal_order=None):
    """Seal every model on every round then record both benches' actuals.

    ``scenario`` maps round_id -> {"actual": {bench: minutes},
    "preds": {model_id: {bench: minutes}}}.
    """
    models = models or []
    for round_id, spec in scenario.items():
        for model_id in seal_order or models:
            ledger.seal_forecast(round_id, model_id, spec["preds"][model_id])
        for bench, value in spec["actual"].items():
            ledger.record_actual(round_id, bench, value)


def improving_scenario(n_rounds=6, *, seed=0, second_candidate=False):
    """Craft rounds where C1 beats incumbent M0 on both benches with margin."""
    scenario = {}
    for i in range(1, n_rounds + 1):
        actual = {"copper": 20.0 + i + seed * 0.1, "tin": 10.0 + i * 0.5}
        m0 = {"copper": 5.0 + i * 0.2, "tin": 2.0 + i * 0.1}
        c1 = {"copper": actual["copper"] + 0.3, "tin": actual["tin"] - 0.2}
        preds = {"M0": m0, "C1": c1}
        if second_candidate:
            preds["C2"] = {b: actual[b] + 2.0 for b in actual}
        scenario[f"r{i}"] = {"actual": actual, "preds": preds}
    return scenario


class SealingTests(unittest.TestCase):
    def test_seal_is_content_addressed_and_retry_is_idempotent(self):
        ledger = t.TrialLedger()
        first = ledger.seal_forecast(
            "r1", "M0", {"copper": 20.0, "tin": 12.0},
            input_digest="abc", sealed_at="2026-12-04T08:00:00+00:00",
        )
        self.assertFalse(first["idempotent_replay"])
        self.assertEqual(len(first["seal_digest"]), 64)

        retry = ledger.seal_forecast(
            "r1", "M0", {"tin": 12.0, "copper": 20.0},  # same content, reordered
            input_digest="abc", sealed_at="2026-12-04T08:05:00+00:00",
        )
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["seal_id"], first["seal_id"])
        self.assertEqual(retry["sealed_at"], first["sealed_at"])  # original seal kept

    def test_different_retry_payload_conflicts_and_never_overwrites(self):
        ledger = t.TrialLedger()
        ledger.seal_forecast("r1", "M0", {"copper": 20.0, "tin": 12.0})
        with self.assertRaises(t.SealConflict):
            ledger.seal_forecast("r1", "M0", {"copper": 21.0, "tin": 12.0})
        stored = ledger.seals[("r1", "M0")]
        self.assertEqual(stored["predictions"], {"copper": 20.0, "tin": 12.0})

    def test_idempotency_key_cannot_be_reused_for_another_seal(self):
        ledger = t.TrialLedger()
        ledger.seal_forecast("r1", "M0", {"copper": 1.0, "tin": 2.0}, request_key="k1")
        with self.assertRaises(t.SealConflict):
            ledger.seal_forecast("r2", "M0", {"copper": 1.0, "tin": 2.0}, request_key="k1")

    def test_seal_requires_both_benches_and_finite_values(self):
        ledger = t.TrialLedger()
        with self.assertRaises(t.TrialRuleError):
            ledger.seal_forecast("r1", "M0", {"copper": 20.0})
        with self.assertRaises(t.TrialRuleError):
            ledger.seal_forecast("r1", "M0", {"copper": float("nan"), "tin": 2.0})
        with self.assertRaises(t.TrialRuleError):
            t.TrialLedger(benches=("copper", "copper"))


class ScoringTests(unittest.TestCase):
    def test_round_scores_only_after_both_bench_actuals(self):
        ledger = t.TrialLedger()
        ledger.seal_forecast("r1", "M0", {"copper": 18.0, "tin": 9.0})
        first = ledger.record_actual("r1", "copper", 20.0)
        self.assertFalse(first["scoring"]["scored"])
        self.assertEqual(first["scoring"]["missing_benches"], ["tin"])
        self.assertEqual(ledger.scores, {})

        second = ledger.record_actual("r1", "tin", 10.0)
        self.assertTrue(second["scoring"]["scored"])
        score_keys = {(s["model_id"], s["bench"]) for s in second["scoring"]["scores"]}
        self.assertEqual(score_keys, {("M0", "copper"), ("M0", "tin")})
        copper = next(s for s in second["scoring"]["scores"] if s["bench"] == "copper")
        self.assertAlmostEqual(copper["abs_error_minutes"], 2.0, places=6)

    def test_actual_conflict_does_not_overwrite(self):
        ledger = t.TrialLedger()
        ledger.record_actual("r1", "copper", 20.0)
        with self.assertRaises(t.ActualConflict):
            ledger.record_actual("r1", "copper", 21.0)
        self.assertEqual(ledger.actuals[("r1", "copper")]["wait_minutes"], 20.0)

    def test_sealing_closed_after_actuals_unless_replaying(self):
        ledger = t.TrialLedger()
        ledger.seal_forecast("r1", "M0", {"copper": 1.0, "tin": 2.0})
        ledger.record_actual("r1", "copper", 20.0)
        # A brand-new model sealing after the first actual is rejected...
        with self.assertRaises(t.TrialRuleError):
            ledger.seal_forecast("r1", "C9", {"copper": 1.0, "tin": 2.0})
        # ...but retrying the existing sealed forecast still returns it.
        replay = ledger.seal_forecast("r1", "M0", {"copper": 1.0, "tin": 2.0})
        self.assertTrue(replay["idempotent_replay"])

    def test_payload_normalizers_accept_alias_spellings(self):
        benches = ("copper", "tin")
        seal = t.normalize_seal_payload({
            "slot": "w7", "window_index": 7, "model": "arima-o2",
            "forecast": {"copper": {"wait_minutes": 11.5}, "tin": 8.25},
            "history": {"copper": [1, 2]},
        }, benches)
        self.assertEqual(seal["round_id"], "w7")
        self.assertEqual(seal["window_index"], 7)
        self.assertEqual(seal["model_id"], "arima-o2")
        self.assertEqual(seal["predictions"], {"copper": 11.5, "tin": 8.25})
        self.assertEqual(len(seal["input_digest"]), 64)

        actual = t.normalize_actual_payload(
            {"window": 9, "machine": "tin", "actual_minutes": 13.0}, benches)
        self.assertEqual(actual["round_id"], "9")
        self.assertEqual(actual["bench"], "tin")
        self.assertEqual(actual["wait_minutes"], 13.0)


class GateTests(unittest.TestCase):
    def test_four_common_rounds_and_both_benches_improved_swaps(self):
        ledger = t.TrialLedger(incumbent="M0", candidates=["C1"])
        scenario = improving_scenario(6)
        make_rounds(ledger, scenario, models=["M0", "C1"])
        evaluation = ledger.pairing_evaluation("C1", "M0")
        self.assertEqual(evaluation["common_round_count"], 6)
        self.assertTrue(evaluation["common_rounds_ok"])
        self.assertTrue(evaluation["eligible"])
        for bench in ("copper", "tin"):
            entry = evaluation["per_bench"][bench]
            self.assertTrue(entry["improved"])
            self.assertLess(entry["mae_candidate_minutes"], entry["mae_incumbent_minutes"])

        decision = ledger.propose_swap("C1", actor_id="analyst-1", reason="dual-bench MAE down")
        self.assertEqual(decision["displaced_model_id"], "M0")
        self.assertEqual(decision["candidate_model_id"], "C1")
        self.assertEqual(ledger.incumbent_id, "C1")
        # The read-back basis carries the pairing evidence at decision time.
        basis = ledger.get_swap(decision["swap_id"])
        self.assertEqual(basis["basis"]["pairing_key"], "C1__vs__M0")
        self.assertEqual(basis["common_round_ids"], [f"r{i}" for i in range(1, 7)])
        self.assertEqual(len(basis["evidence"]), 6)
        self.assertIn("candidate_seal_digest", basis["evidence"][0]["copper"])

    def test_exactly_four_common_rounds_is_enough(self):
        ledger = t.TrialLedger(incumbent="M0", candidates=["C1"])
        scenario = improving_scenario(4)
        make_rounds(ledger, scenario, models=["M0", "C1"])
        evaluation = ledger.pairing_evaluation("C1", "M0")
        self.assertEqual(evaluation["common_round_count"], 4)
        self.assertTrue(evaluation["eligible"])

    def test_three_common_rounds_rejected(self):
        ledger = t.TrialLedger(incumbent="M0", candidates=["C1"])
        make_rounds(ledger, improving_scenario(3), models=["M0", "C1"])
        evaluation = ledger.pairing_evaluation("C1", "M0")
        self.assertFalse(evaluation["eligible"])
        self.assertIn("insufficient_common_rounds", evaluation["blockers"])
        with self.assertRaises(t.SwapGateRejected) as ctx:
            ledger.propose_swap("C1")
        self.assertEqual(ctx.exception.evaluation["common_round_count"], 3)
        self.assertEqual(ledger.incumbent_id, "M0")  # nothing changed

    def test_improvement_on_only_one_bench_rejected(self):
        ledger = t.TrialLedger(incumbent="M0", candidates=["C1"])
        for i in range(4):
            r = f"r{i}"
            actual = {"copper": 20.0, "tin": 10.0}
            # Copper: candidate much better. Tin: candidate worse.
            ledger.seal_forecast(r, "M0", {"copper": 5.0, "tin": 10.0})
            ledger.seal_forecast(r, "C1", {"copper": 20.0, "tin": 12.0})
            for bench, value in actual.items():
                ledger.record_actual(r, bench, value)
        evaluation = ledger.pairing_evaluation("C1", "M0")
        self.assertFalse(evaluation["eligible"])
        self.assertIn("mae_not_decreased:tin", evaluation["blockers"])
        self.assertTrue(evaluation["per_bench"]["copper"]["improved"])
        self.assertFalse(evaluation["per_bench"]["tin"]["improved"])

    def test_tie_mae_is_not_a_decrease(self):
        ledger = t.TrialLedger(incumbent="M0", candidates=["C1"])
        for i in range(4):
            r = f"r{i}"
            ledger.seal_forecast(r, "M0", {"copper": 10.0, "tin": 10.0})
            ledger.seal_forecast(r, "C1", {"copper": 10.0, "tin": 10.0})
            for bench in ("copper", "tin"):
                ledger.record_actual(r, bench, 20.0)
        evaluation = ledger.pairing_evaluation("C1", "M0")
        self.assertFalse(evaluation["eligible"])
        self.assertTrue(all(not e["improved"] for e in evaluation["per_bench"].values()))

    def test_missing_seal_breaks_common_round_intersection(self):
        ledger = t.TrialLedger(incumbent="M0", candidates=["C1"])
        scenario = improving_scenario(5)
        for round_id, spec in scenario.items():
            ledger.seal_forecast(round_id, "M0", spec["preds"]["M0"])
            if round_id != "r5":  # C1 absent on one round
                ledger.seal_forecast(round_id, "C1", spec["preds"]["C1"])
            for bench, value in spec["actual"].items():
                ledger.record_actual(round_id, bench, value)
        evaluation = ledger.pairing_evaluation("C1", "M0")
        self.assertEqual(evaluation["common_round_ids"], ["r1", "r2", "r3", "r4"])
        self.assertEqual(evaluation["common_round_count"], 4)
        self.assertTrue(evaluation["eligible"])


class PairingLineageTests(unittest.TestCase):
    def test_second_candidate_pairs_with_successor_and_pre_swap_rounds_count(self):
        """The spec's central lineage rule, end to end on one ledger."""
        ledger = t.TrialLedger(incumbent="M0", candidates=["C1", "C2"])
        scenario = improving_scenario(5, second_candidate=True)
        make_rounds(ledger, scenario, models=["M0", "C1", "C2"])

        first = ledger.propose_swap("C1")
        self.assertEqual(first["displaced_model_id"], "M0")

        # C2's comparison target is now the successor C1; the five rounds
        # sealed before the swap (when C1 was still a candidate) are common.
        evaluation = ledger.pairing_evaluation("C2", "C1")
        self.assertEqual(evaluation["incumbent_model_id"], "C1")
        self.assertEqual(evaluation["common_round_count"], 5)
        # C2 predictions sit +2 from actuals while C1 is within ~0.3 -> C2 loses.
        self.assertFalse(evaluation["eligible"])
        with self.assertRaises(t.SwapGateRejected) as ctx:
            ledger.propose_swap("C2")
        self.assertEqual(ctx.exception.evaluation["incumbent_model_id"], "C1")
        self.assertEqual(ledger.incumbent_id, "C1")

        # Now make a fresh ledger where C2 genuinely beats C1 on the same
        # pre-swap sealed rounds and the second swap records C1 as displaced.
        ledger2 = t.TrialLedger(incumbent="M0", candidates=["C1", "C2"])
        for i in range(5):
            r = f"r{i + 1}"
            actual = {"copper": 20.0 + i, "tin": 10.0 + i}
            m0 = {"copper": 4.0, "tin": 1.0}
            c1 = {"copper": actual["copper"] + 1.5, "tin": actual["tin"] + 1.5}
            c2 = {"copper": actual["copper"] + 0.1, "tin": actual["tin"] - 0.1}
            for model_id, preds in (("M0", m0), ("C1", c1), ("C2", c2)):
                ledger2.seal_forecast(r, model_id, preds)
            for bench, value in actual.items():
                ledger2.record_actual(r, bench, value)
        swap_c1 = ledger2.propose_swap("C1")
        swap_c2 = ledger2.propose_swap("C2")
        self.assertEqual(swap_c1["displaced_model_id"], "M0")
        self.assertEqual(swap_c2["displaced_model_id"], "C1")
        self.assertEqual(swap_c2["basis"]["pairing_key"], "C2__vs__C1")
        self.assertEqual(swap_c2["common_round_count"], 5)
        self.assertEqual(ledger2.incumbent_id, "C2")
        # Read-back of both historical pairing bases survives.
        self.assertEqual(
            [s["pairing_key"] for s in ledger2.list_swaps()],
            ["C1__vs__M0", "C2__vs__C1"],
        )
        readback = ledger2.require_swap(swap_c1["swap_id"])
        self.assertEqual(readback["evaluation"]["incumbent_model_id"], "M0")
        self.assertEqual(len(readback["evidence"]), 5)

    def test_swap_request_idempotency_replays_decision(self):
        ledger = t.TrialLedger(incumbent="M0", candidates=["C1"])
        make_rounds(ledger, improving_scenario(4), models=["M0", "C1"])
        first = ledger.propose_swap("C1", request_key="swap-key-1")
        # C1 is now incumbent; replaying the same key returns the original swap
        # instead of attempting (and failing) to swap the incumbent again.
        replay = ledger.propose_swap("C1", request_key="swap-key-1")
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["swap_id"], first["swap_id"])
        self.assertEqual(len(ledger.list_swaps()), 1)


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_swaps_always_chain_on_actual_displaced_model(self):
        ledger = t.TrialLedger(incumbent="M0", candidates=["A", "B"])
        for i in range(6):
            r = f"r{i}"
            actual = {"copper": 20.0 + i, "tin": 10.0 + i}
            # M0 is poor; A is perfect; B has a constant +2 error.
            for model_id, preds in (
                ("M0", {"copper": 5.0, "tin": 2.0}),
                ("A", dict(actual)),
                ("B", {"copper": actual["copper"] + 2.0, "tin": actual["tin"] + 2.0}),
            ):
                ledger.seal_forecast(r, model_id, preds)
            for bench, value in actual.items():
                ledger.record_actual(r, bench, value)

        barrier = threading.Barrier(2)

        def attempt(candidate):
            barrier.wait()
            try:
                decision = ledger.propose_swap(candidate, request_key=f"concurrent-{candidate}")
                return {"outcome": "swapped", "candidate": candidate,
                        "displaced": decision["displaced_model_id"], "swap_id": decision["swap_id"]}
            except t.SwapGateRejected as error:
                return {"outcome": "rejected", "candidate": candidate,
                        "incumbent_at_commit": error.evaluation["incumbent_model_id"]}

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ["A", "B"]))

        # Whatever the lock acquisition order, the append-only swap chain must be
        # consistent: first displacement is M0; every later swap displaces the
        # previous swap's candidate; the final incumbent matches the last swap.
        swaps = ledger.list_swaps()
        self.assertGreaterEqual(len(swaps), 1)
        expected_previous = "M0"
        for summary in swaps:
            self.assertEqual(summary["displaced_model_id"], expected_previous)
            expected_previous = summary["candidate_model_id"]
        self.assertEqual(ledger.incumbent_id, expected_previous)

        outcomes = {(r["candidate"]): r for r in results}
        if len(swaps) == 2:
            # Weaker B won the race against M0 first, then perfect A displaced B.
            self.assertEqual([s["candidate_model_id"] for s in swaps], ["B", "A"])
            self.assertEqual(swaps[1]["displaced_model_id"], "B")
        else:
            # Perfect A won first; B then pairs with A and must be rejected.
            self.assertEqual(len(swaps), 1)
            self.assertEqual(swaps[0]["candidate_model_id"], "A")
            self.assertEqual(outcomes["B"]["outcome"], "rejected")
            self.assertEqual(outcomes["B"]["incumbent_at_commit"], "A")
        # The threaded calls never corrupted the sealed facts.
        self.assertEqual(ledger.seal_count, 18)


class ReplayTests(unittest.TestCase):
    def test_replay_ledger_from_observation_rows_and_auto_swap(self):
        rows = []
        for bench, base, phi_noise in (("copper", 20.0, 0.0), ("tin", 12.0, 0.0)):
            for window in range(12):
                rows.append({
                    "id": f"{bench}-{window:03d}", "bench": bench, "window_index": window,
                    "helper_available": 1, "wait_minutes": base + (window % 3), "observed": 1,
                })
        ledger = t.replay_ledger(
            rows,
            predictors={"M0": "last_value", "C1": "trailing_mean_3"},
            incumbent="M0", auto_swap=False,
        )
        self.assertEqual(ledger.round_count, 12)
        self.assertEqual(len(ledger.seals), 24)
        self.assertEqual(len(ledger.scored_rounds), 12)
        # Every seal used only prior windows: round 0 history is empty -> 0.
        self.assertEqual(ledger.seals[("0", "M0")]["predictions"], {"copper": 0.0, "tin": 0.0})
        overview = ledger.overview()
        self.assertIn("C1", overview["candidate_evaluations"])

        auto = t.replay_ledger(
            rows,
            predictors={"M0": "last_value", "C1": "trailing_mean_3"},
            incumbent="M0", auto_swap=True,
        )
        # On this flat-ish series the trailing mean can beat persistence on
        # some benches; every committed swap must carry an eligible basis.
        for swap in auto.swaps:
            self.assertTrue(swap["basis"]["eligible"])
            self.assertEqual(swap["rule_version"], t.RULE_VERSION)


if __name__ == "__main__":
    unittest.main()
