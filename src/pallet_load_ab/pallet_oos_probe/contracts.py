"""Contracts for offline A/B routing consistency, OOD rejection, and bucket safety probes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BatchConsistencyProbeResult:
    """Result of single vs mixed-length/padded batch invariance verification."""

    checked_requests: int
    padding_isolated: int
    mismatches: int
    batch_invariance_ok: bool
    orthogonal_pair_checks: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_requests": self.checked_requests,
            "padding_isolated": self.padding_isolated,
            "mismatches": self.mismatches,
            "batch_invariance_ok": self.batch_invariance_ok,
            "orthogonal_pair_checks": self.orthogonal_pair_checks,
        }


@dataclass(frozen=True)
class OODProbeResult:
    """Offline accuracy audit for OOD sample rejection vs in-distribution pass-through."""

    total_cases: int
    expected_ood_count: int
    detected_ood_count: int
    true_positives: int
    false_positives: int
    false_negatives: int
    ood_recall: float
    case_details: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_cases": self.total_cases,
            "expected_ood_count": self.expected_ood_count,
            "detected_ood_count": self.detected_ood_count,
            "true_positives": self.true_positives,
            "false_positives": self.false_positives,
            "false_negatives": self.false_negatives,
            "ood_recall": round(self.ood_recall, 6),
            "case_details": self.case_details,
        }


@dataclass(frozen=True)
class BucketGuardrailProbeResult:
    """Audit verifying empty buckets and zero-claim buckets evaluate without ZeroDivisionError."""

    empty_bucket_safe: bool
    zero_claim_safe: bool
    empty_bucket_statuses: dict[str, str]
    zero_claim_statuses: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "empty_bucket_safe": self.empty_bucket_safe,
            "zero_claim_safe": self.zero_claim_safe,
            "empty_bucket_statuses": self.empty_bucket_statuses,
            "zero_claim_statuses": self.zero_claim_statuses,
        }


@dataclass(frozen=True)
class OfflineProbeReport:
    """Combined offline probe report across batch invariance, OOD rejection, and bucket safety."""

    config_hash: str
    batch_consistency: BatchConsistencyProbeResult
    ood_probe: OODProbeResult
    bucket_guardrail: BucketGuardrailProbeResult
    all_passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "all_passed": self.all_passed,
            "batch_consistency": self.batch_consistency.to_dict(),
            "ood_probe": self.ood_probe.to_dict(),
            "bucket_guardrail": self.bucket_guardrail.to_dict(),
        }
