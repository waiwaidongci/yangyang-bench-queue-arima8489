"""Application services for the two-bench trial-swap ledger.

The service maps HTTP payloads to the pure rules in :mod:`src.domain.trial`
and persists facts through :mod:`src.models.trials`.  Swap execution runs in
one transaction with the board row locked; the decision is always computed
against the incumbent row that is actually committed at that moment.
"""

import logging
from uuid import UUID, uuid4

from psycopg.errors import UniqueViolation

from src.database import pool
from src.domain import trial
from src.errors import Problem
from src.models import audit, datasets as dataset_model
from src.models import trials as tm

logger = logging.getLogger(__name__)

BOARD_NOT_FOUND = "trial_board_missing"


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def _jsonable(row: dict | None) -> dict | None:
    return dict(row) if row is not None else None


def _seal_dict(row: dict, *, idempotent_replay: bool = False) -> dict:
    return {
        "seal_id": str(row["seal_digest"])[:16] if row.get("seal_digest") else None,
        "round_id": row["round_id"],
        "model_id": row["model_id"],
        "predictions": row["predictions"],
        "input_digest": row.get("input_digest"),
        "seal_digest": row["seal_digest"],
        "sealed_at": row["sealed_at"],
        "idempotent_replay": idempotent_replay,
    }


def _score_dict(row: dict) -> dict:
    return {
        "round_id": row["round_id"],
        "model_id": row["model_id"],
        "bench": row["bench"],
        "actual_minutes": float(row["actual_minutes"]),
        "predicted_minutes": float(row["predicted_minutes"]),
        "abs_error_minutes": float(row["abs_error_minutes"]),
        "seal_digest": row["seal_digest"],
        "scored_at": row["scored_at"],
    }


def _swap_summary(row: dict) -> dict:
    return {
        "swap_id": str(row["id"]),
        "seq": row["seq"],
        "candidate_model_id": row["candidate_model_id"],
        "displaced_model_id": row["displaced_model_id"],
        "pairing_key": row["pairing_key"],
        "common_round_ids": row["common_round_ids"],
        "common_round_count": row["common_round_count"],
        "min_common_rounds": row["min_common_rounds"],
        "rule_version": row["rule_version"],
        "actor_id": str(row["actor_id"]) if row.get("actor_id") else None,
        "reason": row.get("reason"),
        "created_at": row["created_at"],
    }


def _swap_dict(row: dict, *, idempotent_replay: bool = False) -> dict:
    body = _swap_summary(row)
    body.update({
        "basis": row["basis"],
        "evidence": row.get("evidence") or [],
        "request_key": row.get("request_key"),
        "idempotent_replay": idempotent_replay,
    })
    return body


# ---------------------------------------------------------------------------
# Board lifecycle
# ---------------------------------------------------------------------------


def _board_or_404(conn, board_id, *, lock: bool = False) -> dict:
    row = tm.get_board(conn, board_id, lock=lock)
    if row is None:
        raise Problem(404, BOARD_NOT_FOUND, "Trial board was not found.")
    return row


def create_board(payload, actor_id) -> dict:
    if not isinstance(payload, dict):
        raise Problem(422, "invalid_trial_board", "Board payload must be a JSON object.")
    try:
        spec = trial.normalize_board_payload(payload)
    except trial.TrialRuleError as error:
        raise Problem(422, "invalid_trial_board", str(error)) from None

    with pool.connection() as conn:
        if spec["dataset_id"] is not None:
            if dataset_model.retrieve(conn, UUID(spec["dataset_id"])) is None:
                raise Problem(404, "dataset_missing", "The referenced observation batch was not found.")
        try:
            board = tm.insert_board(conn, spec, actor_id)
        except UniqueViolation:
            raise Problem(409, "trial_board_name_conflict",
                           "A trial board with that name already exists.") from None
        audit.record(conn, actor_id, "trial.board_created", board["id"], {
            "name": spec["name"], "benches": list(spec["benches"]),
            "incumbent_model_id": spec["incumbent_model_id"],
            "candidate_model_ids": spec["candidate_model_ids"],
            "min_common_rounds": spec["min_common_rounds"],
        })
    return board_overview(board["id"])


