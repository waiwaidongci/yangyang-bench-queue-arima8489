"""Compatibility re-export of the trial-swap service layer."""

from src.services.trials import *  # noqa: F401,F403
from src.services.trials import (  # noqa: F401
    board_overview,
    create_board,
    get_swap,
    ledger_readback,
    list_boards,
    list_swaps,
    pairings,
    record_actual,
    register_model,
    replay,
    round_detail,
    score_round,
    seal,
    swap,
)
