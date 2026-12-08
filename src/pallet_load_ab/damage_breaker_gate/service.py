"""Stable shifted LogSumExp/Softmax, free-energy OOD gate, and breaker state machine."""

from __future__ import annotations

import math
from typing import Any, Sequence

from pallet_load_ab.damage_breaker_gate.contracts import (
    BREAKER_STATES,
    BreakerDecision,
    BreakerPolicy,
    InvalidBreakerInputError,
    OODAssessment,
)


def shifted_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute log(sum(exp(z / T))) safely via max-shift without overflow/underflow."""
    if not logits:
        raise InvalidBreakerInputError("logits must not be empty")
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise InvalidBreakerInputError("temperature must be finite and > 0")

    scaled: list[float] = []
    for idx, val in enumerate(logits):
        num = float(val)
        if not math.isfinite(num):
            raise InvalidBreakerInputError(f"logit[{idx}] must be finite")
        scaled.append(num / temperature)

    peak = max(scaled)
    exp_sum = sum(math.exp(s - peak) for s in scaled)
    return peak + math.log(exp_sum)


def calibrated_softmax(
    logits: Sequence[float],
    temperature: float = 1.0,
) -> tuple[tuple[float, ...], float, float]:
    """Return (calibrated_probs, logsumexp, free_energy) using max-shifted exp."""
    lse = shifted_logsumexp(logits, temperature=temperature)
    scaled = [float(v) / temperature for v in logits]
    peak = max(scaled)
    exps = [math.exp(s - peak) for s in scaled]
    denom = sum(exps)
    probs = tuple(e / denom for e in exps)
    free_energy = -temperature * lse
    return probs, lse, free_energy


def compute_ece(
    confidences: Sequence[float],
    correct_labels: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error across uniform probability bins."""
    if len(confidences) != len(correct_labels):
        raise InvalidBreakerInputError("confidences and labels length mismatch")
    if not confidences:
        return 0.0
    if num_bins <= 0:
        raise InvalidBreakerInputError("num_bins must be positive")

    n = len(confidences)
    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        indices = [
            i for i, c in enumerate(confidences)
            if (low <= c <= high if b == num_bins - 1 else low <= c < high)
        ]
        if not indices:
            continue
        avg_conf = sum(confidences[i] for i in indices) / len(indices)
        avg_acc = sum(float(correct_labels[i]) for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_acc - avg_conf)
    return ece