def list_boards(limit: int, offset: int) -> list[dict]:
    with pool.connection() as conn:
        rows = tm.list_boards(conn, limit, offset)
    return [dict(row) for row in rows]


def register_model(board_id, payload, actor_id) -> dict:
    if not isinstance(payload, dict):
        raise Problem(422, "invalid_trial_model", "Model payload must be a JSON object.")
    model_id = payload.get("model_id") or payload.get("model") or payload.get("candidate_model_id")
    if model_id is None or not str(model_id).strip():
        raise Problem(422, "invalid_trial_model", "model_id is required.")
    model_id = str(model_id).strip()
    role = str(payload.get("role") or "candidate").strip()
    if role not in ("incumbent", "candidate", "model"):
        raise Problem(422, "invalid_trial_model", "role must be incumbent, candidate or model.")
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        if role == "incumbent" and model_id != board["incumbent_model_id"]:
            raise Problem(409, "incumbent_change_requires_swap",
                          "Change the incumbent through a gated swap decision.")
        tm.insert_model(conn, board["id"], model_id, role=role)
        audit.record(conn, actor_id, "trial.model_registered", board["id"], {"model_id": model_id, "role": role})
    return {"board_id": str(board_id), "model_id": model_id, "role": role, "registered": True}


# ---------------------------------------------------------------------------
# Fact loading and scoring
# ---------------------------------------------------------------------------


def _load_ledger(conn, board: dict) -> trial.TrialLedger:
    swap_rows = tm.list_swaps(conn, board["id"], limit=500)
    prior_swaps = [
        {
            "swap_id": str(row["id"]),
            "seq": row["seq"],
            "candidate_model_id": row["candidate_model_id"],
            "displaced_model_id": row["displaced_model_id"],
            "incumbent_after": row["candidate_model_id"],
            "pairing_key": row["pairing_key"],
            "request_key": row.get("request_key"),
        }
        for row in swap_rows
    ]
    return trial.TrialLedger.from_facts(
        benches=tuple(board["benches"]),
        incumbent_model_id=board["incumbent_model_id"],
        min_common_rounds=board["min_common_rounds"],
        strict_blind=board["strict_blind"],
        rule_version=board["rule_version"],
        name=board["name"],
        rounds=tm.list_rounds(conn, board["id"]),
        seals=tm.list_seals(conn, board["id"]),
        actuals=tm.list_actuals(conn, board["id"]),
        swaps=prior_swaps,
    )


def _score_round_tx(conn, board: dict, round_id: str) -> dict:
    actual_rows = tm.list_actuals_for_round(conn, board["id"], round_id)
    actual_map = {row["bench"]: float(row["wait_minutes"]) for row in actual_rows}
    missing = [bench for bench in board["benches"] if bench not in actual_map]
    if missing:
        return {"round_id": round_id, "scored": False, "missing_benches": missing, "scores": []}

    existing = tm.list_scores(conn, board["id"], round_id)
    if existing:
        return {
            "round_id": round_id, "scored": True, "missing_benches": [],
            "scores": [_score_dict(row) for row in existing], "idempotent_replay": True,
        }

    seals = [seal for seal in tm.list_seals(conn, board["id"]) if seal["round_id"] == round_id]
    scores: list[dict] = []
    for seal in seals:
        predictions = seal["predictions"]
        for bench in board["benches"]:
            actual = actual_map[bench]
            predicted = float(predictions[bench])
            scores.append({
                "round_id": round_id,
                "model_id": seal["model_id"],
                "bench": bench,
                "actual_minutes": trial.round6(actual),
                "predicted_minutes": trial.round6(predicted),
                "abs_error_minutes": trial.round6(abs(actual - predicted)),
                "seal_digest": seal["seal_digest"],
            })
    tm.insert_scores(conn, board["id"], scores)
    tm.mark_round_scored(conn, board["id"], round_id)
    return {"round_id": round_id, "scored": True, "missing_benches": [], "scores": scores}


