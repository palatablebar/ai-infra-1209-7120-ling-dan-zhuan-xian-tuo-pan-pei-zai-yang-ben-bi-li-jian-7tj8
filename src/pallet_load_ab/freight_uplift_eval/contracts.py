"""Contracts for load-factor uplift evaluation and empty/zero-claim bucket states."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

EMPTY_BUCKET = "EMPTY_BUCKET"
ZERO_CLAIM_BUCKET = "ZERO_CLAIM_BUCKET"
ACTIVE_BUCKET = "ACTIVE_BUCKET"


class InvalidUpliftInputError(ValueError):
    """Raised when telemetry series contain invalid lengths or non-finite values."""


@dataclass(frozen=True)
class BucketTelemetry:
    """Observed load factor and claim rate samples for one experiment bucket."""

    bucket_id: str
    load_factors: tuple[float, ...]
    claim_rates: tuple[float, ...]

    @classmethod
    def from_dict(cls, bucket_id: str, raw: dict[str, Any]) -> BucketTelemetry:
        loads = tuple(float(v) for v in (raw.get("load_factors") or []))
        claims = tuple(float(v) for v in (raw.get("claim_rates") or []))
        return cls(bucket_id=str(raw.get("bucket_id") or bucket_id), load_factors=loads, claim_rates=claims)


@dataclass(frozen=True)
class BucketSummary:
    """Statistical summary for one bucket with explicit empty/zero-claim state."""

    bucket_id: str
    bucket_state: str
    sample_count: int
    mean_load_factor: float | None
    load_stddev: float | None
    load_ci_95: tuple[float, float] | None
    mean_claim_rate: float | None
    claim_stddev: float | None
    claim_ci_95: tuple[float, float] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket_id": self.bucket_id,
            "bucket_state": self.bucket_state,
            "sample_count": self.sample_count,
            "mean_load_factor": None if self.mean_load_factor is None else round(self.mean_load_factor, 6),
            "load_stddev": None if self.load_stddev is None else round(self.load_stddev, 6),
            "load_ci_95": (
                None if self.load_ci_95 is None
                else [round(self.load_ci_95[0], 6), round(self.load_ci_95[1], 6)]
            ),
            "mean_claim_rate": None if self.mean_claim_rate is None else round(self.mean_claim_rate, 6),
            "claim_stddev": None if self.claim_stddev is None else round(self.claim_stddev, 6),
            "claim_ci_95": (
                None if self.claim_ci_95 is None
                else [round(self.claim_ci_95[0], 6), round(self.claim_ci_95[1], 6)]
            ),
        }


@dataclass(frozen=True)
class UpliftComparison:
    """Pairwise comparison between a treatment bucket and control bucket."""

    control_bucket_id: str
    treatment_bucket_id: str
    status: str
    decision: str
    absolute_load_uplift: float | None
    relative_load_uplift_pct: float | None
    load_uplift_ci_95: tuple[float, float] | None
    absolute_claim_delta: float | None
    relative_claim_delta_pct: float | None
    claim_delta_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_bucket_id": self.control_bucket_id,
            "treatment_bucket_id": self.treatment_bucket_id,
            "status": self.status,
            "decision": self.decision,
            "absolute_load_uplift": (
                None if self.absolute_load_uplift is None else round(self.absolute_load_uplift, 6)
            ),
            "relative_load_uplift_pct": (
                None if self.relative_load_uplift_pct is None else round(self.relative_load_uplift_pct, 4)
            ),
            "load_uplift_ci_95": (
                None if self.load_uplift_ci_95 is None
                else [round(self.load_uplift_ci_95[0], 6), round(self.load_uplift_ci_95[1], 6)]
            ),
            "absolute_claim_delta": (
                None if self.absolute_claim_delta is None else round(self.absolute_claim_delta, 6)
            ),
            "relative_claim_delta_pct": (
                None if self.relative_claim_delta_pct is None else round(self.relative_claim_delta_pct, 4)
            ),
            "claim_delta_status": self.claim_delta_status,
        }


@dataclass(frozen=True)
class UpliftEvalReport:
    """Full uplift evaluation report across all buckets."""

    control_bucket_id: str
    summaries: dict[str, BucketSummary]
    comparisons: dict[str, UpliftComparison]
    empty_bucket_count: int
    zero_claim_bucket_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_bucket_id": self.control_bucket_id,
            "empty_bucket_count": self.empty_bucket_count,
            "zero_claim_bucket_count": self.zero_claim_bucket_count,
            "summaries": {k: v.to_dict() for k, v in self.summaries.items()},
            "comparisons": {k: v.to_dict() for k, v in self.comparisons.items()},
        }
