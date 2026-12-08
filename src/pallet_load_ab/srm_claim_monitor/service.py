"""Pearson chi-square SRM detector and single-pass Welford online variance engine."""

from __future__ import annotations

import math
from typing import Any, Iterable

from pallet_load_ab.srm_claim_monitor.contracts import (
    ClaimMonitorStats,
    InvalidMonitorInputError,
    SrmTestResult,
)


def _gamma_inc_lower_series(a: float, x: float) -> float:
    """Series expansion for regularized lower incomplete gamma P(a, x)."""
    if x <= 0.0:
        return 0.0
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(300):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * 1e-14:
            break
    log_prefactor = a * math.log(x) - x - math.lgamma(a)
    return min(1.0, max(0.0, total * math.exp(log_prefactor)))


def _gamma_inc_upper_cf(a: float, x: float) -> float:
    """Modified Lentz continued fraction for regularized upper incomplete gamma Q(a, x)."""
    tiny = 1e-30
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 300):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    log_prefactor = a * math.log(x) - x - math.lgamma(a)
    return min(1.0, max(0.0, math.exp(log_prefactor) * h))


def chi2_sf(chi2_val: float, df: int) -> float:
    """Survival function P(X >= chi2_val) for chi-square distribution with df > 0."""
    if df <= 0:
        raise InvalidMonitorInputError("degrees of freedom must be positive")
    if chi2_val <= 0.0:
        return 1.0
    a = 0.5 * df
    x = 0.5 * chi2_val
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _gamma_inc_lower_series(a, x)))
    return max(0.0, min(1.0, _gamma_inc_upper_cf(a, x)))


