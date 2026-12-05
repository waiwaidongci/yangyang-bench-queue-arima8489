"""Two-bench trial replacement of waiting-time forecasting models.

Protocol encoded here (the handoff specification for 两台试换等候预测):

1. Before each round (档) opens, every model forecasts the two practice benches
   using only actuals that have already arrived.  The forecast is *sealed*
   (append-only, content-addressed).  A retry of the same seal returns the
   original record; a different payload for the same ``(round, model)`` is a
   conflict and must never overwrite the sealed forecast.
2. A round is scored only once **both benches'** actuals have arrived.  Scores
   are immutable absolute errors per ``(round, model, bench)``.
3. A candidate replaces the incumbent only when the pair has at least
   ``MIN_COMMON_ROUNDS`` (4) common blind rounds -- rounds where both models
   hold sealed forecasts and both benches have scored actuals -- and the
   candidate's mean absolute error is strictly lower on **both** benches.
4. If one candidate takes over the incumbent first, every remaining candidate
   is paired against the successor.  Common blind rounds sealed before the
   version change remain counted for the new pair whenever both models sealed
   them (the intersection of sealed rounds is timeline-independent).
5. Concurrent swap proposals serialize on the ledger lock and are always judged
   against the incumbent actually displaced at commit time.  Every swap stores
   the full pairing basis (common round ids, per-bench MAEs, per-round errors
   and seal digests) so the decision is readable back later.

The module is pure Python (standard library only) so the rules can be unit
tested without PostgreSQL or Redis.  The HTTP/PostgreSQL layer in
``src/services/trials.py`` reuses :func:`evaluate_pairing` and the
normalizers/digests below.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

#: The specification fixes the minimum number of common blind rounds to four.
MIN_COMMON_ROUNDS = 4

#: Rule version stamped on every swap basis so read-back can name the rule set.
RULE_VERSION = "two-bench-sealed-mae-v1"

#: Actual waiting minutes are registered in [0, 180] (see contract.Observation).
ACTUAL_MIN_MINUTES = 0.0
ACTUAL_MAX_MINUTES = 180.0
#: Sealed forecasts are non-negative waits; a generous sanity ceiling keeps
#: malformed payloads out without rejecting legitimate ARIMA extrapolations.
FORECAST_MAX_MINUTES = 1800.0

DEFAULT_BENCHES: tuple[str, str] = ("copper", "tin")
DEFAULT_INCUMBENT = "persistence-v1"

# ---------------------------------------------------------------------------
# Error types
# ---------------------------------------------------------------------------


class TrialRuleError(ValueError):
    """Base class for trial-ledger rule violations."""


class SealConflict(TrialRuleError):
    """A sealed forecast key was reused with different content."""


class ActualConflict(TrialRuleError):
    """An actual value for an existing ``(round, bench)`` differs."""


class RoundIncomplete(TrialRuleError):
    """Scoring was requested before both benches' actuals arrived."""


class SwapGateRejected(TrialRuleError):
    """A swap proposal failed the common-round / dual-bench MAE gate."""

    def __init__(self, evaluation: dict[str, Any]):
        self.evaluation = evaluation
        blockers = ", ".join(evaluation.get("blockers") or ["gate_not_met"])
        super().__init__(f"Swap gate not met for {evaluation.get('candidate_model_id')}: {blockers}")


