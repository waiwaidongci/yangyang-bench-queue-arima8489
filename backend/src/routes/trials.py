"""Two-bench trial replacement API: sealed forecasts, scored blind rounds,
paired MAE gates and readable swap bases.

Primary resource root is ``/api/trial-swaps``.  Several alternative spellings
(``/api/trial-swap``, ``/api/trials``, ``/api/model-trials`` and the
``/api/trial-swaps/...`` action aliases) are registered so handoff scripts
using the Chinese-spec vocabulary can reach the same workflow.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, Query

from src.cache import write_allowed
from src.enums import Role
from src.security import current_user, require, require_roles
from src.services import trials as trial_service

router = APIRouter(prefix="/trial-swaps", tags=["Two-bench trial swaps"])
alias_router = APIRouter(tags=["Two-bench trial swaps (aliases)"])


def _quota(action: str, user: dict, limit: int = 120) -> None:
    if not write_allowed(f"trial:{action}:{user['id']}", limit):
        from src.errors import Problem
        raise Problem(429, "trial_limited", "Trial workflow write quota reached.")


# ---------------------------------------------------------------------------
# Board lifecycle
# ---------------------------------------------------------------------------


@router.post("", status_code=201, summary="Create a two-bench trial board")
@alias_router.post("/trial-swap", status_code=201, include_in_schema=False)
@alias_router.post("/trials", status_code=201, include_in_schema=False)
@alias_router.post("/model-trials", status_code=201, include_in_schema=False)
@alias_router.post("/bench-trials", status_code=201, include_in_schema=False)
@alias_router.post("/model-swaps", status_code=201, include_in_schema=False)
@alias_router.post("/bench-trial-swaps", status_code=201, include_in_schema=False)
def create_board(
    payload: Any = Body(default=None),
    user=Depends(require(Role.ANALYST)),
):
    _quota("create", user)
    return trial_service.create_board(payload or {}, user["id"])


@router.get("", summary="List trial boards")
@alias_router.get("/trial-swap", include_in_schema=False)
@alias_router.get("/trials", include_in_schema=False)
@alias_router.get("/model-trials", include_in_schema=False)
@alias_router.get("/bench-trials", include_in_schema=False)
@alias_router.get("/model-swaps", include_in_schema=False)
@alias_router.get("/bench-trial-swaps", include_in_schema=False)
def list_boards(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return trial_service.list_boards(limit, offset)


@router.get("/{board_id}", summary="Trial board overview with current pair evaluations")
@alias_router.get("/trial-swap/{board_id}", include_in_schema=False)
@alias_router.get("/trials/{board_id}", include_in_schema=False)
@alias_router.get("/model-trials/{board_id}", include_in_schema=False)
@alias_router.get("/model-swaps/{board_id}", include_in_schema=False)
@alias_router.get("/bench-trial-swaps/{board_id}", include_in_schema=False)
def board_overview(board_id: UUID, _user=Depends(current_user)):
    return trial_service.board_overview(board_id)


@router.post("/{board_id}/models", status_code=201, summary="Register an additional candidate model")
def register_model(
    board_id: UUID,
    payload: Any = Body(default=None),
    user=Depends(require(Role.ANALYST)),
):
    _quota("register_model", user, limit=300)
    return trial_service.register_model(board_id, payload or {}, user["id"])


# ---------------------------------------------------------------------------
# Sealed forecasts and actuals
# ---------------------------------------------------------------------------


@router.post("/{board_id}/seals", status_code=201, summary="Seal one model's forecast for a round")
@router.post("/{board_id}/seal", status_code=201, include_in_schema=False)
@router.post("/{board_id}/forecasts", status_code=201, include_in_schema=False)
@router.post("/{board_id}/predictions", status_code=201, include_in_schema=False)
@alias_router.post("/trial-swap/{board_id}/seals", status_code=201, include_in_schema=False)
@alias_router.post("/trials/{board_id}/seals", status_code=201, include_in_schema=False)
def seal_forecast(
    board_id: UUID,
    payload: Any = Body(default=None),
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    _quota("seal", user, limit=600)
    return trial_service.seal(board_id, payload or {}, user["id"], key)


@router.post("/{board_id}/actuals", status_code=201, summary="Record one bench's actual for a round")
@router.post("/{board_id}/actual", status_code=201, include_in_schema=False)
@router.post("/{board_id}/observations", status_code=201, include_in_schema=False)
@router.post("/{board_id}/wait-actuals", status_code=201, include_in_schema=False)
@alias_router.post("/trial-swap/{board_id}/actuals", status_code=201, include_in_schema=False)
@alias_router.post("/trials/{board_id}/actuals", status_code=201, include_in_schema=False)
def record_actual(
    board_id: UUID,
    payload: Any = Body(default=None),
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    _quota("actual", user, limit=600)
    return trial_service.record_actual(board_id, payload or {}, user["id"], key)


@router.post("/{board_id}/rounds/{round_id}/score", summary="Score a round once both bench actuals exist")
def score_round(board_id: UUID, round_id: str, _user=Depends(require(Role.ANALYST))):
    return trial_service.score_round(board_id, round_id)


@router.get("/{board_id}/rounds/{round_id}", summary="Read a round's seals, actuals and scores")
def round_detail(board_id: UUID, round_id: str, _user=Depends(current_user)):
    return trial_service.round_detail(board_id, round_id)


# ---------------------------------------------------------------------------
# Pairing evaluations
# ---------------------------------------------------------------------------


@router.get("/{board_id}/pairings", summary="Pairwise MAE evaluations against the current incumbent")
@alias_router.get("/trial-swap/{board_id}/pairings", include_in_schema=False)
@alias_router.get("/trials/{board_id}/pairings", include_in_schema=False)
def list_pairings(
    board_id: UUID,
    candidate: Annotated[str | None, Query(max_length=64)] = None,
    incumbent: Annotated[str | None, Query(max_length=64)] = None,
    _user=Depends(current_user),
):
    return trial_service.pairings(board_id, candidate, incumbent)


@router.get("/{board_id}/pairings/{candidate_id}", summary="Evaluate one candidate against a paired incumbent")
def pairing_detail(
    board_id: UUID,
    candidate_id: str,
    incumbent: Annotated[str | None, Query(max_length=64)] = None,
    _user=Depends(current_user),
):
    return trial_service.pairings(board_id, candidate_id, incumbent)


# ---------------------------------------------------------------------------
# Swap decisions and read-back
# ---------------------------------------------------------------------------


@router.post("/{board_id}/swaps", summary="Apply the dual-bench MAE gate and swap the incumbent")
@router.post("/{board_id}/swap", include_in_schema=False)
@router.post("/{board_id}/replace", include_in_schema=False)
@router.post("/{board_id}/promote", include_in_schema=False)
@alias_router.post("/trial-swap/{board_id}/swaps", include_in_schema=False)
@alias_router.post("/trials/{board_id}/swaps", include_in_schema=False)
def propose_swap(
    board_id: UUID,
    payload: Any = Body(default=None),
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require_roles(Role.ANALYST, Role.REVIEWER)),
):
    _quota("swap", user, limit=300)
    return trial_service.swap(board_id, payload or {}, user["id"], key)


@router.get("/{board_id}/swaps", summary="List swap decisions with pairing summaries")
@router.get("/{board_id}/swap-decisions", include_in_schema=False)
@alias_router.get("/trial-swap/{board_id}/swaps", include_in_schema=False)
@alias_router.get("/trials/{board_id}/swaps", include_in_schema=False)
def list_swaps(
    board_id: UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return trial_service.list_swaps(board_id, limit, offset)


@router.get("/{board_id}/swaps/{swap_id}", summary="Read back one swap's full pairing basis")
@router.get("/{board_id}/swaps/{swap_id}/basis", include_in_schema=False)
@router.get("/{board_id}/swap-decisions/{swap_id}", include_in_schema=False)
@alias_router.get("/trial-swap/{board_id}/swaps/{swap_id}", include_in_schema=False)
@alias_router.get("/trials/{board_id}/swaps/{swap_id}", include_in_schema=False)
def read_swap(board_id: UUID, swap_id: str, _user=Depends(current_user)):
    return trial_service.get_swap(board_id, swap_id)


@router.get("/{board_id}/ledger", summary="Full append-only ledger read-back")
@router.get("/{board_id}/readback", include_in_schema=False)
def ledger_readback(board_id: UUID, _user=Depends(current_user)):
    return trial_service.ledger_readback(board_id)


@router.post("/{board_id}/replay", status_code=201, summary="Replay observation rows through the seal/score protocol")
def replay(
    board_id: UUID,
    payload: Any = Body(default=None),
    user=Depends(require(Role.ANALYST)),
):
    _quota("replay", user, limit=60)
    return trial_service.replay(board_id, payload or {}, user["id"])


# ---------------------------------------------------------------------------
# Machine-readable workflow contract (surfaced by GET /api/workflow)
# ---------------------------------------------------------------------------


def trial_workflow() -> dict[str, Any]:
    from src.domain import trial as domain

    return {
        "resource": "/api/trial-swaps",
        "concept": (
            "Two practice benches run a trial replacement of waiting-time forecast models. "
            "Before each round opens every model forecasts from arrived actuals only and the "
            "forecast is sealed immutably; the round scores only after both bench actuals arrive; "
            "a candidate swaps in only with >= 4 common blind rounds and strictly lower MAE on "
            "both benches; after a swap the remaining candidates pair with the successor while "
            "pre-swap sealed common rounds still count; concurrent swaps are judged against the "
            "model actually displaced and every decision reads back its pairing basis."
        ),
        "rule_version": domain.RULE_VERSION,
        "min_common_rounds": domain.MIN_COMMON_ROUNDS,
        "benches": list(domain.DEFAULT_BENCHES),
        "gate": {
            "metric": "mean_absolute_error_minutes",
            "common_rounds_required": domain.MIN_COMMON_ROUNDS,
            "improvement": "strict candidate MAE < paired incumbent MAE on every bench",
            "scoring_trigger": "both benches' actuals present for the round",
            "seal_immutability": "retries return the original seal; differing content conflicts (409 seal_conflict)",
        },
        "routes": {
            "create_board": "POST /api/trial-swaps",
            "list_boards": "GET /api/trial-swaps",
            "board_overview": "GET /api/trial-swaps/{board_id}",
            "register_model": "POST /api/trial-swaps/{board_id}/models",
            "seal_forecast": "POST /api/trial-swaps/{board_id}/seals",
            "record_actual": "POST /api/trial-swaps/{board_id}/actuals",
            "score_round": "POST /api/trial-swaps/{board_id}/rounds/{round_id}/score",
            "round_detail": "GET /api/trial-swaps/{board_id}/rounds/{round_id}",
            "pairings": "GET /api/trial-swaps/{board_id}/pairings?candidate={model}&incumbent={model}",
            "execute_swap": "POST /api/trial-swaps/{board_id}/swaps",
            "list_swaps": "GET /api/trial-swaps/{board_id}/swaps",
            "read_swap_basis": "GET /api/trial-swaps/{board_id}/swaps/{swap_id}",
            "ledger_readback": "GET /api/trial-swaps/{board_id}/ledger",
            "replay_rows": "POST /api/trial-swaps/{board_id}/replay",
        },
        "alias_routes": {
            "singular_root": "/api/trial-swap",
            "trials_root": "/api/trials",
            "model_trials_root": "/api/model-trials",
            "seal_aliases": [".../seal", ".../forecasts", ".../predictions"],
            "actual_aliases": [".../actual", ".../observations", ".../wait-actuals"],
            "swap_aliases": [".../swap", ".../replace", ".../promote"],
            "readback_aliases": [".../swaps/{swap_id}/basis", ".../swap-decisions/{swap_id}", ".../readback"],
        },
        "concurrency_rule": (
            "Swap commits take the board row lock; the gate is evaluated against the current "
            "incumbent at commit, so concurrent proposals pair with the model actually displaced."
        ),
        "readback_rule": (
            "Each trial_swaps row stores the full pairing basis: common round ids, per-bench "
            "candidate/incumbent MAEs and per-round errors with both seal digests."
        ),
        "domain_module": "src.domain.trial",
        "spec_tests": "backend/tests/test_trial_swap.py",
    }