class WelfordClaimAccumulator:
    """Single-pass Welford online mean/M2 accumulator immune to catastrophic cancellation."""

    def __init__(self, eps: float = 1e-9) -> None:
        if not math.isfinite(eps) or eps <= 0.0:
            raise InvalidMonitorInputError("eps must be finite and > 0")
        self.eps = float(eps)
        self.count: int = 0
        self.mean: float = 0.0
        self.m2: float = 0.0
        self.min_value: float = float("inf")
        self.max_value: float = float("-inf")
        self.latest_value: float = 0.0

    def update(self, value: float) -> None:
        val = float(value)
        if not math.isfinite(val):
            raise InvalidMonitorInputError(f"observation must be finite, got {value!r}")
        self.count += 1
        delta = val - self.mean
        self.mean += delta / self.count
        delta2 = val - self.mean
        self.m2 = max(0.0, self.m2 + delta * delta2)
        self.min_value = min(self.min_value, val)
        self.max_value = max(self.max_value, val)
        self.latest_value = val

    def extend(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(val)

    def merge(self, other: WelfordClaimAccumulator) -> WelfordClaimAccumulator:
        """Merge two Welford accumulators using Chan's parallel variance update."""
        merged = WelfordClaimAccumulator(eps=self.eps)
        if self.count == 0 and other.count == 0:
            return merged
        if self.count == 0:
            merged.count = other.count
            merged.mean = other.mean
            merged.m2 = other.m2
            merged.min_value = other.min_value
            merged.max_value = other.max_value
            merged.latest_value = other.latest_value
            return merged
        if other.count == 0:
            merged.count = self.count
            merged.mean = self.mean
            merged.m2 = self.m2
            merged.min_value = self.min_value
            merged.max_value = self.max_value
            merged.latest_value = self.latest_value
            return merged

        total_n = self.count + other.count
        delta = other.mean - self.mean
        merged.count = total_n
        merged.mean = self.mean + delta * (other.count / total_n)
        merged.m2 = max(
            0.0,
            self.m2 + other.m2 + (delta * delta) * (self.count * other.count / total_n),
        )
        merged.min_value = min(self.min_value, other.min_value)
        merged.max_value = max(self.max_value, other.max_value)
        merged.latest_value = other.latest_value
        return merged

    @property
    def sample_variance(self) -> float:
        if self.count < 2:
            return 0.0
        return max(0.0, self.m2 / (self.count - 1))

    @property
    def population_variance(self) -> float:
        if self.count < 1:
            return 0.0
        return max(0.0, self.m2 / self.count)

    def stable_stddev(self, ddof: int = 1) -> float:
        var = self.sample_variance if ddof == 1 else self.population_variance
        # Guard constant or zero-variance series with eps strictly inside sqrt.
        return math.sqrt(max(0.0, var) + self.eps)

    def z_score(self, value: float, ddof: int = 1) -> float:
        if self.count == 0:
            return 0.0
        val = float(value)
        if not math.isfinite(val):
            raise InvalidMonitorInputError("z_score input must be finite")
        return (val - self.mean) / self.stable_stddev(ddof=ddof)

    def snapshot(self, metric_name: str = "claim_rate") -> ClaimMonitorStats:
        if self.count == 0:
            return ClaimMonitorStats(
                metric_name=metric_name,
                count=0,
                mean=0.0,
                sample_variance=0.0,
                population_variance=0.0,
                stable_stddev=math.sqrt(self.eps),
                min_value=0.0,
                max_value=0.0,
                latest_value=0.0,
                latest_z_score=0.0,
                is_zero_variance=True,
            )
        svar = self.sample_variance
        pvar = self.population_variance
        std = self.stable_stddev(ddof=1)
        z = (self.latest_value - self.mean) / std
        return ClaimMonitorStats(
            metric_name=metric_name,
            count=self.count,
            mean=self.mean,
            sample_variance=svar,
            population_variance=pvar,
            stable_stddev=std,
            min_value=self.min_value,
            max_value=self.max_value,
            latest_value=self.latest_value,
            latest_z_score=z,
            is_zero_variance=(pvar <= 1e-18),
        )


class SrmClaimMonitorService:
    """Runs SRM chi-square diagnostics and Welford online claim-rate tracking."""

    def __init__(self, alpha: float = 0.001, variance_eps: float = 1e-9) -> None:
        if not (0.0 < alpha < 1.0):
            raise InvalidMonitorInputError("srm alpha must be in (0, 1)")
        self.alpha = float(alpha)
        self.variance_eps = float(variance_eps)

    def check_srm(
        self,
        expected_bps: dict[str, int | float],
        observed_counts: dict[str, int],
        alpha: float | None = None,
    ) -> SrmTestResult:
        """Run Pearson chi-square SRM test against expected basis-point weights."""
        if not expected_bps or len(expected_bps) < 2:
            raise InvalidMonitorInputError("SRM check requires at least 2 variants")

        eff_alpha = self.alpha if alpha is None else float(alpha)
        keys = sorted(expected_bps.keys())
        weight_sum = 0.0
        for key in keys:
            w = float(expected_bps[key])
            if w <= 0.0 or not math.isfinite(w):
                raise InvalidMonitorInputError(f"expected weight for {key} must be > 0")
            weight_sum += w

        obs_clean: dict[str, int] = {}
        total_obs = 0
        for key in keys:
            cnt = int(observed_counts.get(key, 0))
            if cnt < 0:
                raise InvalidMonitorInputError(f"observed count for {key} cannot be negative")
            obs_clean[key] = cnt
            total_obs += cnt

        if total_obs == 0:
            return SrmTestResult(
                status="NO_TRAFFIC",
                total_observed=0,
                degrees_of_freedom=len(keys) - 1,
                chi2_statistic=0.0,
                p_value=1.0,
                alpha=eff_alpha,
                is_srm=False,
                expected_counts={k: 0.0 for k in keys},
                observed_counts=obs_clean,
                deviations_pct={k: 0.0 for k in keys},
            )

        expected_counts: dict[str, float] = {}
        deviations_pct: dict[str, float] = {}
        chi2_stat = 0.0
        for key in keys:
            exp_cnt = total_obs * (float(expected_bps[key]) / weight_sum)
            expected_counts[key] = exp_cnt
            obs_cnt = obs_clean[key]
            chi2_stat += ((obs_cnt - exp_cnt) ** 2) / exp_cnt
            deviations_pct[key] = ((obs_cnt - exp_cnt) / exp_cnt) * 100.0

        df = len(keys) - 1
        p_val = chi2_sf(chi2_stat, df)
        is_srm = p_val < eff_alpha
        return SrmTestResult(
            status="SRM_IMBALANCE" if is_srm else "SRM_PASS",
            total_observed=total_obs,
            degrees_of_freedom=df,
            chi2_statistic=chi2_stat,
            p_value=p_val,
            alpha=eff_alpha,
            is_srm=is_srm,
            expected_counts=expected_counts,
            observed_counts=obs_clean,
            deviations_pct=deviations_pct,
        )

    def summarize_series(
        self,
        observations: Iterable[float],
        metric_name: str = "claim_rate",
        eps: float | None = None,
    ) -> ClaimMonitorStats:
        acc = WelfordClaimAccumulator(eps=self.variance_eps if eps is None else eps)
        acc.extend(observations)
        return acc.snapshot(metric_name=metric_name)

    def normalize_observations(
        self,
        observations: Iterable[float],
        eps: float | None = None,
    ) -> dict[str, Any]:
        """Standardize series via single-pass Welford mean and sqrt(var + eps)."""
        series = [float(v) for v in observations]
        acc = WelfordClaimAccumulator(eps=self.variance_eps if eps is None else eps)
        acc.extend(series)
        stats = acc.snapshot("claim_rate")
        if not series:
            return {"stats": stats.to_dict(), "z_scores": []}
        std = stats.stable_stddev
        z_scores = [(x - stats.mean) / std for x in series]
        return {"stats": stats.to_dict(), "z_scores": z_scores}