class DamageBreakerGateService:
    """Evaluates request OOD risk and drives the cargo damage circuit breaker state machine."""

    def __init__(self, policy: BreakerPolicy | None = None) -> None:
        self.policy = policy or BreakerPolicy()
        self._state: str = "CLOSED"
        self._active_config_hash: str = ""
        self._ood_cache: dict[tuple[str, str], OODAssessment] = {}
        self._invalidation_count: int = 0
        self._cache_hits: int = 0
        self._cache_misses: int = 0

    @property
    def state(self) -> str:
        return self._state

    def set_state(self, new_state: str) -> None:
        norm = new_state.strip().upper()
        if norm not in BREAKER_STATES:
            raise InvalidBreakerInputError(f"invalid breaker state: {new_state}")
        self._state = norm

    def update_policy(self, policy: BreakerPolicy, new_config_hash: str) -> None:
        self.policy = policy
        self.invalidate_cache(new_config_hash)

    def invalidate_cache(self, new_config_hash: str | None = None) -> None:
        """Invalidate OOD evaluation cache when upstream experiment config_hash changes."""
        self._ood_cache.clear()
        if new_config_hash is not None:
            self._active_config_hash = new_config_hash
        self._invalidation_count += 1

    def cache_stats(self) -> dict[str, Any]:
        return {
            "breaker_state": self._state,
            "active_config_hash": self._active_config_hash,
            "ood_cache_entries": len(self._ood_cache),
            "invalidation_count": self._invalidation_count,
            "cache_hits": self._cache_hits,
            "cache_misses": self._cache_misses,
        }

    def assess_request_ood(
        self,
        request_id: str,
        risk_logits: Sequence[float],
        payload_ratio: float,
        volume_ratio: float,
        crush_pressure_ratio: float,
        config_hash: str,
        known_vehicle: bool = True,
        temperature_override: float | None = None,
    ) -> OODAssessment:
        """Assess calibrated probabilities and reject OOD traffic via free energy & physical envelope."""
        if self._active_config_hash and self._active_config_hash != config_hash:
            self.invalidate_cache(config_hash)
        elif not self._active_config_hash:
            self._active_config_hash = config_hash

        cache_key = (config_hash, request_id)
        if temperature_override is None and cache_key in self._ood_cache:
            self._cache_hits += 1
            cached = self._ood_cache[cache_key]
            return OODAssessment(
                request_id=cached.request_id,
                config_hash=cached.config_hash,
                cache_hit=True,
                is_ood=cached.is_ood,
                free_energy=cached.free_energy,
                logsumexp=cached.logsumexp,
                calibrated_probs=cached.calibrated_probs,
                max_confidence=cached.max_confidence,
                reason_codes=cached.reason_codes,
                recommended_action=cached.recommended_action,
            )

        self._cache_misses += 1
        temp = self.policy.temperature if temperature_override is None else float(temperature_override)
        probs, lse, free_energy = calibrated_softmax(risk_logits, temperature=temp)

        reasons: list[str] = []
        if free_energy > self.policy.free_energy_threshold:
            reasons.append("FREE_ENERGY_OOD")
        if not known_vehicle:
            reasons.append("UNKNOWN_VEHICLE_SPEC")
        if payload_ratio > self.policy.max_load_ratio_envelope:
            reasons.append("PAYLOAD_ENVELOPE_EXCEEDED")
        if volume_ratio > self.policy.max_volume_ratio_envelope:
            reasons.append("VOLUME_ENVELOPE_EXCEEDED")
        max_crush_ratio = 1.0 / max(self.policy.min_crush_margin_ratio, 1e-6)
        if crush_pressure_ratio > max_crush_ratio:
            reasons.append("CRUSH_LIMIT_EXCEEDED")

        # Combined damage risk probability (classes 1..N) or spike class flags high-risk rejection.
        if len(probs) >= 4 and probs[3] > 0.50:
            reasons.append("CALIBRATED_CLAIM_RISK_HIGH")
        elif len(probs) >= 2 and (1.0 - probs[0]) > 0.65:
            reasons.append("CALIBRATED_DAMAGE_RISK_HIGH")

        is_ood = bool(reasons)
        action = "BASELINE_CONSERVATIVE" if is_ood else "ALLOW_EXPERIMENT"
        if not reasons:
            reasons.append("IN_DISTRIBUTION_OK")

        assessment = OODAssessment(
            request_id=request_id,
            config_hash=config_hash,
            cache_hit=False,
            is_ood=is_ood,
            free_energy=free_energy,
            logsumexp=lse,
            calibrated_probs=probs,
            max_confidence=max(probs),
            reason_codes=tuple(reasons),
            recommended_action=action,
        )
        if temperature_override is None:
            self._ood_cache[cache_key] = assessment
        return assessment

    def evaluate_guardrail(
        self,
        config_hash: str,
        observed_claim_rate: float,
        observed_crush_rate: float,
        claim_z_score: float = 0.0,
        is_srm: bool = False,
        apply_transition: bool = True,
    ) -> BreakerDecision:
        """Evaluate damage guardrails and transition circuit breaker state."""
        for name, val in (
            ("observed_claim_rate", observed_claim_rate),
            ("observed_crush_rate", observed_crush_rate),
            ("claim_z_score", claim_z_score),
        ):
            if not math.isfinite(val):
                raise InvalidBreakerInputError(f"{name} must be finite")
        if observed_claim_rate < 0.0 or observed_crush_rate < 0.0:
            raise InvalidBreakerInputError("claim and crush rates must be >= 0")

        prev = self._state
        reasons: list[str] = []
        severe = False
        warn = False

        if observed_claim_rate >= self.policy.claim_rate_trip:
            reasons.append("CLAIM_RATE_TRIP")
            severe = True
        elif observed_claim_rate >= self.policy.claim_rate_warn:
            reasons.append("CLAIM_RATE_WARN")
            warn = True

        if observed_crush_rate >= self.policy.crush_rate_trip:
            reasons.append("CRUSH_RATE_TRIP")
            severe = True
        elif observed_crush_rate >= self.policy.crush_rate_warn:
            reasons.append("CRUSH_RATE_WARN")
            warn = True

        if claim_z_score >= self.policy.z_score_trip:
            reasons.append("CLAIM_Z_SCORE_SPIKE")
            severe = True

        if is_srm:
            reasons.append("SRM_IMBALANCE_DETECTED")
            warn = True

        if severe:
            next_state = "OPEN"
        elif warn:
            next_state = "OPEN" if prev == "HALF_OPEN" else "HALF_OPEN"
        else:
            next_state = "HALF_OPEN" if prev == "OPEN" else "CLOSED"
            if not reasons:
                reasons.append("GUARDRAIL_HEALTHY")

        if apply_transition:
            self._state = next_state

        should_trip = next_state == "OPEN"
        return BreakerDecision(
            config_hash=config_hash,
            prev_state=prev,
            next_state=next_state,
            should_trip=should_trip,
            should_rollback=should_trip,
            trigger_reasons=tuple(reasons),
            observed_claim_rate=float(observed_claim_rate),
            observed_crush_rate=float(observed_crush_rate),
            claim_z_score=float(claim_z_score),
        )