# ---------------------------------------------------------------------------
# Seals and actuals
# ---------------------------------------------------------------------------


def _with_header_key(payload, key: str | None) -> dict:
    if key and isinstance(payload, dict) and not payload.get("request_key"):
        return {**payload, "request_key": key}
    return payload if isinstance(payload, dict) else {}


def seal(board_id, payload, actor_id, key: str | None = None) -> dict:
    payload = _with_header_key(payload, key)
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        try:
            spec = trial.normalize_seal_payload(payload, tuple(board["benches"]))
        except trial.TrialRuleError as error:
            raise Problem(422, "invalid_trial_seal", str(error)) from None

        tm.ensure_round(conn, board["id"], spec["round_id"], spec["window_index"])
        existing = tm.get_seal(conn, board["id"], spec["round_id"], spec["model_id"])
        if existing is not None:
            expected_digest = trial.compute_seal_digest(
                round_id=spec["round_id"], model_id=spec["model_id"],
                predictions=spec["predictions"], input_digest=spec["input_digest"],
            )
            if existing["seal_digest"] == expected_digest:
                return _seal_dict(existing, idempotent_replay=True)
            raise Problem(409, "seal_conflict",
                           "This round/model already has a sealed forecast with different content; "
                           "retries cannot overwrite the sealed forecast.")

        if board["strict_blind"] and tm.has_any_actual(conn, board["id"], spec["round_id"]):
            raise Problem(409, "seal_closed_after_actuals",
                          "Actuals for this round have arrived; the pre-round sealing window is closed.")

        try:
            row = tm.insert_seal(conn, board["id"], spec)
        except UniqueViolation:
            raise Problem(409, "seal_request_key_conflict",
                           "That idempotency key was already used for a different seal.") from None
        if row is None:  # pragma: no cover - raced with a concurrent identical insert
            row = tm.get_seal(conn, board["id"], spec["round_id"], spec["model_id"])
            return _seal_dict(row, idempotent_replay=True)
        tm.insert_model(conn, board["id"], spec["model_id"], role="model")
        audit.record(conn, actor_id, "trial.forecast_sealed", board["id"], {
            "round_id": spec["round_id"], "model_id": spec["model_id"],
            "seal_digest": row["seal_digest"], "input_digest": spec["input_digest"],
        })
        return _seal_dict(row, idempotent_replay=False)


def record_actual(board_id, payload, actor_id, key: str | None = None) -> dict:
    payload = _with_header_key(payload, key)
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        try:
            spec = trial.normalize_actual_payload(payload, tuple(board["benches"]))
        except trial.TrialRuleError as error:
            raise Problem(422, "invalid_trial_actual", str(error)) from None

        tm.ensure_round(conn, board["id"], spec["round_id"], spec["window_index"])
        existing = tm.get_actual(conn, board["id"], spec["round_id"], spec["bench"])
        if existing is not None:
            if abs(float(existing["wait_minutes"]) - spec["wait_minutes"]) <= 1e-9:
                scoring = _score_round_tx(conn, board, spec["round_id"])
                return {"actual": {
                    "round_id": existing["round_id"], "bench": existing["bench"],
                    "wait_minutes": float(existing["wait_minutes"]),
                    "arrived_at": existing["arrived_at"], "idempotent_replay": True,
                }, "scoring": scoring}
            raise Problem(409, "actual_conflict",
                          "That bench/round actual is already recorded with a different value; "
                          "actuals are immutable.")

        try:
            row = tm.insert_actual(conn, board["id"], spec)
        except UniqueViolation:
            raise Problem(409, "actual_request_key_conflict",
                           "That idempotency key was already used for a different actual.") from None
        if row is None:  # pragma: no cover
            row = tm.get_actual(conn, board["id"], spec["round_id"], spec["bench"])
        audit.record(conn, actor_id, "trial.actual_arrived", board["id"], {
            "round_id": spec["round_id"], "bench": spec["bench"],
            "wait_minutes": spec["wait_minutes"],
        })
        scoring = _score_round_tx(conn, board, spec["round_id"])
        return {"actual": {
            "round_id": row["round_id"], "bench": row["bench"],
            "wait_minutes": float(row["wait_minutes"]), "arrived_at": row["arrived_at"],
            "idempotent_replay": False,
        }, "scoring": scoring}


