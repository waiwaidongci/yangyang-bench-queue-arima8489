"""Use a single store for run identity, job leases and run decisions."""

from uuid import uuid4

from psycopg.types.json import Jsonb

from src.database import pool
from src.errors import Problem
from src.models import audit, datasets


SUMMARY = "id, dataset_id, parameters, state, attempts, created_at, finished_at, failure"


def submit(data, actor_id, key):
    parameters = data.parameters.model_dump()
    with pool.connection() as conn:
        if datasets.retrieve(conn, data.dataset_id) is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        result = conn.execute(
            f"""INSERT INTO runs(id,dataset_id,parameters,created_by,request_key)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT(created_by,request_key) DO NOTHING
            RETURNING {SUMMARY}""",
            (uuid4(), data.dataset_id, Jsonb(parameters), actor_id, key),
        ).fetchone()
        if result is not None:
            audit.record(conn, actor_id, "run.queued", result["id"], {"dataset_id": str(data.dataset_id)})
            return result, True
        existing = conn.execute(
            f"SELECT {SUMMARY} FROM runs WHERE created_by=%s AND request_key=%s", (actor_id, key),
        ).fetchone()
        if existing["dataset_id"] != data.dataset_id or existing["parameters"] != parameters:
            raise Problem(409, "request_key_conflict", "Use a different idempotency key for this run.")
        return existing, False


def require_run(conn, run_id, *, lock=False):
    statement = "SELECT * FROM runs WHERE id=%s FOR UPDATE" if lock else "SELECT * FROM runs WHERE id=%s"
    record = conn.execute(statement, (run_id,)).fetchone()
    if record is None:
        raise Problem(404, "run_missing", "Run was not found.")
    return record


def fetch_review(conn, run_id):
    return conn.execute(
        """SELECT r.run_id, r.verdict, r.note, r.created_at, u.username AS reviewer
        FROM reviews r JOIN users u ON u.id=r.reviewer_id WHERE r.run_id=%s""", (run_id,),
    ).fetchone()


def save_review(conn, run_id, actor_id, decision):
    conn.execute(
        "INSERT INTO reviews(run_id,reviewer_id,verdict,note) VALUES (%s,%s,%s,%s)",
        (run_id, actor_id, decision.verdict.value, decision.note),
    )


def detail(run_id):
    with pool.connection() as conn:
        return require_run(conn, run_id)


def list_runs(state, limit, offset):
    entries = f"SELECT {SUMMARY} FROM runs"
    condition = " WHERE state=%s" if state is not None else ""
    args = () if state is None else (state.value,)
    with pool.connection() as conn:
        return conn.execute(
            entries + condition + " ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s",
            (*args, limit, offset),
        ).fetchall()


def claim(conn):
    job = conn.execute(
        """WITH candidate AS (
            SELECT id FROM runs
            WHERE state='queued' OR (state='running' AND lease_until<now() AND attempts<3)
            ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1
        ) UPDATE runs r SET state='running', attempts=r.attempts+1, claim_token=%s,
            lease_until=now()+interval '3 minutes'
        FROM candidate c WHERE r.id=c.id RETURNING r.*""", (uuid4(),),
    ).fetchone()
    if job is None:
        conn.execute(
            """UPDATE runs SET state='failed', failure='Worker lease expired three times.',
            finished_at=now(), claim_token=NULL, lease_until=NULL
            WHERE state='running' AND lease_until<now() AND attempts>=3"""
        )
    return job


def finish(conn, run_id, claim_token, report, failure):
    state = "failed" if failure else "succeeded"
    payload = Jsonb(report) if report is not None else None
    return conn.execute(
        """UPDATE runs SET state=%s, report=%s, failure=%s, finished_at=now(),
        lease_until=NULL, claim_token=NULL WHERE id=%s AND claim_token=%s AND state='running' RETURNING id""",
        (state, payload, failure, run_id, claim_token),
    ).fetchone()
