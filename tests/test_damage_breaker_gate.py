"""Unit tests for damage_breaker_gate shifted LogSumExp, OOD rejection, and breaker FSM."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal, getcontext

from pallet_load_ab.damage_breaker_gate import (
    BreakerPolicy,
    DamageBreakerGateService,
    InvalidBreakerInputError,
    calibrated_softmax,
    compute_ece,
    shifted_logsumexp,
)


class TestDamageBreakerGate(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = BreakerPolicy(
            temperature=1.35,
            free_energy_threshold=-2.4,
            claim_rate_warn=0.018,
            claim_rate_trip=0.028,
            crush_rate_warn=0.022,
            crush_rate_trip=0.035,
            z_score_trip=3.0,
        )
        self.gate = DamageBreakerGateService(policy=self.policy)

    def test_extreme_500_logits_softmax_matches_high_precision_decimal(self) -> None:
        logits = [-500.0, 480.0, 500.0, 495.0]
        temp = 1.35
        probs, lse, energy = calibrated_softmax(logits, temperature=temp)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=12)
        self.assertTrue(math.isfinite(lse) and math.isfinite(energy))

        # Verify against 70-digit Decimal reference after shifting by exact max.
        getcontext().prec = 70
        t_dec = Decimal(str(temp))
        scaled = [Decimal(str(x)) / t_dec for x in logits]
        peak = max(scaled)
        exps = [(s - peak).exp() for s in scaled]
        denom = sum(exps)
        ref_probs = [float(e / denom) for e in exps]
        ref_lse = float(peak + denom.ln())
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-6)
        self.assertLess(abs(lse - ref_lse), 1e-6)

    def test_negative_extreme_logits_do_not_underflow_to_zero_division(self) -> None:
        logits = [-500.0, -502.0, -505.0, -510.0]
        probs, lse, _ = calibrated_softmax(logits, temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=12)
        self.assertAlmostEqual(lse, shifted_logsumexp(logits, 1.0), places=12)

    def test_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        logits_batch = [
            [4.5, 0.5],
            [4.2, 0.6],
            [4.0, 0.8],
            [3.8, 0.9],
        ]
        labels = [1, 0, 1, 1]  # 75% accuracy while raw softmax confidence is ~0.97
        raw_confs = [max(calibrated_softmax(l, temperature=1.0)[0]) for l in logits_batch]
        cal_confs = [max(calibrated_softmax(l, temperature=3.5)[0]) for l in logits_batch]
        self.assertLess(compute_ece(cal_confs, labels), compute_ece(raw_confs, labels))

    def test_free_energy_and_physical_envelope_trigger_ood_rejection(self) -> None:
        # Uniform flat logits -> high Helmholtz free energy (> -2.4 threshold)
        ood_energy = self.gate.assess_request_ood(
            request_id="OOD-ENERGY",
            risk_logits=[0.1, 0.1, 0.1, 0.1],
            payload_ratio=0.4,
            volume_ratio=0.4,
            crush_pressure_ratio=0.4,
            config_hash="cfg-1",
        )
        self.assertTrue(ood_energy.is_ood)
        self.assertIn("FREE_ENERGY_OOD", ood_energy.reason_codes)
        self.assertEqual(ood_energy.recommended_action, "BASELINE_CONSERVATIVE")

        # Overweight + unknown vehicle
        ood_phys = self.gate.assess_request_ood(
            request_id="OOD-PHYS",
            risk_logits=[4.0, -0.5, -1.0, -2.0],
            payload_ratio=1.6,
            volume_ratio=1.3,
            crush_pressure_ratio=1.8,
            config_hash="cfg-1",
            known_vehicle=False,
        )
        self.assertTrue(ood_phys.is_ood)
        self.assertIn("PAYLOAD_ENVELOPE_EXCEEDED", ood_phys.reason_codes)
        self.assertIn("UNKNOWN_VEHICLE_SPEC", ood_phys.reason_codes)

    def test_in_distribution_request_allowed_and_cached_by_config_hash(self) -> None:
        first = self.gate.assess_request_ood(
            request_id="REQ-OK-1",
            risk_logits=[4.2, 0.2, -0.8, -1.5],
            payload_ratio=0.5,
            volume_ratio=0.5,
            crush_pressure_ratio=0.4,
            config_hash="cfg-1",
        )
        second = self.gate.assess_request_ood(
            request_id="REQ-OK-1",
            risk_logits=[4.2, 0.2, -0.8, -1.5],
            payload_ratio=0.5,
            volume_ratio=0.5,
            crush_pressure_ratio=0.4,
            config_hash="cfg-1",
        )
        self.assertFalse(first.is_ood)
        self.assertEqual(first.recommended_action, "ALLOW_EXPERIMENT")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        self.gate.invalidate_cache("cfg-2")
        third = self.gate.assess_request_ood(
            request_id="REQ-OK-1",
            risk_logits=[4.2, 0.2, -0.8, -1.5],
            payload_ratio=0.5,
            volume_ratio=0.5,
            crush_pressure_ratio=0.4,
            config_hash="cfg-2",
        )
        self.assertFalse(third.cache_hit)

    def test_breaker_fsm_closed_half_open_open_transitions(self) -> None:
        self.assertEqual(self.gate.state, "CLOSED")
        d1 = self.gate.evaluate_guardrail("cfg-1", observed_claim_rate=0.020, observed_crush_rate=0.012)
        self.assertEqual(d1.next_state, "HALF_OPEN")
        self.assertFalse(d1.should_trip)

        d2 = self.gate.evaluate_guardrail("cfg-1", observed_claim_rate=0.032, observed_crush_rate=0.015)
        self.assertEqual(d2.next_state, "OPEN")
        self.assertTrue(d2.should_trip)
        self.assertTrue(d2.should_rollback)

    def test_invalid_temperature_or_negative_rate_rejected(self) -> None:
        with self.assertRaises(InvalidBreakerInputError):
            shifted_logsumexp([1.0, 2.0], temperature=0.0)
        with self.assertRaises(InvalidBreakerInputError):
            self.gate.evaluate_guardrail("cfg-1", observed_claim_rate=-0.01, observed_crush_rate=0.0)


if __name__ == "__main__":
    unittest.main()
