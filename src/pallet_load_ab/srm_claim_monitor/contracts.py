"""Data contracts for SRM chi-square checks and Welford online claim statistics."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class InvalidMonitorInputError(ValueError):
    """Raised when SRM counts or claim-rate observations are invalid."""


@dataclass(frozen=True)
class SrmTestResult:
    """Result of Pearson chi-square Sample Ratio Mismatch verification."""

    status: str
    total_observed: int
    degrees_of_freedom: int
    chi2_statistic: float
    p_value: float
    alpha: float
    is_srm: bool
    expected_counts: dict[str, float]
    observed_counts: dict[str, int]
    deviations_pct: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "total_observed": self.total_observed,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi2_statistic": round(self.chi2_statistic, 6),
            "p_value": round(self.p_value, 10),
            "alpha": self.alpha,
            "is_srm": self.is_srm,
            "expected_counts": {k: round(v, 4) for k, v in self.expected_counts.items()},
            "observed_counts": dict(self.observed_counts),
            "deviations_pct": {k: round(v, 4) for k, v in self.deviations_pct.items()},
        }


@dataclass(frozen=True)
class ClaimMonitorStats:
    """Numerically stable Welford summary for cargo damage and claim rates."""

    metric_name: str
    count: int
    mean: float
    sample_variance: float
    population_variance: float
    stable_stddev: float
    min_value: float
    max_value: float
    latest_value: float
    latest_z_score: float
    is_zero_variance: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "count": self.count,
            "mean": round(self.mean, 8),
            "sample_variance": round(self.sample_variance, 10),
            "population_variance": round(self.population_variance, 10),
            "stable_stddev": round(self.stable_stddev, 8),
            "min_value": round(self.min_value, 8),
            "max_value": round(self.max_value, 8),
            "latest_value": round(self.latest_value, 8),
            "latest_z_score": round(self.latest_z_score, 6),
            "is_zero_variance": self.is_zero_variance,
        }