# ---------------------------------------------------------------------------
# Canonicalization and content digests
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    """Deterministic JSON encoding used for seal identities and digests."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    )


def content_digest(value: Any) -> str:
    """SHA-256 of the canonical JSON representation."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def round6(value: float) -> float:
    """Round statistics to six decimals, matching ``src.domain.numeric``."""
    return round(float(value), 6)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def coerce_timestamp(value: Any) -> str:
    if value is None:
        return now_iso()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def finite_number(value: Any, *, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise TrialRuleError(f"{field} must be a number of minutes.") from exc
    if not math.isfinite(result):
        raise TrialRuleError(f"{field} must be finite.")
    return result


# ---------------------------------------------------------------------------
# Wire-payload normalization (several spellings are accepted, like the rest of
# the project's contract layer)
# ---------------------------------------------------------------------------

ROUND_ID_KEYS = (
    "round_id", "round_ref", "round_code", "round", "slot_id", "slot_ref",
    "slot", "slot_index", "dang", "档", "round_no",
)
WINDOW_INDEX_KEYS = (
    "window_index", "window", "window_idx", "window_no", "slot_window", "window_position",
)
MODEL_ID_KEYS = (
    "model_id", "model", "model_name", "model_key", "model_version", "version",
    "candidate_model_id", "candidate_id", "candidate", "forecast_model", "model_ref",
)
BENCH_KEYS = ("bench", "bench_id", "bench_name", "machine", "machine_id", "machine_name", "台", "benchmark")
PREDICTION_MAP_KEYS = (
    "predictions", "prediction_map", "forecast", "forecasts", "prediction",
    "predicted", "predicted_values", "values", "estimates", "expected_wait_minutes",
    "forecast_wait_minutes",
)
PREDICTION_VALUE_KEYS = (
    "wait_minutes", "predicted", "prediction", "forecast", "value", "expected_wait_minutes",
    "estimate", "minutes",
)
ACTUAL_VALUE_KEYS = (
    "wait_minutes", "actual", "actual_minutes", "actual_wait_minutes",
    "observed_wait_minutes", "measured_wait_minutes", "registered_wait_minutes",
    "actual_value", "value", "minutes",
)
BENCH_LIST_KEYS = ("benches", "bench_ids", "bench_list", "machines", "machine_ids", "两台")
CANDIDATE_KEYS = ("candidate_model_ids", "candidate_ids", "candidates", "candidate_models", "models")
INCUMBENT_KEYS = (
    "incumbent_model_id", "incumbent", "incumbent_id", "current_model_id",
    "current_model", "current", "in_use_model", "active_model_id", "active_model",
    "在用模型",
)
MIN_COMMON_KEYS = ("min_common_rounds", "min_common", "minimum_common_rounds", "common_round_minimum")
INPUT_DIGEST_KEYS = ("input_digest", "history_digest", "basis_digest", "source_digest", "as_of_digest")
HISTORY_KEYS = ("history", "actuals_snapshot", "observed_history", "input_history", "arrived_actuals")
REQUEST_KEY_KEYS = ("request_key", "idempotency_key", "Idempotency-Key", "key")


def _first_present(raw: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def normalize_round_ref(raw: dict[str, Any]) -> tuple[str, int | None]:
    """Return ``(round_id, window_index_or_none)`` from any round reference."""
    round_id = _first_present(raw, ROUND_ID_KEYS)
    if round_id is not None and str(round_id).strip():
        round_id = str(round_id).strip()
    else:
        round_id = None
    window_raw = _first_present(raw, WINDOW_INDEX_KEYS)
    window_index: int | None = None
    if window_raw is not None:
        try:
            window_index = int(window_raw)
        except (TypeError, ValueError) as exc:
            raise TrialRuleError("window_index must be an integer.") from exc
        if not 0 <= window_index <= 10000:
            raise TrialRuleError("window_index must be in 0..10000.")
    if round_id is None:
        if window_index is None:
            raise TrialRuleError("A round reference (round_id or window_index) is required.")
        round_id = str(window_index)
    return round_id, window_index


def _prediction_number(value: Any, *, bench: str) -> float:
    if isinstance(value, dict):
        for key in PREDICTION_VALUE_KEYS:
            if key in value and value[key] is not None:
                number = finite_number(value[key], field=f"prediction[{bench}].{key}")
                break
        else:
            raise TrialRuleError(f"Prediction for bench {bench!r} is an object without a numeric value.")
    else:
        number = finite_number(value, field=f"prediction[{bench}]")
    if number < ACTUAL_MIN_MINUTES - 1e-9:
        raise TrialRuleError(f"Prediction for bench {bench!r} must be non-negative.")
    if number > FORECAST_MAX_MINUTES:
        raise TrialRuleError(f"Prediction for bench {bench!r} exceeds the sanity ceiling {FORECAST_MAX_MINUTES}.")
    return number


def normalize_predictions(raw: Any, benches: tuple[str, ...] | list[str]) -> dict[str, float]:
    """Canonical ``{bench: predicted_wait_minutes}`` for the board's two benches."""
    benches = tuple(benches)
    mapping: dict[str, Any] | None = None

    if isinstance(raw, dict):
        for key in PREDICTION_MAP_KEYS:
            if key in raw and isinstance(raw[key], dict):
                mapping = raw[key]
                break
        if mapping is None:
            # The payload itself may be the per-bench prediction map, possibly
            # with nested {bench: {"wait_minutes": x}} values.
            if any(bench in raw for bench in benches) or _first_present(raw, BENCH_KEYS) is None:
                mapping = raw
        if mapping is not None:
            result: dict[str, float] = {}
            for bench in benches:
                if bench not in mapping or mapping[bench] is None:
                    raise TrialRuleError(
                        f"Sealed forecast must include a prediction for bench {bench!r}; "
                        f"got keys {sorted(str(k) for k in mapping)[:12]}."
                    )
                result[bench] = _prediction_number(mapping[bench], bench=bench)
            return result

    if isinstance(raw, (list, tuple)):
        if len(raw) != len(benches):
            raise TrialRuleError(
                f"Prediction list length {len(raw)} does not match the two benches {list(benches)}."
            )
        return {bench: _prediction_number(value, bench=bench) for bench, value in zip(benches, raw)}

    raise TrialRuleError(
        "Predictions must be an object mapping each bench to minutes, a nested "
        "{'predictions': {...}} payload, or a list aligned with the benches."
    )


def normalize_actual_record(raw: dict[str, Any], benches: tuple[str, ...]) -> tuple[str, float]:
    bench = _first_present(raw, BENCH_KEYS)
    if bench is None or not str(bench).strip():
        raise TrialRuleError("Actual record must name the bench.")
    bench = str(bench).strip()
    if bench not in benches:
        raise TrialRuleError(f"Actual bench {bench!r} is not one of the trial benches {list(benches)}.")
    value = _first_present(raw, ACTUAL_VALUE_KEYS)
    if value is None:
        raise TrialRuleError(f"Actual wait_minutes for bench {bench!r} is required.")
    minutes = finite_number(value, field=f"actual[{bench}]")
    if not ACTUAL_MIN_MINUTES <= minutes <= ACTUAL_MAX_MINUTES:
        raise TrialRuleError(
            f"Actual wait for bench {bench!r} must be between {ACTUAL_MIN_MINUTES:.0f} and "
            f"{ACTUAL_MAX_MINUTES:.0f} minutes."
        )
    return bench, minutes


def normalize_bench_list(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_BENCHES
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        items = []
        for item in raw:
            if isinstance(item, dict):
                name = item.get("bench") or item.get("bench_id") or item.get("name")
                if name is None:
                    raise TrialRuleError("Bench entries must be strings or objects with a bench name.")
                items.append(str(name).strip())
            else:
                items.append(str(item).strip())
    else:
        raise TrialRuleError("benches must be a list of exactly two bench names.")
    items = [item for item in items if item]
    if len(items) != 2 or len(set(items)) != 2:
        raise TrialRuleError("A two-bench trial requires exactly two distinct bench names.")
    return items[0], items[1]


def normalize_model_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple)):
        models: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                model_id = _first_present(item, MODEL_ID_KEYS) or item.get("model_id") or item.get("id")
                if model_id is None:
                    raise TrialRuleError("Candidate model entries need a model_id.")
                models.append(str(model_id).strip())
            else:
                models.append(str(item).strip())
        return [model for model in models if model]
    raise TrialRuleError("Candidate models must be a list of model ids.")


def normalize_board_payload(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TrialRuleError("Board payload must be a JSON object.")
    name = raw.get("name") or raw.get("board_name") or raw.get("title")
    if name is None or not str(name).strip():
        raise TrialRuleError("A trial board needs a unique name.")
    name = str(name).strip()
    if not 1 <= len(name) <= 120:
        raise TrialRuleError("Board name must be 1..120 characters.")
    benches = normalize_bench_list(_first_present(raw, BENCH_LIST_KEYS))
    incumbent = _first_present(raw, INCUMBENT_KEYS) or DEFAULT_INCUMBENT
    incumbent = str(incumbent).strip()
    candidates = normalize_model_list(_first_present(raw, CANDIDATE_KEYS))
    for model_id in [incumbent, *candidates]:
        if not model_id:
            raise TrialRuleError("Model ids must be non-empty strings.")
    min_common = _first_present(raw, MIN_COMMON_KEYS)
    if min_common is None:
        min_common_rounds = MIN_COMMON_ROUNDS
    else:
        try:
            min_common_rounds = int(min_common)
        except (TypeError, ValueError) as exc:
            raise TrialRuleError("min_common_rounds must be an integer.") from exc
        if min_common_rounds < 1 or min_common_rounds > 1000:
            raise TrialRuleError("min_common_rounds must be in 1..1000.")
    strict_blind = raw.get("strict_blind", raw.get("enforce_seal_before_actual", True))
    if isinstance(strict_blind, str):
        strict_blind = strict_blind.strip().lower() in {"1", "true", "yes", "y", "on"}
    dataset_id = raw.get("dataset_id") or raw.get("source_dataset_id")
    return {
        "name": name,
        "benches": benches,
        "incumbent_model_id": incumbent,
        "candidate_model_ids": list(dict.fromkeys(candidates)),
        "min_common_rounds": min_common_rounds,
        "strict_blind": bool(strict_blind),
        "dataset_id": str(dataset_id) if dataset_id else None,
        "rule_version": str(raw.get("rule_version") or RULE_VERSION),
    }


def normalize_seal_payload(raw: dict[str, Any], benches: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TrialRuleError("Seal payload must be a JSON object.")
    round_id, window_index = normalize_round_ref(raw)
    model_raw = _first_present(raw, MODEL_ID_KEYS)
    if model_raw is None or not str(model_raw).strip():
        raise TrialRuleError("Seal payload must name model_id.")
    model_id = str(model_raw).strip()
    predictions_raw = _first_present(raw, PREDICTION_MAP_KEYS)
    if predictions_raw is None:
        # Maybe predictions are embedded under another wrapper or as top-level
        # bench keys; normalize_predictions understands the whole payload.
        predictions_raw = raw
    predictions = normalize_predictions(predictions_raw, benches)
    input_digest = _first_present(raw, INPUT_DIGEST_KEYS)
    history = _first_present(raw, HISTORY_KEYS)
    if input_digest is None and history is not None:
        input_digest = content_digest(history)
    if input_digest is not None:
        input_digest = str(input_digest)
    request_key = _first_present(raw, REQUEST_KEY_KEYS)
    return {
        "round_id": round_id,
        "window_index": window_index,
        "model_id": model_id,
        "predictions": predictions,
        "input_digest": input_digest,
        "request_key": str(request_key) if request_key else None,
        "sealed_at": coerce_timestamp(raw.get("sealed_at") or raw.get("created_at")),
    }


def normalize_actual_payload(raw: dict[str, Any], benches: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TrialRuleError("Actual payload must be a JSON object.")
    round_id, window_index = normalize_round_ref(raw)
    bench, minutes = normalize_actual_record(raw, benches)
    request_key = _first_present(raw, REQUEST_KEY_KEYS)
    return {
        "round_id": round_id,
        "window_index": window_index,
        "bench": bench,
        "wait_minutes": minutes,
        "request_key": str(request_key) if request_key else None,
        "arrived_at": coerce_timestamp(raw.get("arrived_at") or raw.get("recorded_at") or raw.get("created_at")),
    }


def normalize_swap_payload(raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise TrialRuleError("Swap payload must be a JSON object.")
    candidate = _first_present(raw, MODEL_ID_KEYS)
    if candidate is None:
        candidate = raw.get("candidate_model_id") or raw.get("candidate")
    if candidate is None or not str(candidate).strip():
        raise TrialRuleError("Swap payload must name the candidate model_id.")
    request_key = _first_present(raw, REQUEST_KEY_KEYS)
    return {
        "candidate_model_id": str(candidate).strip(),
        "actor_id": raw.get("actor_id") or raw.get("actor"),
        "reason": raw.get("reason") or raw.get("note") or raw.get("comment"),
        "request_key": str(request_key) if request_key else None,
        "at": raw.get("at") or raw.get("created_at"),
        "swap_id": str(raw["swap_id"]) if raw.get("swap_id") else None,
    }


# ---------------------------------------------------------------------------
# Pure pairing evaluation
# ---------------------------------------------------------------------------


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def evaluate_pairing(
    *,
    benches: tuple[str, ...] | list[str],
    round_order: list[str],
    seals: dict[tuple[str, str], dict[str, Any]],
    actuals: dict[tuple[str, str], dict[str, Any]],
    candidate_model_id: str,
    incumbent_model_id: str,
    min_common_rounds: int = MIN_COMMON_ROUNDS,
    round_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compare ``candidate`` against ``incumbent`` over common blind rounds.

    A round is common when both models have sealed per-bench predictions and
    both benches have arrived actuals.  MAE is the mean absolute error over the
    common rounds for each bench separately.  The gate needs at least
    ``min_common_rounds`` rounds and a strictly smaller candidate MAE on every
    bench.
    """
    benches = tuple(benches)
    scope = set(round_ids) if round_ids is not None else None
    common_round_ids: list[str] = []
    for round_id in round_order:
        if scope is not None and round_id not in scope:
            continue
        candidate_seal = seals.get((round_id, candidate_model_id))
        incumbent_seal = seals.get((round_id, incumbent_model_id))
        if candidate_seal is None or incumbent_seal is None:
            continue
        if not all(
            bench in candidate_seal.get("predictions", {})
            and bench in incumbent_seal.get("predictions", {})
            for bench in benches
        ):
            continue
        if not all((round_id, bench) in actuals for bench in benches):
            continue
        common_round_ids.append(round_id)

    per_bench: dict[str, Any] = {}
    blockers: list[str] = []
    for bench in benches:
        candidate_errors: list[float] = []
        incumbent_errors: list[float] = []
        round_evidence: list[dict[str, Any]] = []
        for round_id in common_round_ids:
            actual = float(actuals[(round_id, bench)]["wait_minutes"])
            candidate_prediction = float(seals[(round_id, candidate_model_id)]["predictions"][bench])
            incumbent_prediction = float(seals[(round_id, incumbent_model_id)]["predictions"][bench])
            candidate_error = abs(actual - candidate_prediction)
            incumbent_error = abs(actual - incumbent_prediction)
            candidate_errors.append(candidate_error)
            incumbent_errors.append(incumbent_error)
            round_evidence.append({
                "round_id": round_id,
                "bench": bench,
                "actual_minutes": round6(actual),
                "candidate_predicted_minutes": round6(candidate_prediction),
                "incumbent_predicted_minutes": round6(incumbent_prediction),
                "candidate_abs_error_minutes": round6(candidate_error),
                "incumbent_abs_error_minutes": round6(incumbent_error),
            })
        candidate_mae = _mean(candidate_errors)
        incumbent_mae = _mean(incumbent_errors)
        improved = (
            candidate_mae is not None
            and incumbent_mae is not None
            and candidate_mae < incumbent_mae
        )
        per_bench[bench] = {
            "mae_candidate_minutes": round6(candidate_mae) if candidate_mae is not None else None,
            "mae_incumbent_minutes": round6(incumbent_mae) if incumbent_mae is not None else None,
            "mae_delta_minutes": (
                round6(incumbent_mae - candidate_mae)
                if candidate_mae is not None and incumbent_mae is not None else None
            ),
            "improved": bool(improved),
            "candidate_abs_errors_minutes": [round6(value) for value in candidate_errors],
            "incumbent_abs_errors_minutes": [round6(value) for value in incumbent_errors],
            "round_evidence": round_evidence,
        }
        if not improved:
            blockers.append(f"mae_not_decreased:{bench}")

    count_ok = len(common_round_ids) >= min_common_rounds
    if not count_ok:
        blockers.insert(0, "insufficient_common_rounds")

    eligible = count_ok and all(entry["improved"] for entry in per_bench.values())
    return {
        "rule_version": RULE_VERSION,
        "candidate_model_id": candidate_model_id,
        "incumbent_model_id": incumbent_model_id,
        "pairing_key": f"{candidate_model_id}__vs__{incumbent_model_id}",
        "common_round_ids": common_round_ids,
        "common_round_count": len(common_round_ids),
        "min_common_rounds": min_common_rounds,
        "common_rounds_ok": bool(count_ok),
        "benches": list(benches),
        "per_bench": per_bench,
        "eligible": bool(eligible),
        "blockers": blockers,
        "rule": (
            "At least four common sealed blind rounds are required and the candidate "
            "MAE must be strictly lower than the paired incumbent MAE on both benches."
        ),
    }


def pairing_basis_summary(evaluation: dict[str, Any]) -> dict[str, Any]:
    """Compact, storage-friendly view of a pairing basis (without per-round rows)."""
    return {
        key: value for key, value in evaluation.items()
        if key not in {"per_bench"}
    } | {
        "per_bench_mae": {
            bench: {
                "mae_candidate_minutes": entry["mae_candidate_minutes"],
                "mae_incumbent_minutes": entry["mae_incumbent_minutes"],
                "mae_delta_minutes": entry["mae_delta_minutes"],
                "improved": entry["improved"],
            }
            for bench, entry in evaluation["per_bench"].items()
        },
    }


# ---------------------------------------------------------------------------
# In-memory, thread-safe trial ledger (reference implementation of the rules)
# ---------------------------------------------------------------------------


class TrialLedger:
    """Append-only sealed-forecast ledger with scoring and swap decisions.

    The same engine backs the unit tests and is reconstructed from PostgreSQL
    facts inside the swap transaction so the HTTP layer obeys identical rules.
    """

    def __init__(
        self,
        benches: tuple[str, ...] | list[str] = DEFAULT_BENCHES,
        incumbent: str = DEFAULT_INCUMBENT,
        candidates: Iterable[str] = (),
        *,
        name: str | None = None,
        min_common_rounds: int = MIN_COMMON_ROUNDS,
        strict_blind: bool = True,
        rule_version: str = RULE_VERSION,
    ) -> None:
        # normalize_bench_list enforces exactly two distinct bench names.
        self.benches = normalize_bench_list(list(benches))
        self.name = name
        self.min_common_rounds = int(min_common_rounds)
        self.strict_blind = bool(strict_blind)
        self.rule_version = str(rule_version)
        self._lock = threading.RLock()
        self._seq = 0
        self.incumbent_id = str(incumbent)
        self.models: dict[str, dict[str, Any]] = {
            self.incumbent_id: {"model_id": self.incumbent_id, "registered_as": "incumbent", "registered_seq": 0},
        }
        for model_id in candidates:
            self.register_model(str(model_id), role="candidate")
        self.rounds: dict[str, dict[str, Any]] = {}
        self.round_order: list[str] = []
        # key (round_id, model_id) -> sealed record
        self.seals: dict[tuple[str, str], dict[str, Any]] = {}
        # key (round_id, bench) -> actual record
        self.actuals: dict[tuple[str, str], dict[str, Any]] = {}
        # key (round_id, model_id, bench) -> score record
        self.scores: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.scored_rounds: set[str] = set()
        self.swaps: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self._swap_requests: dict[str, str] = {}
        self._seal_requests: dict[str, tuple[str, str]] = {}

    # -- internals ---------------------------------------------------------

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _event(self, action: str, details: dict[str, Any], *, at: str | None = None) -> dict[str, Any]:
        event = {"seq": self._next_seq(), "at": at or now_iso(), "action": action, "details": details}
        self.events.append(event)
        return event

    def register_model(self, model_id: str, *, role: str = "candidate") -> dict[str, Any]:
        model_id = str(model_id).strip()
        if not model_id:
            raise TrialRuleError("Model id must be non-empty.")
        with self._lock:
            if model_id not in self.models:
                self.models[model_id] = {
                    "model_id": model_id, "registered_as": role, "registered_seq": self._next_seq(),
                }
            return dict(self.models[model_id])

    def _ensure_round_locked(self, round_id: str, window_index: int | None, *, at: str | None = None) -> dict[str, Any]:
        if round_id not in self.rounds:
            self.rounds[round_id] = {
                "round_id": round_id,
                "window_index": window_index,
                "seq": len(self.round_order) + 1,
                "opened_at": at or now_iso(),
            }
            self.round_order.append(round_id)
            self._event("round.opened", {"round_id": round_id, "window_index": window_index}, at=at)
        elif window_index is not None and self.rounds[round_id]["window_index"] is None:
            self.rounds[round_id]["window_index"] = window_index
        return self.rounds[round_id]

    # -- sealing -----------------------------------------------------------

    def seal_forecast(
        self,
        round_id: str,
        model_id: str,
        predictions: dict[str, float] | list[float],
        *,
        window_index: int | None = None,
        input_digest: str | None = None,
        history: Any = None,
        sealed_at: str | datetime | None = None,
        request_key: str | None = None,
    ) -> dict[str, Any]:
        """Seal one model's per-bench forecast for a round.

        Retrying with the identical payload returns the original seal
        (``idempotent_replay=True``); a different payload raises
        :class:`SealConflict` and the stored forecast is untouched.
        """
        round_id = str(round_id)
        model_id = str(model_id).strip()
        if not model_id:
            raise TrialRuleError("model_id must be non-empty.")
        predictions_canonical = normalize_predictions(predictions, self.benches)
        if history is not None and input_digest is None:
            input_digest = content_digest(history)
        if input_digest is not None:
            input_digest = str(input_digest)
        at = coerce_timestamp(sealed_at)
        seal_digest = compute_seal_digest(
            round_id=round_id, model_id=model_id,
            predictions=predictions_canonical, input_digest=input_digest,
        )
        request_key = str(request_key) if request_key else None

        with self._lock:
            if request_key is not None:
                prior = self._seal_requests.get(request_key)
                if prior is not None and prior != (round_id, model_id):
                    raise SealConflict(
                        f"Idempotency key {request_key!r} was already used for a different seal."
                    )
            self.register_model(model_id)
            self._ensure_round_locked(round_id, window_index, at=at)
            key = (round_id, model_id)
            existing = self.seals.get(key)
            if existing is not None:
                if existing["seal_digest"] == seal_digest:
                    return {**existing, "idempotent_replay": True}
                raise SealConflict(
                    f"Forecast for round {round_id!r} model {model_id!r} is already sealed "
                    "with different content; sealed forecasts cannot be overwritten."
                )
            if self.strict_blind and any((round_id, bench) in self.actuals for bench in self.benches):
                raise TrialRuleError(
                    f"Round {round_id!r} already has arrived actuals; the sealing window is closed."
                )
            record = {
                "seal_id": uuid.uuid4().hex,
                "round_id": round_id,
                "model_id": model_id,
                "predictions": predictions_canonical,
                "input_digest": input_digest,
                "seal_digest": seal_digest,
                "sealed_at": at,
                "request_key": request_key,
            }
            self.seals[key] = record
            if request_key is not None:
                self._seal_requests[request_key] = key
            self._event(
                "forecast.sealed",
                {"round_id": round_id, "model_id": model_id, "seal_digest": seal_digest,
                 "input_digest": input_digest},
                at=at,
            )
            return {**record, "idempotent_replay": False}

    def seal_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Convenience entry point accepting the same wire shape as the API."""
        normalized = normalize_seal_payload(payload, self.benches)
        return self.seal_forecast(
            normalized["round_id"], normalized["model_id"], normalized["predictions"],
            window_index=normalized["window_index"], input_digest=normalized["input_digest"],
            sealed_at=normalized["sealed_at"], request_key=normalized["request_key"],
        )

    # -- actuals and scoring ---------------------------------------------

    def record_actual(
        self,
        round_id: str,
        bench: str,
        wait_minutes: float,
        *,
        arrived_at: str | datetime | None = None,
        request_key: str | None = None,
    ) -> dict[str, Any]:
        """Record one bench's actual wait for a round; score once both are in."""
        round_id = str(round_id)
        bench = str(bench).strip()
        if bench not in self.benches:
            raise TrialRuleError(f"Actual bench {bench!r} is not one of {list(self.benches)}.")
        minutes = finite_number(wait_minutes, field=f"actual[{bench}]")
        if not ACTUAL_MIN_MINUTES <= minutes <= ACTUAL_MAX_MINUTES:
            raise TrialRuleError("Actual wait must be between 0 and 180 minutes.")
        at = coerce_timestamp(arrived_at)
        request_key = str(request_key) if request_key else None

        with self._lock:
            self._ensure_round_locked(round_id, None, at=at)
            key = (round_id, bench)
            existing = self.actuals.get(key)
            if existing is not None:
                if abs(existing["wait_minutes"] - minutes) <= 1e-9:
                    scoring = self._score_round_locked(round_id, at=at)
                    return {"actual": {**existing, "idempotent_replay": True}, "scoring": scoring}
                raise ActualConflict(
                    f"Actual for round {round_id!r} bench {bench!r} is already recorded as "
                    f"{existing['wait_minutes']}; it cannot be replaced by {minutes}."
                )
            record = {
                "round_id": round_id, "bench": bench,
                "wait_minutes": minutes, "arrived_at": at, "request_key": request_key,
            }
            self.actuals[key] = record
            self._event("actual.arrived", {"round_id": round_id, "bench": bench, "wait_minutes": minutes}, at=at)
            scoring = self._score_round_locked(round_id, at=at)
            return {"actual": record, "scoring": scoring}

    def actual_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_actual_payload(payload, self.benches)
        return self.record_actual(
            normalized["round_id"], normalized["bench"], normalized["wait_minutes"],
            arrived_at=normalized["arrived_at"], request_key=normalized["request_key"],
        )

    def score_round(self, round_id: str, *, at: str | datetime | None = None) -> dict[str, Any]:
        with self._lock:
            return self._score_round_locked(str(round_id), at=coerce_timestamp(at))

    def _score_round_locked(self, round_id: str, *, at: str) -> dict[str, Any]:
        present = {bench: self.actuals.get((round_id, bench)) for bench in self.benches}
        missing = [bench for bench, record in present.items() if record is None]
        if missing:
            return {
                "round_id": round_id, "scored": False, "missing_benches": missing,
                "present_benches": [b for b in self.benches if present[b] is not None],
                "scores": [],
            }
        if round_id in self.scored_rounds:
            scores = [
                dict(score) for (rid, _m, _b), score in self.scores.items() if rid == round_id
            ]
            return {"round_id": round_id, "scored": True, "missing_benches": [], "scores": scores,
                    "idempotent_replay": True}
        scores: list[dict[str, Any]] = []
        for (rid, model_id), seal in self.seals.items():
            if rid != round_id:
                continue
            for bench in self.benches:
                actual = float(self.actuals[(round_id, bench)]["wait_minutes"])
                predicted = float(seal["predictions"][bench])
                score = {
                    "round_id": round_id,
                    "model_id": model_id,
                    "bench": bench,
                    "actual_minutes": round6(actual),
                    "predicted_minutes": round6(predicted),
                    "abs_error_minutes": round6(abs(actual - predicted)),
                    "scored_at": at,
                    "seal_digest": seal["seal_digest"],
                }
                self.scores[(round_id, model_id, bench)] = score
                scores.append(score)
        self.scored_rounds.add(round_id)
        self._event(
            "round.scored",
            {"round_id": round_id, "score_rows": len(scores), "models": sorted({s["model_id"] for s in scores})},
            at=at,
        )
        return {"round_id": round_id, "scored": True, "missing_benches": [], "scores": scores}

    # -- evaluation and swaps ---------------------------------------------

    def pairing_evaluation(
        self,
        candidate_model_id: str,
        incumbent_model_id: str | None = None,
        *,
        round_ids: Iterable[str] | None = None,
        min_common_rounds: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            incumbent = incumbent_model_id or self.incumbent_id
            return evaluate_pairing(
                benches=self.benches,
                round_order=list(self.round_order),
                seals=self.seals,
                actuals=self.actuals,
                candidate_model_id=str(candidate_model_id),
                incumbent_model_id=str(incumbent),
                min_common_rounds=self.min_common_rounds if min_common_rounds is None else int(min_common_rounds),
                round_ids=round_ids,
            )

    def propose_swap(
        self,
        candidate_model_id: str,
        *,
        actor_id: str | None = None,
        reason: str | None = None,
        request_key: str | None = None,
        at: str | datetime | None = None,
        swap_id: str | None = None,
    ) -> dict[str, Any]:
        """Run the gate against the *current* incumbent and commit the swap.

        Serialized by the ledger lock (and by ``FOR UPDATE`` on the board row
        in the PostgreSQL service).  A failed gate raises
        :class:`SwapGateRejected` with the full evaluation and changes nothing.
        """
        candidate = str(candidate_model_id).strip()
        request_key = str(request_key) if request_key else None
        at_iso = coerce_timestamp(at)
        with self._lock:
            if request_key is not None and request_key in self._swap_requests:
                original = self.get_swap(self._swap_requests[request_key])
                return {**original, "idempotent_replay": True}
            if candidate not in self.models and not any(m == candidate for (_r, m) in self.seals):
                raise TrialRuleError(f"Unknown candidate model {candidate!r}; seal forecasts or register it first.")
            if candidate == self.incumbent_id:
                raise TrialRuleError(f"Model {candidate!r} is already the incumbent.")
            displaced = self.incumbent_id
            evaluation = self.pairing_evaluation(candidate, displaced)
            if not evaluation["eligible"]:
                raise SwapGateRejected(evaluation)

            swap_id = str(swap_id or uuid.uuid4().hex)
            evidence = self._build_swap_evidence(evaluation)
            decision = {
                "swap_id": swap_id,
                "id": swap_id,
                "seq": len(self.swaps) + 1,
                "board_name": self.name,
                "rule_version": self.rule_version,
                "min_common_rounds": self.min_common_rounds,
                "candidate_model_id": candidate,
                "replacement_model_id": candidate,
                "displaced_model_id": displaced,
                "previous_incumbent_model_id": displaced,
                "incumbent_before": displaced,
                "incumbent_after": candidate,
                "pairing_key": evaluation["pairing_key"],
                "common_round_ids": evaluation["common_round_ids"],
                "common_round_count": evaluation["common_round_count"],
                "basis": pairing_basis_summary(evaluation),
                "evaluation": evaluation,
                "evidence": evidence,
                "actor_id": actor_id,
                "reason": reason,
                "request_key": request_key,
                "created_at": at_iso,
                "readback_route": f"/api/trial-swaps/{{board_id}}/swaps/{swap_id}",
            }
            self.swaps.append(decision)
            if request_key is not None:
                self._swap_requests[request_key] = swap_id
            self.incumbent_id = candidate
            if candidate in self.models:
                self.models[candidate]["registered_as"] = "incumbent"
            self._event(
                "model.swapped",
                {"swap_id": swap_id, "candidate": candidate, "displaced": displaced,
                 "common_rounds": evaluation["common_round_count"],
                 "pairing_key": evaluation["pairing_key"]},
                at=at_iso,
            )
            return {**decision, "idempotent_replay": False}

    def swap_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_swap_payload(payload)
        return self.propose_swap(
            normalized["candidate_model_id"], actor_id=normalized["actor_id"],
            reason=normalized["reason"], request_key=normalized["request_key"],
            at=normalized["at"], swap_id=normalized["swap_id"],
        )

    def _build_swap_evidence(self, evaluation: dict[str, Any]) -> list[dict[str, Any]]:
        evidence: list[dict[str, Any]] = []
        for round_id in evaluation["common_round_ids"]:
            row: dict[str, Any] = {"round_id": round_id, "window_index": self.rounds[round_id]["window_index"]}
            for bench in self.benches:
                seal_c = self.seals[(round_id, evaluation["candidate_model_id"])]
                seal_i = self.seals[(round_id, evaluation["incumbent_model_id"])]
                row[bench] = {
                    "actual_minutes": round6(float(self.actuals[(round_id, bench)]["wait_minutes"])),
                    "candidate_predicted_minutes": seal_c["predictions"][bench],
                    "incumbent_predicted_minutes": seal_i["predictions"][bench],
                    "candidate_abs_error_minutes": round6(
                        abs(float(self.actuals[(round_id, bench)]["wait_minutes"])
                            - float(seal_c["predictions"][bench]))),
                    "incumbent_abs_error_minutes": round6(
                        abs(float(self.actuals[(round_id, bench)]["wait_minutes"])
                            - float(seal_i["predictions"][bench]))),
                    "candidate_seal_digest": seal_c["seal_digest"],
                    "incumbent_seal_digest": seal_i["seal_digest"],
                }
            evidence.append(row)
        return evidence

    # -- read-back ---------------------------------------------------------

    @property
    def round_count(self) -> int:
        return len(self.round_order)

    @property
    def seal_count(self) -> int:
        return len(self.seals)

    @property
    def actual_count(self) -> int:
        return len(self.actuals)

    @property
    def score_count(self) -> int:
        return len(self.scores)

    @property
    def swap_count(self) -> int:
        return len(self.swaps)

    def get_swap(self, swap_id: str) -> dict[str, Any] | None:
        with self._lock:
            return next((dict(swap) for swap in self.swaps if swap["swap_id"] == str(swap_id)), None)

    def require_swap(self, swap_id: str) -> dict[str, Any]:
        decision = self.get_swap(swap_id)
        if decision is None:
            raise TrialRuleError(f"Swap decision {swap_id!r} was not found.")
        return decision

    def list_swaps(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "swap_id": swap["swap_id"], "seq": swap["seq"],
                    "candidate_model_id": swap["candidate_model_id"],
                    "displaced_model_id": swap["displaced_model_id"],
                    "pairing_key": swap["pairing_key"],
                    "common_round_ids": swap["common_round_ids"],
                    "common_round_count": swap["common_round_count"],
                    "created_at": swap["created_at"], "actor_id": swap.get("actor_id"),
                    "reason": swap.get("reason"),
                }
                for swap in self.swaps
            ]

    def round_view(self, round_id: str) -> dict[str, Any]:
        with self._lock:
            if round_id not in self.rounds:
                raise TrialRuleError(f"Round {round_id!r} does not exist.")
            seals = [dict(seal) for (rid, _m), seal in self.seals.items() if rid == round_id]
            actuals = [dict(actual) for (rid, _b), actual in self.actuals.items() if rid == round_id]
            scoring = self._score_round_locked(round_id, at=now_iso())
            return {
                "round": dict(self.rounds[round_id]),
                "seals": seals,
                "actuals": actuals,
                "scoring": {k: v for k, v in scoring.items() if k != "scores"},
                "scores": scoring["scores"],
            }

    def overview(self) -> dict[str, Any]:
        with self._lock:
            candidate_evaluations = {}
            for model_id in self.models:
                if model_id == self.incumbent_id:
                    continue
                candidate_evaluations[model_id] = pairing_basis_summary(
                    self.pairing_evaluation(model_id)
                )
            return {
                "name": self.name,
                "rule_version": self.rule_version,
                "benches": list(self.benches),
                "incumbent_model_id": self.incumbent_id,
                "min_common_rounds": self.min_common_rounds,
                "strict_blind": self.strict_blind,
                "models": [dict(model) for model in self.models.values()],
                "rounds": [dict(self.rounds[rid]) for rid in self.round_order],
                "round_count": len(self.round_order),
                "seal_count": len(self.seals),
                "scored_round_count": len(self.scored_rounds),
                "candidate_evaluations": candidate_evaluations,
                "swaps": self.list_swaps(),
                "swap_count": len(self.swaps),
            }

    def export_state(self) -> dict[str, Any]:
        """Full serializable ledger state (used by read-back/debug endpoints)."""
        with self._lock:
            return {
                "name": self.name,
                "benches": list(self.benches),
                "incumbent_model_id": self.incumbent_id,
                "min_common_rounds": self.min_common_rounds,
                "strict_blind": self.strict_blind,
                "rule_version": self.rule_version,
                "models": [dict(model) for model in self.models.values()],
                "round_order": list(self.round_order),
                "rounds": {rid: dict(round_) for rid, round_ in self.rounds.items()},
                "seals": [dict(seal) for seal in self.seals.values()],
                "actuals": [dict(actual) for actual in self.actuals.values()],
                "scores": [dict(score) for score in self.scores.values()],
                "swaps": [dict(swap) for swap in self.swaps],
                "events": [dict(event) for event in self.events],
            }

    @classmethod
    def from_facts(
        cls,
        *,
        benches: tuple[str, ...] | list[str],
        incumbent_model_id: str,
        min_common_rounds: int,
        strict_blind: bool = True,
        rule_version: str = RULE_VERSION,
        name: str | None = None,
        rounds: list[dict[str, Any]] | None = None,
        seals: list[dict[str, Any]] | None = None,
        actuals: list[dict[str, Any]] | None = None,
        swaps: list[dict[str, Any]] | None = None,
    ) -> "TrialLedger":
        """Reconstruct a ledger from persisted rows for transactional decisions."""
        ledger = cls(
            benches=benches, incumbent=incumbent_model_id, name=name,
            min_common_rounds=min_common_rounds, strict_blind=strict_blind,
            rule_version=rule_version,
        )
        for round_ in rounds or []:
            rid = str(round_["round_id"])
            ledger.rounds[rid] = {
                "round_id": rid,
                "window_index": round_.get("window_index"),
                "seq": round_.get("seq") or len(ledger.round_order) + 1,
                "opened_at": coerce_timestamp(round_.get("opened_at")),
            }
            ledger.round_order.append(rid)
        for seal in seals or []:
            key = (str(seal["round_id"]), str(seal["model_id"]))
            predictions = normalize_predictions(seal["predictions"], ledger.benches)
            record = {
                "seal_id": seal.get("seal_id") or uuid.uuid4().hex,
                "round_id": key[0], "model_id": key[1],
                "predictions": predictions,
                "input_digest": seal.get("input_digest"),
                "seal_digest": seal.get("seal_digest") or compute_seal_digest(
                    round_id=key[0], model_id=key[1], predictions=predictions,
                    input_digest=seal.get("input_digest"),
                ),
                "sealed_at": coerce_timestamp(seal.get("sealed_at")),
                "request_key": seal.get("request_key"),
            }
            ledger.seals[key] = record
            ledger.register_model(key[1])
        for actual in actuals or []:
            key = (str(actual["round_id"]), str(actual["bench"]))
            ledger.actuals[key] = {
                "round_id": key[0], "bench": key[1],
                "wait_minutes": float(actual["wait_minutes"]),
                "arrived_at": coerce_timestamp(actual.get("arrived_at")),
                "request_key": actual.get("request_key"),
            }
        # Mark complete rounds by running the same immutable scoring rule.
        for rid in ledger.round_order:
            if all((rid, bench) in ledger.actuals for bench in ledger.benches):
                ledger._score_round_locked(rid, at=now_iso())
        for swap in swaps or []:
            ledger.swaps.append(dict(swap))
        if swaps:
            last = dict(swaps[-1])
            ledger.incumbent_id = str(last.get("incumbent_after") or last.get("candidate_model_id"))
        return ledger


# ---------------------------------------------------------------------------
# Digest helper and replay / predictor adapters
# ---------------------------------------------------------------------------


def compute_seal_digest(
    *,
    round_id: str,
    model_id: str,
    predictions: dict[str, float],
    input_digest: str | None = None,
) -> str:
    """Content hash binding a seal to its round, model, predictions and input."""
    canonical_predictions = {bench: round6(float(value)) for bench, value in sorted(predictions.items())}
    return content_digest({
        "round_id": str(round_id),
        "model_id": str(model_id),
        "predictions": canonical_predictions,
        "input_digest": input_digest,
        "rule_version": RULE_VERSION,
    })


#: Predictor callable: ``{bench: [arrived actual minutes in round order]}``
#: -> ``{bench: next-round predicted minutes}``.
Predictor = Callable[[dict[str, list[float]]], dict[str, float]]


def last_value_predictor(history: dict[str, list[float]]) -> dict[str, float]:
    """Persistence baseline: forecast the last arrived actual per bench."""
    return {bench: (values[-1] if values else 0.0) for bench, values in history.items()}


def trailing_mean_predictor(window: int = 3) -> Predictor:
    """Trailing-window mean predictor factory."""
    def predict(history: dict[str, list[float]]) -> dict[str, float]:
        result = {}
        for bench, values in history.items():
            tail = values[-window:] if values else []
            result[bench] = sum(tail) / len(tail) if tail else 0.0
        return result
    predict.__name__ = f"trailing_mean_{window}"
    return predict


def arima_predictor(ar_order: int = 2) -> Predictor:
    """Adapter around :func:`src.domain.algorithm.forecast` (lazy numpy/scipy)."""
    def predict(history: dict[str, list[float]]) -> dict[str, float]:
        import numpy as np

        from src.domain.algorithm import forecast

        result: dict[str, float] = {}
        for bench, values in history.items():
            if not values:
                result[bench] = 0.0
                continue
            estimate = forecast(np.asarray(values, dtype=float), 1, ar_order)
            result[bench] = max(0.0, float(estimate[0]))
        return result
    predict.__name__ = f"arima_o{ar_order}"
    return predict


PREDICTOR_REGISTRY: dict[str, Predictor] = {
    "last_value": last_value_predictor,
    "persistence": last_value_predictor,
    "trailing_mean_3": trailing_mean_predictor(3),
    "moving_average_3": trailing_mean_predictor(3),
    "trailing_mean_5": trailing_mean_predictor(5),
    "arima_order_1": arima_predictor(1),
    "arima_order_2": arima_predictor(2),
    "arima_order_3": arima_predictor(3),
}


def get_predictor(key: str) -> Predictor:
    """Resolve a predictor name (``last_value``, ``trailing_mean_3``, ...)."""
    if key in PREDICTOR_REGISTRY:
        return PREDICTOR_REGISTRY[key]
    if key.startswith("trailing_mean_") or key.startswith("ma_"):
        suffix = key.rsplit("_", 1)[-1]
        if suffix.isdigit():
            return trailing_mean_predictor(int(suffix))
    if key.startswith("arima_order_"):
        suffix = key.split("_")[-1]
        if suffix.isdigit():
            return arima_predictor(int(suffix))
    raise TrialRuleError(
        f"Unknown predictor {key!r}; known: {sorted(PREDICTOR_REGISTRY)}."
    )


def replay_ledger(
    rows: list[dict[str, Any]],
    predictors: dict[str, Predictor | str],
    *,
    benches: tuple[str, ...] = DEFAULT_BENCHES,
    incumbent: str = DEFAULT_INCUMBENT,
    min_common_rounds: int = MIN_COMMON_ROUNDS,
    strict_blind: bool = True,
    auto_swap: bool = False,
    candidate_order: list[str] | None = None,
) -> TrialLedger:
    """Replay observation rows round-by-round under the seal/score protocol.

    For every window index shared by the two benches, each registered model
    seals a one-step forecast built only from earlier observed windows; then
    both benches' actuals are recorded and the round is scored.  ``rows`` use
    the same shape as the import contract (``bench``, ``window_index``,
    ``wait_minutes``, ``observed``).  ``predictors`` maps model id to a
    callable or a :data:`PREDICTOR_REGISTRY` name.

    When ``auto_swap`` is true, candidates are proposed (in ``candidate_order``
    or insertion order) after every scored round; rejected gates are ignored so
    the replay completes.
    """
    benches = normalize_bench_list(list(benches))
    resolved: dict[str, Predictor] = {}
    for model_id, predictor in predictors.items():
        resolved[str(model_id)] = get_predictor(predictor) if isinstance(predictor, str) else predictor

    ledger = TrialLedger(
        benches=benches, incumbent=incumbent,
        candidates=[m for m in resolved if m != incumbent],
        min_common_rounds=min_common_rounds, strict_blind=strict_blind,
    )

    grouped: dict[str, dict[int, dict[str, Any]]] = {bench: {} for bench in benches}
    for row in rows:
        bench = str(row.get("bench"))
        if bench not in grouped:
            continue
        if int(row.get("observed", 1)) != 1:
            continue
        window = int(row["window_index"])
        grouped[bench][window] = row

    shared_windows = sorted(set(grouped[benches[0]]) & set(grouped[benches[1]]))
    history: dict[str, list[float]] = {bench: [] for bench in benches}
    for window in shared_windows:
        round_id = str(window)
        for model_id, predictor in resolved.items():
            forecasts = predictor(dict(history))
            predictions = {bench: float(forecasts.get(bench, 0.0)) for bench in benches}
            ledger.seal_forecast(
                round_id, model_id, predictions, window_index=window,
                input_digest=content_digest({"window_index": window, "history": history}),
            )
        for bench in benches:
            actual = float(grouped[bench][window]["wait_minutes"])
            ledger.record_actual(round_id, bench, actual)
        # Advance point-in-time history only after the round's actuals are in.
        for bench in benches:
            history[bench].append(float(grouped[bench][window]["wait_minutes"]))
        if auto_swap:
            order = candidate_order or [m for m in resolved if m != ledger.incumbent_id]
            for candidate in list(order):
                if candidate == ledger.incumbent_id:
                    continue
                try:
                    ledger.propose_swap(candidate)
                except SwapGateRejected:
                    continue
    return ledger


# ---------------------------------------------------------------------------
# Convenience functional API for callers that keep their own fact stores
# ---------------------------------------------------------------------------


def evaluate_swap_gate(
    *,
    benches: tuple[str, ...] | list[str],
    rounds: list[str],
    seals: dict[tuple[str, str], dict[str, Any]],
    actuals: dict[tuple[str, str], dict[str, Any]],
    candidate: str,
    incumbent: str,
    min_common_rounds: int = MIN_COMMON_ROUNDS,
) -> dict[str, Any]:
    """Functional alias for :func:`evaluate_pairing` with explicit arguments."""
    return evaluate_pairing(
        benches=benches, round_order=rounds, seals=seals, actuals=actuals,
        candidate_model_id=candidate, incumbent_model_id=incumbent,
        min_common_rounds=min_common_rounds,
    )


def decide_swap(evaluation: dict[str, Any]) -> bool:
    """Return the boolean gate decision from a pairing evaluation."""
    return bool(evaluation.get("eligible"))


# ---------------------------------------------------------------------------
# Method vocabulary aliases for callers using the specification's wording.
# All aliases point at the same immutable-rule implementation.
# ---------------------------------------------------------------------------

TrialLedger.seal = TrialLedger.seal_forecast
TrialLedger.seal_prediction = TrialLedger.seal_forecast
TrialLedger.freeze_forecast = TrialLedger.seal_forecast
TrialLedger.add_actual = TrialLedger.record_actual
TrialLedger.submit_actual = TrialLedger.record_actual
TrialLedger.ingest_actual = TrialLedger.record_actual
TrialLedger.evaluate = TrialLedger.pairing_evaluation
TrialLedger.check_gate = TrialLedger.pairing_evaluation
TrialLedger.check_swap = TrialLedger.propose_swap
TrialLedger.apply_swap = TrialLedger.propose_swap
TrialLedger.execute_swap = TrialLedger.propose_swap
TrialLedger.replace_incumbent = TrialLedger.propose_swap
TrialLedger.get_basis = TrialLedger.get_swap
TrialLedger.read_basis = TrialLedger.get_swap
TrialLedger.audit_trail = TrialLedger.export_state