def score_round(board_id, round_id: str) -> dict:
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        if tm.get_round(conn, board["id"], round_id) is None:
            raise Problem(404, "trial_round_missing", f"Round {round_id!r} was not found.")
        result = _score_round_tx(conn, board, round_id)
    if not result["scored"]:
        raise Problem(409, "round_actuals_incomplete",
                      "The round is scored only after both benches' actuals arrive.",
                      payload={"missing_benches": result["missing_benches"],
                               "present_benches": [b for b in board["benches"]
                                                   if b not in result["missing_benches"]]})
    return result


def round_detail(board_id, round_id: str) -> dict:
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        round_row = tm.get_round(conn, board["id"], round_id)
        if round_row is None:
            raise Problem(404, "trial_round_missing", f"Round {round_id!r} was not found.")
        seals = [_seal_dict(row) for row in tm.list_seals(conn, board["id"]) if row["round_id"] == round_id]
        actuals = [dict(row) for row in tm.list_actuals_for_round(conn, board["id"], round_id)]
        scores = [_score_dict(row) for row in tm.list_scores(conn, board["id"], round_id)]
    return {
        "round": dict(round_row),
        "seals": seals,
        "actuals": [{"bench": a["bench"], "wait_minutes": float(a["wait_minutes"]),
                     "arrived_at": a["arrived_at"]} for a in actuals],
        "scores": scores,
        "scored": bool(round_row["scored_at"]),
    }


# ---------------------------------------------------------------------------
# Read models and pairing evaluation
# ---------------------------------------------------------------------------


def board_overview(board_id) -> dict:
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        rounds = tm.list_rounds(conn, board["id"])
        seals = tm.list_seals(conn, board["id"])
        actuals = tm.list_actuals(conn, board["id"])
        scores = tm.list_scores(conn, board["id"])
        swaps = tm.list_swaps(conn, board["id"], limit=100)
        models = conn.execute(
            "SELECT model_id, registered_as, registered_at FROM trial_models WHERE board_id = %s "
            "ORDER BY registered_at, model_id",
            (board["id"],),
        ).fetchall()
    ledger = trial.TrialLedger.from_facts(
        benches=tuple(board["benches"]), incumbent_model_id=board["incumbent_model_id"],
        min_common_rounds=board["min_common_rounds"], strict_blind=board["strict_blind"],
        rule_version=board["rule_version"], name=board["name"],
        rounds=rounds, seals=seals, actuals=actuals,
    )
    evaluations = {
        model_id: trial.pairing_basis_summary(ledger.pairing_evaluation(model_id))
        for model_id in ledger.models
        if model_id != board["incumbent_model_id"]
    }
    return {
        "id": board["id"],
        "name": board["name"],
        "benches": list(board["benches"]),
        "incumbent_model_id": board["incumbent_model_id"],
        "min_common_rounds": board["min_common_rounds"],
        "strict_blind": board["strict_blind"],
        "rule_version": board["rule_version"],
        "dataset_id": board.get("dataset_id"),
        "created_at": board["created_at"],
        "updated_at": board["updated_at"],
        "swap_seq": board["swap_seq"],
        "models": [dict(model) for model in models],
        "rounds": [
            {"round_id": r["round_id"], "window_index": r["window_index"], "seq": r["seq"],
             "opened_at": r["opened_at"], "scored_at": r["scored_at"]}
            for r in rounds
        ],
        "counts": {"rounds": len(rounds), "seals": len(seals), "actuals": len(actuals),
                   "scores": len(scores), "swaps": len(swaps)},
        "candidate_evaluations": evaluations,
        "swaps": [_swap_summary(row) for row in swaps],
        "gate_rule": {
            "min_common_rounds": board["min_common_rounds"],
            "metric": "mean_absolute_error_minutes",
            "improvement": "strictly lower MAE on both benches",
            "scoring": "after both benches' actuals arrive",
            "sealing": "before the round opens; sealed forecasts are immutable",
        },
    }


