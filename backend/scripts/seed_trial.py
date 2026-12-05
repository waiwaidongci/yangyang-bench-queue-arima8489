"""Idempotently populate the two-bench trial-swap demo board.

The script drives the same service API used by the HTTP routes with a compact,
fully deterministic five-round blind scenario:

* ``incumbent-persistence`` (M0) forecasts poorly;
* ``candidate-ar2`` (C1) beats M0 on both benches over the five common rounds
  and takes over;
* ``candidate-ma3`` (C2) then pairs with the successor C1; the five rounds
  sealed before the first swap remain common and C2's MAE is lower on both
  benches, so the second swap records C1 as the actually displaced model.

Run inside the container::

    docker compose exec -T backend python -m scripts.seed_trial

or locally with DATABASE_URL pointing at PostgreSQL::

    cd backend && DATABASE_URL=... python -m scripts.seed_trial
"""

import json
import logging

from src.database import pool
from src.services import trials as trial_service

logger = logging.getLogger(__name__)

BOARD_NAME = "puan-two-bench-trial-B41"

# (actuals, M0 predictions, C1 predictions, C2 predictions) per round.
SCENARIO = [
    ({"copper": 20.0, "tin": 10.0}, {"copper": 19.0, "tin": 9.0},
     {"copper": 20.2, "tin": 9.8}, {"copper": 20.1, "tin": 10.1}),
    ({"copper": 22.0, "tin": 12.0}, {"copper": 20.0, "tin": 10.0},
     {"copper": 21.8, "tin": 12.2}, {"copper": 22.1, "tin": 11.9}),
    ({"copper": 21.0, "tin": 11.0}, {"copper": 23.0, "tin": 13.0},
     {"copper": 21.1, "tin": 10.9}, {"copper": 20.9, "tin": 11.1}),
    ({"copper": 23.0, "tin": 13.0}, {"copper": 21.0, "tin": 11.0},
     {"copper": 22.8, "tin": 13.1}, {"copper": 23.1, "tin": 12.9}),
    ({"copper": 20.5, "tin": 10.5}, {"copper": 22.5, "tin": 12.5},
     {"copper": 20.6, "tin": 10.4}, {"copper": 20.4, "tin": 10.6}),
]

INCUMBENT = "incumbent-persistence"
CANDIDATE_FIRST = "candidate-ar2"
CANDIDATE_SECOND = "candidate-ma3"


def existing_board_id(conn) -> str | None:
    row = conn.execute("SELECT id FROM trial_boards WHERE name = %s", (BOARD_NAME,)).fetchone()
    return str(row["id"]) if row else None


def board_swap_count(conn, board_id: str) -> int:
    return conn.execute(
        "SELECT count(*) AS n FROM trial_swaps WHERE board_id = %s", (board_id,),
    ).fetchone()["n"]


def seed_trial_demo() -> dict:
    """Create the demo board and replay the scripted swap lineage.

    Idempotent for a completed seed (the board name is seed-owned); a partial
    board left by an interrupted run is removed and rebuilt.
    """
    with pool.connection() as conn:
        board_id = existing_board_id(conn)
        if board_id is not None and board_swap_count(conn, board_id) >= 2:
            logger.info("Trial demo board %s already complete; skipping seed.", board_id)
            return {"board_name": BOARD_NAME, "board_id": board_id, "created": False, "swaps": 2}
        if board_id is not None:
            logger.warning("Removing incomplete trial demo board %s before reseeding.", board_id)
            conn.execute("DELETE FROM trial_boards WHERE id = %s", (board_id,))

    board = trial_service.create_board({
        "name": BOARD_NAME,
        "benches": ["copper", "tin"],
        "incumbent_model_id": INCUMBENT,
        "candidate_model_ids": [CANDIDATE_FIRST, CANDIDATE_SECOND],
        "min_common_rounds": 4,
        "strict_blind": True,
    }, None)
    board_id = board["id"]

    for index, (actual, m0, c1, c2) in enumerate(SCENARIO, start=1):
        round_id = f"B41-R{index:02d}"
        for model_id, predictions in (
            (INCUMBENT, m0), (CANDIDATE_FIRST, c1), (CANDIDATE_SECOND, c2),
        ):
            trial_service.seal(board_id, {
                "round_id": round_id, "window_index": 40 + index,
                "model_id": model_id, "predictions": predictions,
                "input_digest": f"demo-history-{round_id}-{model_id}",
            }, None)
        scoring = None
        for bench, minutes in actual.items():
            result = trial_service.record_actual(
                board_id, {"round_id": round_id, "bench": bench, "wait_minutes": minutes}, None)
            scoring = result["scoring"]
        if not scoring or not scoring["scored"]:
            raise RuntimeError(f"Demo round {round_id} did not score after both actuals.")

    first = trial_service.swap(board_id, {"candidate_model_id": CANDIDATE_FIRST}, None)
    second = trial_service.swap(board_id, {
        "candidate_model_id": CANDIDATE_SECOND, "request_key": "demo-lineage-c2",
    }, None)

    overview = trial_service.board_overview(board_id)
    return {
        "board_name": BOARD_NAME,
        "board_id": board_id,
        "created": True,
        "rounds": overview["counts"]["rounds"],
        "seals": overview["counts"]["seals"],
        "scores": overview["counts"]["scores"],
        "swaps": [
            {"swap_id": first["swap_id"], "candidate": first["candidate_model_id"],
             "displaced": first["displaced_model_id"]},
            {"swap_id": second["swap_id"], "candidate": second["candidate_model_id"],
             "displaced": second["displaced_model_id"]},
        ],
        "readback": f"/api/trial-swaps/{board_id}/swaps/{{swap_id}}",
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    pool.open(wait=True)
    try:
        print(json.dumps(seed_trial_demo(), ensure_ascii=False, indent=2, default=str))
    finally:
        pool.close()
