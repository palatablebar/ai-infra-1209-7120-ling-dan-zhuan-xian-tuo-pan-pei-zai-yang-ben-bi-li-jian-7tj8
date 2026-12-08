"""Contracts for cargo damage guardrail policy, OOD detection, and breaker transitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

BREAKER_STATES: frozenset[str] = frozenset({"CLOSED", "HALF_OPEN", "OPEN"})


class InvalidBreakerInputError(ValueError):
    """Raised when risk logits, temperatures, or guardrail metrics are malformed."""


@dataclass(frozen=True)
class BreakerPolicy:
    """Guardrail thresholds and physical envelope limits for LTL pallet loading."""

    temperature: float = 1.35
    free_energy_threshold: float = -2.4
    claim_rate_warn: float = 0.018
    claim_rate_trip: float = 0.028
    crush_rate_warn: float = 0.022
    crush_rate_trip: float = 0.035
    z_score_trip: float = 3.0
    max_load_ratio_envelope: float = 1.05
    max_volume_ratio_envelope: float = 1.02
    min_crush_margin_ratio: float = 0.85

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BreakerPolicy:
        return cls(
            temperature=float(raw.get("temperature", 1.35)),
            free_energy_threshold=float(raw.get("free_energy_threshold", -2.4)),
            claim_rate_warn=float(raw.get("claim_rate_warn", 0.018)),
            claim_rate_trip=float(raw.get("claim_rate_trip", 0.028)),
            crush_rate_warn=float(raw.get("crush_rate_warn", 0.022)),
            crush_rate_trip=float(raw.get("crush_rate_trip", 0.035)),
            z_score_trip=float(raw.get("z_score_trip", 3.0)),
            max_load_ratio_envelope=float(raw.get("max_load_ratio_envelope", 1.05)),
            max_volume_ratio_envelope=float(raw.get("max_volume_ratio_envelope", 1.02)),
            min_crush_margin_ratio=float(raw.get("min_crush_margin_ratio", 0.85)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": self.temperature,
            "free_energy_threshold": self.free_energy_threshold,
            "claim_rate_warn": self.claim_rate_warn,
            "claim_rate_trip": self.claim_rate_trip,
            "crush_rate_warn": self.crush_rate_warn,
            "crush_rate_trip": self.crush_rate_trip,
            "z_score_trip": self.z_score_trip,
            "max_load_ratio_envelope": self.max_load_ratio_envelope,
            "max_volume_ratio_envelope": self.max_volume_ratio_envelope,
            "min_crush_margin_ratio": self.min_crush_margin_ratio,
        }


@dataclass(frozen=True)
class OODAssessment:
    """Calibrated risk probabilities, Helmholtz free energy, and OOD decision."""

    request_id: str
    config_hash: str
    cache_hit: bool
    is_ood: bool
    free_energy: float
    logsumexp: float
    calibrated_probs: tuple[float, ...]
    max_confidence: float
    reason_codes: tuple[str, ...]
    recommended_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "is_ood": self.is_ood,
            "free_energy": round(self.free_energy, 6),
            "logsumexp": round(self.logsumexp, 6),
            "calibrated_probs": [round(p, 8) for p in self.calibrated_probs],
            "max_confidence": round(self.max_confidence, 6),
            "reason_codes": list(self.reason_codes),
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True)
class BreakerDecision:
    """Circuit breaker state transition decision with rollback trigger flag."""

    config_hash: str
    prev_state: str
    next_state: str
    should_trip: bool
    should_rollback: bool
    trigger_reasons: tuple[str, ...]
    observed_claim_rate: float
    observed_crush_rate: float
    claim_z_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "prev_state": self.prev_state,
            "next_state": self.next_state,
            "should_trip": self.should_trip,
            "should_rollback": self.should_rollback,
            "trigger_reasons": list(self.trigger_reasons),
            "observed_claim_rate": round(self.observed_claim_rate, 6),
            "observed_crush_rate": round(self.observed_crush_rate, 6),
            "claim_z_score": round(self.claim_z_score, 6),
        }