def pairings(board_id, candidate: str | None = None, incumbent: str | None = None) -> dict:
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        ledger = _load_ledger(conn, board)
    if candidate is not None:
        evaluation = ledger.pairing_evaluation(str(candidate), str(incumbent) if incumbent else None)
        return {"board_id": str(board_id), "pairing": evaluation}
    candidates = [model_id for model_id in ledger.models if model_id != ledger.incumbent_id]
    return {
        "board_id": str(board_id),
        "incumbent_model_id": ledger.incumbent_id,
        "pairings": [ledger.pairing_evaluation(model_id) for model_id in candidates],
    }


# ---------------------------------------------------------------------------
# Swap decisions and read-back
# ---------------------------------------------------------------------------


def swap(board_id, payload, actor_id, key: str | None = None) -> dict:
    payload = _with_header_key(payload if isinstance(payload, dict) else {}, key)
    try:
        request = trial.normalize_swap_payload(payload)
    except trial.TrialRuleError as error:
        raise Problem(422, "invalid_trial_swap", str(error)) from None

    with pool.connection() as conn:
        board = _board_or_404(conn, board_id, lock=True)
        if request["request_key"]:
            prior_request = tm.get_swap_request(conn, board["id"], request["request_key"])
            if prior_request is not None:
                prior = tm.get_swap(conn, board["id"], prior_request["swap_id"])
                if prior is not None:
                    return _swap_dict(prior, idempotent_replay=True)

        ledger = _load_ledger(conn, board)
        try:
            decision = ledger.propose_swap(
                request["candidate_model_id"],
                actor_id=str(actor_id) if actor_id is not None else None,
                reason=request["reason"],
                request_key=request["request_key"],
                at=request["at"],
                swap_id=request["swap_id"] or str(uuid4()),
            )
        except trial.SwapGateRejected as error:
            raise Problem(
                409, "swap_gate_not_met", str(error),
                payload={"evaluation": error.evaluation, "candidate_model_id": request["candidate_model_id"],
                         "incumbent_model_id": board["incumbent_model_id"]},
            ) from None
        except trial.TrialRuleError as error:
            raise Problem(422, "invalid_trial_swap", str(error)) from None

        try:
            row = tm.commit_swap(conn, board["id"], decision, actor_id)
        except UniqueViolation:
            # The board row lock and the upfront request-key check serialize
            # concurrent commits; a violation here means a racing duplicate.
            # The transaction is aborted, so do not query it further.
            raise Problem(409, "swap_conflict",
                           "A concurrent swap changed the board; retry the proposal.") from None
        audit.record(conn, actor_id, "trial.model_swapped", board["id"], {
            "swap_id": decision["swap_id"],
            "candidate_model_id": decision["candidate_model_id"],
            "displaced_model_id": decision["displaced_model_id"],
            "pairing_key": decision["pairing_key"],
            "common_round_count": decision["common_round_count"],
        })

    body = _swap_dict(row)
    body["evaluation"] = decision["evaluation"]
    body["idempotent_replay"] = False
    return body


def list_swaps(board_id, limit: int = 100, offset: int = 0) -> list[dict]:
    with pool.connection() as conn:
        _board_or_404(conn, board_id)
        rows = tm.list_swaps(conn, board_id, limit, offset)
    return [_swap_summary(row) for row in rows]


