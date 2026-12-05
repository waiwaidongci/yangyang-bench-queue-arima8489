"""Compatibility re-export of the sealed blind-trial rule engine."""

from src.domain.trial import *  # noqa: F401,F403
from src.domain.trial import (  # noqa: F401
    MIN_COMMON_ROUNDS,
    RULE_VERSION,
    SealConflict,
    SwapGateRejected,
    TrialRuleError,
    TrialLedger,
    evaluate_pairing,
    replay_ledger,
)

BlindTrialLedger = TrialLedger
SealedForecastLedger = TrialLedger
