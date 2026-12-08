"""Unit tests for freight_uplift_eval and empty/zero-claim bucket guardrails."""

from __future__ import annotations

import unittest

from pallet_load_ab.freight_uplift_eval import (
    ACTIVE_BUCKET,
    BucketTelemetry,
    EMPTY_BUCKET,
    FreightUpliftEvalService,
    InvalidUpliftInputError,
    ZERO_CLAIM_BUCKET,
)


class TestFreightUpliftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = FreightUpliftEvalService(claim_regress_limit=0.005)

    def test_empty_bucket_explicit_state_and_no_zero_division(self) -> None:
        report = self.evaluator.evaluate_buckets(
            {
                "control": {"load_factors": [0.76, 0.78, 0.80], "claim_rates": [0.012, 0.013, 0.011]},
                "empty_treat": {"load_factors": [], "claim_rates": []},
            }
        )
        self.assertEqual(report.empty_bucket_count, 1)
        summary = report.summaries["empty_treat"]
        self.assertEqual(summary.bucket_state, EMPTY_BUCKET)
        self.assertIsNone(summary.mean_load_factor)
        self.assertIsNone(summary.mean_claim_rate)

        comp = report.comparisons["empty_treat"]
        self.assertEqual(comp.status, "INSUFFICIENT_EMPTY_BUCKET")
        self.assertEqual(comp.decision, "HOLD_EMPTY_SAMPLE")
        self.assertIsNone(comp.absolute_load_uplift)

    def test_zero_claim_bucket_distinguished_from_empty_bucket(self) -> None:
        report = self.evaluator.evaluate_buckets(
            {
                "control": {"load_factors": [0.76, 0.78, 0.77], "claim_rates": [0.012, 0.013, 0.011]},
                "zero_claim": {"load_factors": [0.83, 0.85, 0.84], "claim_rates": [0.0, 0.0, 0.0]},
            }
        )
        self.assertEqual(report.zero_claim_bucket_count, 1)
        self.assertEqual(report.empty_bucket_count, 0)
        z_sum = report.summaries["zero_claim"]
        self.assertEqual(z_sum.bucket_state, ZERO_CLAIM_BUCKET)
        self.assertEqual(z_sum.mean_claim_rate, 0.0)
        self.assertEqual(z_sum.claim_ci_95, (0.0, 0.0))

        comp = report.comparisons["zero_claim"]
        self.assertEqual(comp.claim_delta_status, "TREATMENT_ZERO_CLAIM")
        self.assertEqual(comp.decision, "SHIP_CANDIDATE")

    def test_zero_control_claim_baseline_handled_without_zero_division(self) -> None:
        ctrl = BucketTelemetry("ctrl", (0.75, 0.76, 0.77), (0.0, 0.0, 0.0))
        treat = BucketTelemetry("treat", (0.82, 0.84, 0.83), (0.001, 0.001, 0.001))
        comp = self.evaluator.compare_buckets(ctrl, treat)
        self.assertEqual(comp.claim_delta_status, "ZERO_CONTROL_CLAIM_BASELINE")
        self.assertIsNone(comp.relative_claim_delta_pct)
        self.assertAlmostEqual(comp.absolute_claim_delta or 0.0, 0.001, places=6)

    def test_positive_load_uplift_and_confidence_interval(self) -> None:
        report = self.evaluator.evaluate_buckets(
            {
                "control": {"load_factors": [0.75, 0.76, 0.77, 0.76], "claim_rates": [0.012, 0.013, 0.011, 0.012]},
                "treat": {"load_factors": [0.86, 0.87, 0.88, 0.87], "claim_rates": [0.010, 0.011, 0.009, 0.010]},
            }
        )
        self.assertEqual(report.summaries["treat"].bucket_state, ACTIVE_BUCKET)
        comp = report.comparisons["treat"]
        self.assertAlmostEqual(comp.absolute_load_uplift or 0.0, 0.11, places=6)
        self.assertIsNotNone(comp.load_uplift_ci_95)
        assert comp.load_uplift_ci_95 is not None
        self.assertGreater(comp.load_uplift_ci_95[0], 0.0)
        self.assertEqual(comp.decision, "SHIP_CANDIDATE")

    def test_guardrail_regress_triggers_decision_override(self) -> None:
        ctrl = BucketTelemetry("ctrl", (0.75, 0.76, 0.77), (0.010, 0.010, 0.010))
        treat = BucketTelemetry("treat", (0.88, 0.89, 0.90), (0.025, 0.026, 0.024))
        comp = self.evaluator.compare_buckets(ctrl, treat)
        self.assertEqual(comp.decision, "GUARDRAIL_REGRESS")

    def test_mismatched_series_lengths_raise_error(self) -> None:
        bad = BucketTelemetry("bad", (0.8, 0.9), (0.01,))
        with self.assertRaises(InvalidUpliftInputError):
            self.evaluator.summarize_bucket(bad)

    def test_single_sample_bucket_produces_finite_zero_width_ci(self) -> None:
        single = BucketTelemetry("solo", (0.81,), (0.01,))
        summary = self.evaluator.summarize_bucket(single)
        self.assertEqual(summary.sample_count, 1)
        self.assertEqual(summary.load_ci_95, (0.81, 0.81))


if __name__ == "__main__":
    unittest.main()
