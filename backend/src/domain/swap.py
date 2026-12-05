"""Compatibility re-export of the trial-swap rule engine (swap vocabulary)."""

from src.domain.trial import *  # noqa: F401,F403
from src.domain.trial import (  # noqa: F401
    MIN_COMMON_ROUNDS,
    RULE_VERSION,
    ActualConflict,
    SealConflict,
    SwapGateRejected,
    TrialRuleError,
    TrialLedger,
    evaluate_pairing,
    evaluate_swap_gate,
    replay_ledger,
)

SwapLedger = TrialLedger
TrialSwapLedger = TrialLedger
ModelSwapLedger = TrialLedger
