"""Public facade for damage circuit breaker state machine and OOD free-energy gating."""

from pallet_load_ab.damage_breaker_gate.contracts import (
    BREAKER_STATES,
    BreakerDecision,
    BreakerPolicy,
    InvalidBreakerInputError,
    OODAssessment,
)
from pallet_load_ab.damage_breaker_gate.service import (
    DamageBreakerGateService,
    calibrated_softmax,
    compute_ece,
    shifted_logsumexp,
)

__all__ = [
    "BREAKER_STATES",
    "BreakerDecision",
    "BreakerPolicy",
    "DamageBreakerGateService",
    "InvalidBreakerInputError",
    "OODAssessment",
    "calibrated_softmax",
    "compute_ece",
    "shifted_logsumexp",
]
