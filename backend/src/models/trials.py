"""SQL access for the two-bench trial-swap ledger.

Every function takes an open psycopg connection (the service owns the
transaction via ``pool.connection()``).  The swap path locks the board row with
``FOR UPDATE`` so concurrent swap proposals serialize and the winner's basis
always names the model actually displaced at commit.
"""

from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from src.domain import trial


def _uuid(value) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


# ---------------------------------------------------------------------------
# Boards and models
# ---------------------------------------------------------------------------


def insert_board(conn, spec: dict, actor_id) -> dict:
    board_id = uuid4()
    row = conn.execute(
        """
        INSERT INTO trial_boards
            (id, name, benches, incumbent_model_id, min_common_rounds,
             strict_blind, rule_version, dataset_id, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            board_id, spec["name"], Jsonb(list(spec["benches"])), spec["incumbent_model_id"],
            spec["min_common_rounds"], spec["strict_blind"], spec["rule_version"],
            _uuid(spec["dataset_id"]) if spec.get("dataset_id") else None, actor_id,
        ),
    ).fetchone()
    conn.execute(
        "INSERT INTO trial_models(board_id, model_id, registered_as) VALUES (%s, %s, 'incumbent') "
        "ON CONFLICT (board_id, model_id) DO NOTHING",
        (board_id, spec["incumbent_model_id"]),
    )
    for model_id in spec["candidate_model_ids"]:
        insert_model(conn, board_id, model_id, role="candidate")
    return row


def insert_model(conn, board_id, model_id: str, *, role: str = "candidate") -> None:
    conn.execute(
        "INSERT INTO trial_models(board_id, model_id, registered_as) VALUES (%s, %s, %s) "
        "ON CONFLICT (board_id, model_id) DO NOTHING",
        (_uuid(board_id) if not isinstance(board_id, UUID) else board_id, model_id, role),
    )


def get_board(conn, board_id, *, lock: bool = False) -> dict | None:
    statement = "SELECT * FROM trial_boards WHERE id = %s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (_uuid(board_id),)).fetchone()


def list_boards(conn, limit: int, offset: int) -> list[dict]:
    return conn.execute(
        """
        SELECT b.id, b.name, b.benches, b.incumbent_model_id, b.min_common_rounds,
               b.strict_blind, b.rule_version, b.created_at, b.updated_at, b.swap_seq,
               (SELECT count(*) FROM trial_swaps s WHERE s.board_id = b.id) AS swap_count,
               (SELECT count(*) FROM trial_rounds r WHERE r.board_id = b.id) AS round_count
        FROM trial_boards b
        ORDER BY b.created_at DESC, b.id DESC
        LIMIT %s OFFSET %s
        """,
        (limit, offset),
    ).fetchall()


# ---------------------------------------------------------------------------
# Rounds
# ---------------------------------------------------------------------------


def ensure_round(conn, board_id, round_id: str, window_index: int | None) -> dict:
    return conn.execute(
        """
        INSERT INTO trial_rounds (board_id, round_id, window_index, seq)
        VALUES (%s, %s, %s,
                COALESCE((SELECT max(seq) + 1 FROM trial_rounds WHERE board_id = %s), 1))
        ON CONFLICT (board_id, round_id) DO UPDATE
            SET window_index = COALESCE(trial_rounds.window_index, EXCLUDED.window_index)
        RETURNING *
        """,
        (_uuid(board_id), round_id, window_index, _uuid(board_id)),
    ).fetchone()


def list_rounds(conn, board_id) -> list[dict]:
    return conn.execute(
        "SELECT * FROM trial_rounds WHERE board_id = %s ORDER BY seq, round_id",
        (_uuid(board_id),),
    ).fetchall()


def get_round(conn, board_id, round_id: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM trial_rounds WHERE board_id = %s AND round_id = %s",
        (_uuid(board_id), round_id),
    ).fetchone()


def mark_round_scored(conn, board_id, round_id: str) -> None:
    conn.execute(
        "UPDATE trial_rounds SET scored_at = now() WHERE board_id = %s AND round_id = %s AND scored_at IS NULL",
        (_uuid(board_id), round_id),
    )


# ---------------------------------------------------------------------------
# Seals and actuals
# ---------------------------------------------------------------------------


def insert_seal(conn, board_id, spec: dict) -> dict | None:
    return conn.execute(
        """
        INSERT INTO trial_seals
            (board_id, round_id, model_id, predictions, input_digest, seal_digest, request_key)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (board_id, round_id, model_id) DO NOTHING
        RETURNING *
        """,
        (
            _uuid(board_id), spec["round_id"], spec["model_id"], Jsonb(spec["predictions"]),
            spec["input_digest"],
            trial.compute_seal_digest(
                round_id=spec["round_id"], model_id=spec["model_id"],
                predictions=spec["predictions"], input_digest=spec["input_digest"],
            ),
            spec.get("request_key"),
        ),
    ).fetchone()


def get_seal(conn, board_id, round_id: str, model_id: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM trial_seals WHERE board_id = %s AND round_id = %s AND model_id = %s",
        (_uuid(board_id), round_id, model_id),
    ).fetchone()


def get_seal_by_request_key(conn, board_id, request_key: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM trial_seals WHERE board_id = %s AND request_key = %s",
        (_uuid(board_id), request_key),
    ).fetchone()


def list_seals(conn, board_id) -> list[dict]:
    return conn.execute(
        "SELECT * FROM trial_seals WHERE board_id = %s ORDER BY sealed_at, round_id, model_id",
        (_uuid(board_id),),
    ).fetchall()


def has_any_actual(conn, board_id, round_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM trial_actuals WHERE board_id = %s AND round_id = %s LIMIT 1",
        (_uuid(board_id), round_id),
    ).fetchone()
    return row is not None


def insert_actual(conn, board_id, spec: dict) -> dict | None:
    return conn.execute(
        """
        INSERT INTO trial_actuals (board_id, round_id, bench, wait_minutes, request_key)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (board_id, round_id, bench) DO NOTHING
        RETURNING *
        """,
        (_uuid(board_id), spec["round_id"], spec["bench"], spec["wait_minutes"], spec.get("request_key")),
    ).fetchone()


def get_actual(conn, board_id, round_id: str, bench: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM trial_actuals WHERE board_id = %s AND round_id = %s AND bench = %s",
        (_uuid(board_id), round_id, bench),
    ).fetchone()


def list_actuals(conn, board_id) -> list[dict]:
    return conn.execute(
        "SELECT * FROM trial_actuals WHERE board_id = %s ORDER BY arrived_at, round_id, bench",
        (_uuid(board_id),),
    ).fetchall()


def list_actuals_for_round(conn, board_id, round_id: str) -> list[dict]:
    return conn.execute(
        "SELECT * FROM trial_actuals WHERE board_id = %s AND round_id = %s",
        (_uuid(board_id), round_id),
    ).fetchall()


# ---------------------------------------------------------------------------
# Scores
# ---------------------------------------------------------------------------


def insert_scores(conn, board_id, scores: list[dict]) -> None:
    if not scores:
        return
    payload = [
        (
            _uuid(board_id), s["round_id"], s["model_id"], s["bench"],
            s["actual_minutes"], s["predicted_minutes"], s["abs_error_minutes"], s["seal_digest"],
        )
        for s in scores
    ]
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO trial_scores
                (board_id, round_id, model_id, bench, actual_minutes, predicted_minutes,
                 abs_error_minutes, seal_digest)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (board_id, round_id, model_id, bench) DO NOTHING
            """,
            payload,
        )


