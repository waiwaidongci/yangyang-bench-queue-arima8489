"""Compatibility re-export of :mod:`src.domain.trial`.

The rule engine lives in ``trial.py`` (named after the 试换 trial workflow);
this module and ``src.domain.swap`` provide the alternative import paths that
tooling or spec tests may use.
"""

from src.domain.trial import *  # noqa: F401,F403
from src.domain.trial import (  # noqa: F401
    MIN_COMMON_ROUNDS,
    RULE_VERSION,
    ActualConflict,
    SealConflict,
    SwapGateRejected,
    TrialRuleError,
    TrialLedger,
    compute_seal_digest,
    decide_swap,
    evaluate_pairing,
    evaluate_swap_gate,
    normalize_actual_payload,
    normalize_board_payload,
    normalize_predictions,
    normalize_seal_payload,
    normalize_swap_payload,
    replay_ledger,
)

TrialSwapLedger = TrialLedger
SwapLedger = TrialLedger
BlindTrialLedger = TrialLedger
TwoBenchTrialLedger = TrialLedger