def get_swap(board_id, swap_id) -> dict:
    try:
        swap_uuid = UUID(str(swap_id))
    except (ValueError, TypeError):
        raise Problem(404, "trial_swap_missing", f"Swap decision {swap_id!r} was not found.") from None
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        row = tm.get_swap(conn, board["id"], swap_uuid)
    if row is None:
        raise Problem(404, "trial_swap_missing", "Swap decision was not found on this board.")
    return _swap_dict(row)


def ledger_readback(board_id) -> dict:
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        ledger = _load_ledger(conn, board)
        swap_rows = tm.list_swap_details(conn, board["id"], limit=500)
    state = ledger.export_state()
    return {
        "board": {key: board[key] for key in (
            "id", "name", "benches", "incumbent_model_id", "min_common_rounds",
            "strict_blind", "rule_version", "created_at", "updated_at", "swap_seq")},
        "state": state,
        "swap_decisions": [_swap_dict(row) for row in swap_rows],
        "readback_note": (
            "Each swap decision stores the pairing basis computed against the model "
            "actually displaced at commit: common round ids, per-bench MAEs and "
            "per-round errors with seal digests."
        ),
    }


# ---------------------------------------------------------------------------
# Row replay (optional convenience entry point)
# ---------------------------------------------------------------------------


def replay(board_id, payload, actor_id) -> dict:
    if not isinstance(payload, dict):
        raise Problem(422, "invalid_trial_replay", "Replay payload must be a JSON object.")
    rows = payload.get("rows") or payload.get("observations") or payload.get("records")
    predictors = payload.get("predictors") or payload.get("predictor_models") or payload.get("models")
    if not isinstance(rows, list) or not rows:
        raise Problem(422, "invalid_trial_replay", "Replay requires a non-empty rows array.")
    if not isinstance(predictors, dict) or not predictors:
        raise Problem(422, "invalid_trial_replay",
                      "Replay requires a predictors map of model_id -> predictor name "
                      "(last_value, trailing_mean_3, arima_order_2, ...).")
    with pool.connection() as conn:
        board = _board_or_404(conn, board_id)
        try:
            ledger = trial.replay_ledger(
                rows, predictors,
                benches=tuple(board["benches"]),
                incumbent=board["incumbent_model_id"],
                min_common_rounds=board["min_common_rounds"],
                strict_blind=board["strict_blind"],
                auto_swap=bool(payload.get("auto_swap", False)),
            )
        except trial.TrialRuleError as error:
            raise Problem(422, "invalid_trial_replay", str(error)) from None
        state = ledger.export_state()
        try:
            for round_ in state["rounds"].values():
                tm.ensure_round(conn, board["id"], round_["round_id"], round_["window_index"])
            for seal in state["seals"]:
                tm.insert_seal(conn, board["id"], seal)
                tm.insert_model(conn, board["id"], seal["model_id"], role="model")
            for actual in state["actuals"]:
                tm.insert_actual(conn, board["id"], actual)
            tm.insert_scores(conn, board["id"], state["scores"])
            for round_id in state["round_order"]:
                if all((round_id, bench) in {(a["round_id"], a["bench"]) for a in state["actuals"]}
                       for bench in board["benches"]):
                    tm.mark_round_scored(conn, board["id"], round_id)
            for decision in state["swaps"]:
                tm.commit_swap(conn, board["id"], decision, actor_id)
            audit.record(conn, actor_id, "trial.replayed", board["id"],
                        {"rows": len(rows), "rounds": len(state["round_order"]),
                         "swaps": len(state["swaps"])})
        except UniqueViolation:
            raise Problem(409, "trial_board_not_empty",
                           "Replay into a board that already contains conflicting ledger facts; "
                           "create a fresh board for a replay.") from None
    return board_overview(board_id)