def list_scores(conn, board_id, round_id: str | None = None) -> list[dict]:
    if round_id is None:
        return conn.execute("SELECT * FROM trial_scores WHERE board_id = %s ORDER BY round_id, model_id, bench",
                            (_uuid(board_id),)).fetchall()
    return conn.execute(
        "SELECT * FROM trial_scores WHERE board_id = %s AND round_id = %s ORDER BY model_id, bench",
        (_uuid(board_id), round_id),
    ).fetchall()


# ---------------------------------------------------------------------------
# Swaps
# ---------------------------------------------------------------------------


def get_swap_request(conn, board_id, request_key: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM trial_swap_requests WHERE board_id = %s AND request_key = %s",
        (_uuid(board_id), request_key),
    ).fetchone()


def insert_swap_request(conn, board_id, request_key: str, swap_id) -> None:
    conn.execute(
        "INSERT INTO trial_swap_requests (board_id, request_key, swap_id) VALUES (%s, %s, %s) "
        "ON CONFLICT (board_id, request_key) DO NOTHING",
        (_uuid(board_id), request_key, _uuid(swap_id)),
    )


def commit_swap(conn, board_id, decision: dict, actor_id) -> dict:
    swap_id = _uuid(decision["swap_id"])
    row = conn.execute(
        """
        INSERT INTO trial_swaps
            (id, board_id, seq, candidate_model_id, displaced_model_id, pairing_key,
             common_round_ids, common_round_count, min_common_rounds, basis, evidence,
             rule_version, actor_id, reason, request_key)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            swap_id, _uuid(board_id), decision["seq"],
            decision["candidate_model_id"], decision["displaced_model_id"],
            decision["pairing_key"], Jsonb(decision["common_round_ids"]),
            decision["common_round_count"], decision["min_common_rounds"],
            Jsonb(decision["basis"]), Jsonb(decision.get("evidence") or []),
            decision["rule_version"], actor_id, decision.get("reason"), decision.get("request_key"),
        ),
    ).fetchone()
    if decision.get("request_key"):
        insert_swap_request(conn, board_id, decision["request_key"], swap_id)
    conn.execute(
        "UPDATE trial_boards SET incumbent_model_id = %s, swap_seq = swap_seq + 1, updated_at = now() "
        "WHERE id = %s",
        (decision["candidate_model_id"], _uuid(board_id)),
    )
    return row


def list_swaps(conn, board_id, limit: int = 100, offset: int = 0) -> list[dict]:
    return conn.execute(
        """
        SELECT id, board_id, seq, candidate_model_id, displaced_model_id, pairing_key,
               common_round_ids, common_round_count, min_common_rounds, rule_version,
               actor_id, reason, request_key, created_at
        FROM trial_swaps WHERE board_id = %s
        ORDER BY seq DESC, created_at DESC, id DESC LIMIT %s OFFSET %s
        """,
        (_uuid(board_id), limit, offset),
    ).fetchall()


def list_swap_details(conn, board_id, limit: int = 500) -> list[dict]:
    """Full swap rows including the stored pairing basis and evidence."""
    return conn.execute(
        "SELECT * FROM trial_swaps WHERE board_id = %s ORDER BY seq ASC, created_at ASC, id ASC LIMIT %s",
        (_uuid(board_id), limit),
    ).fetchall()


def get_swap(conn, board_id, swap_id) -> dict | None:
    return conn.execute(
        "SELECT * FROM trial_swaps WHERE board_id = %s AND id = %s",
        (_uuid(board_id), _uuid(swap_id)),
    ).fetchone()
