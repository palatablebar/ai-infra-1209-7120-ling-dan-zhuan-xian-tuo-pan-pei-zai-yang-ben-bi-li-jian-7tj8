"""Load factor uplift and confidence interval evaluator with empty/zero-claim safety."""

from __future__ import annotations

import math
from typing import Any, Sequence

from pallet_load_ab.freight_uplift_eval.contracts import (
    ACTIVE_BUCKET,
    BucketSummary,
    BucketTelemetry,
    EMPTY_BUCKET,
    InvalidUpliftInputError,
    UpliftComparison,
    UpliftEvalReport,
    ZERO_CLAIM_BUCKET,
)

Z_95 = 1.959963984540054


def _welford_mean_var(values: Sequence[float]) -> tuple[float, float]:
    """Single-pass Welford mean and unbiased sample variance."""
    n = 0
    mean = 0.0
    m2 = 0.0
    for raw in values:
        x = float(raw)
        if not math.isfinite(x):
            raise InvalidUpliftInputError(f"non-finite sample value: {raw!r}")
        n += 1
        delta = x - mean
        mean += delta / n
        m2 = max(0.0, m2 + delta * (x - mean))
    if n < 2:
        return mean, 0.0
    return mean, max(0.0, m2 / (n - 1))


class FreightUpliftEvalService:
    """Computes LTL load-factor uplift, 95% confidence intervals, and claim rate deltas."""

    def __init__(self, claim_regress_limit: float = 0.005, variance_eps: float = 1e-12) -> None:
        self.claim_regress_limit = float(claim_regress_limit)
        self.variance_eps = float(variance_eps)

    def summarize_bucket(self, telemetry: BucketTelemetry) -> BucketSummary:
        """Summarize one bucket while explicitly distinguishing EMPTY vs ZERO_CLAIM vs ACTIVE."""
        if len(telemetry.load_factors) != len(telemetry.claim_rates):
            raise InvalidUpliftInputError(
                f"bucket {telemetry.bucket_id}: load_factors and claim_rates length mismatch"
            )
        n = len(telemetry.load_factors)
        if n == 0:
            return BucketSummary(
                bucket_id=telemetry.bucket_id,
                bucket_state=EMPTY_BUCKET,
                sample_count=0,
                mean_load_factor=None,
                load_stddev=None,
                load_ci_95=None,
                mean_claim_rate=None,
                claim_stddev=None,
                claim_ci_95=None,
            )

        for val in telemetry.load_factors:
            if not math.isfinite(val) or val < 0.0:
                raise InvalidUpliftInputError(f"invalid load_factor in {telemetry.bucket_id}: {val}")
        for val in telemetry.claim_rates:
            if not math.isfinite(val) or val < 0.0:
                raise InvalidUpliftInputError(f"invalid claim_rate in {telemetry.bucket_id}: {val}")

        mean_load, var_load = _welford_mean_var(telemetry.load_factors)
        std_load = math.sqrt(var_load + self.variance_eps)
        se_load = math.sqrt(var_load / n) if n > 0 else 0.0
        load_ci = (mean_load - Z_95 * se_load, mean_load + Z_95 * se_load)

        mean_claim, var_claim = _welford_mean_var(telemetry.claim_rates)
        is_zero_claim = all(c == 0.0 for c in telemetry.claim_rates)
        if is_zero_claim:
            return BucketSummary(
                bucket_id=telemetry.bucket_id,
                bucket_state=ZERO_CLAIM_BUCKET,
                sample_count=n,
                mean_load_factor=mean_load,
                load_stddev=std_load,
                load_ci_95=load_ci,
                mean_claim_rate=0.0,
                claim_stddev=0.0,
                claim_ci_95=(0.0, 0.0),
            )

        std_claim = math.sqrt(var_claim + self.variance_eps)
        se_claim = math.sqrt(var_claim / n)
        claim_ci = (max(0.0, mean_claim - Z_95 * se_claim), mean_claim + Z_95 * se_claim)
        return BucketSummary(
            bucket_id=telemetry.bucket_id,
            bucket_state=ACTIVE_BUCKET,
            sample_count=n,
            mean_load_factor=mean_load,
            load_stddev=std_load,
            load_ci_95=load_ci,
            mean_claim_rate=mean_claim,
            claim_stddev=std_claim,
            claim_ci_95=claim_ci,
        )

    def compare_buckets(
        self,
        control: BucketTelemetry,
        treatment: BucketTelemetry,
    ) -> UpliftComparison:
        """Compare treatment against control with zero-division protection on empty/zero buckets."""
        c_sum = self.summarize_bucket(control)
        t_sum = self.summarize_bucket(treatment)

        if c_sum.bucket_state == EMPTY_BUCKET or t_sum.bucket_state == EMPTY_BUCKET:
            return UpliftComparison(
                control_bucket_id=control.bucket_id,
                treatment_bucket_id=treatment.bucket_id,
                status="INSUFFICIENT_EMPTY_BUCKET",
                decision="HOLD_EMPTY_SAMPLE",
                absolute_load_uplift=None,
                relative_load_uplift_pct=None,
                load_uplift_ci_95=None,
                absolute_claim_delta=None,
                relative_claim_delta_pct=None,
                claim_delta_status="EMPTY_BUCKET_SKIPPED",
            )

        assert c_sum.mean_load_factor is not None and t_sum.mean_load_factor is not None
        assert c_sum.mean_claim_rate is not None and t_sum.mean_claim_rate is not None

        _, c_var_load = _welford_mean_var(control.load_factors)
        _, t_var_load = _welford_mean_var(treatment.load_factors)
        se_diff = math.sqrt(
            (c_var_load / c_sum.sample_count) + (t_var_load / t_sum.sample_count)
        )
        abs_uplift = t_sum.mean_load_factor - c_sum.mean_load_factor
        uplift_ci = (abs_uplift - Z_95 * se_diff, abs_uplift + Z_95 * se_diff)

        if c_sum.mean_load_factor > 0.0:
            rel_uplift_pct: float | None = (abs_uplift / c_sum.mean_load_factor) * 100.0
        else:
            rel_uplift_pct = None

        abs_claim_delta = t_sum.mean_claim_rate - c_sum.mean_claim_rate
        if t_sum.bucket_state == ZERO_CLAIM_BUCKET and c_sum.bucket_state == ZERO_CLAIM_BUCKET:
            rel_claim_pct: float | None = 0.0
            claim_status = "BOTH_ZERO_CLAIM"
        elif c_sum.mean_claim_rate == 0.0:
            rel_claim_pct = None
            claim_status = "ZERO_CONTROL_CLAIM_BASELINE"
        else:
            rel_claim_pct = (abs_claim_delta / c_sum.mean_claim_rate) * 100.0
            claim_status = (
                "TREATMENT_ZERO_CLAIM" if t_sum.bucket_state == ZERO_CLAIM_BUCKET else "COMPUTED"
            )

        if abs_claim_delta > self.claim_regress_limit:
            decision = "GUARDRAIL_REGRESS"
        elif uplift_ci[0] > 0.0:
            decision = "SHIP_CANDIDATE"
        else:
            decision = "NEUTRAL"

        return UpliftComparison(
            control_bucket_id=control.bucket_id,
            treatment_bucket_id=treatment.bucket_id,
            status="EVALUATED_ZERO_CLAIM_SAFE" if (
                t_sum.bucket_state == ZERO_CLAIM_BUCKET or c_sum.bucket_state == ZERO_CLAIM_BUCKET
            ) else "EVALUATED",
            decision=decision,
            absolute_load_uplift=abs_uplift,
            relative_load_uplift_pct=rel_uplift_pct,
            load_uplift_ci_95=uplift_ci,
            absolute_claim_delta=abs_claim_delta,
            relative_claim_delta_pct=rel_claim_pct,
            claim_delta_status=claim_status,
        )

    def evaluate_buckets(
        self,
        raw_buckets: dict[str, dict[str, Any]],
        control_key: str = "control",
    ) -> UpliftEvalReport:
        """Evaluate all named buckets against the control bucket."""
        if not raw_buckets:
            raise InvalidUpliftInputError("at least one bucket is required")

        telemetries: dict[str, BucketTelemetry] = {
            name: BucketTelemetry.from_dict(name, data)
            for name, data in raw_buckets.items()
        }
        summaries: dict[str, BucketSummary] = {
            name: self.summarize_bucket(tel)
            for name, tel in telemetries.items()
        }

        ctrl_name = control_key if control_key in telemetries else next(iter(telemetries))
        ctrl_tel = telemetries[ctrl_name]
        comparisons: dict[str, UpliftComparison] = {}
        for name, tel in telemetries.items():
            if name == ctrl_name:
                continue
            comparisons[name] = self.compare_buckets(ctrl_tel, tel)

        empty_cnt = sum(1 for s in summaries.values() if s.bucket_state == EMPTY_BUCKET)
        zero_cnt = sum(1 for s in summaries.values() if s.bucket_state == ZERO_CLAIM_BUCKET)
        return UpliftEvalReport(
            control_bucket_id=ctrl_tel.bucket_id,
            summaries=summaries,
            comparisons=comparisons,
            empty_bucket_count=empty_cnt,
            zero_claim_bucket_count=zero_cnt,
        )
