"""Contracts for orthogonal experiment layers, mutex domains, and BPS allocations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

TOTAL_BPS = 10000


class InvalidExperimentMatrixError(ValueError):
    """Raised when an experiment layer or variant weight definition is malformed."""


class WindowOverlapError(InvalidExperimentMatrixError):
    """Raised when two active experiments overlap in UTC half-open [start, end) windows."""

    def __init__(self, conflicts: list[dict[str, Any]]) -> None:
        self.conflicts = conflicts
        super().__init__(f"overlapping experiment windows detected: {len(conflicts)} conflict(s)")


@dataclass(frozen=True)
class VariantAllocation:
    """Allocated traffic slice in exact basis points [start_bps, end_bps)."""

    variant_id: str
    weight: float
    bps: int
    start_bps: int
    end_bps: int

    def contains(self, bucket_bps: int) -> bool:
        return self.start_bps <= bucket_bps < self.end_bps

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "weight": self.weight,
            "bps": self.bps,
            "start_bps": self.start_bps,
            "end_bps": self.end_bps,
        }


@dataclass(frozen=True)
class ExperimentDefinition:
    """Experiment rule with explicit priority rank and strict UTC half-open window."""

    exp_id: str
    layer_id: str
    mutex_domain: str | None
    priority_rank: int
    start_utc: datetime
    end_utc: datetime
    status: str
    variants: tuple[VariantAllocation, ...]

    def is_active_at(self, ts_utc: datetime) -> bool:
        return self.status == "ACTIVE" and self.start_utc <= ts_utc < self.end_utc

    def select_variant(self, bucket_bps: int) -> VariantAllocation:
        for var in self.variants:
            if var.contains(bucket_bps):
                return var
        return self.variants[-1]

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_id": self.exp_id,
            "layer_id": self.layer_id,
            "mutex_domain": self.mutex_domain,
            "priority_rank": self.priority_rank,
            "start_utc": self.start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_utc": self.end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": self.status,
            "variants": [v.to_dict() for v in self.variants],
        }


@dataclass(frozen=True)
class LayerMatrixEntry:
    """Compiled orthogonal layer containing its deterministic salt and experiments."""

    layer_id: str
    layer_salt: str
    mutex_domain: str | None
    experiments: tuple[ExperimentDefinition, ...]


@dataclass(frozen=True)
class ArbitrationConflict:
    """Audit record produced when multiple rules match the same domain or layer."""

    scope_type: str
    scope_key: str
    winner_exp_id: str
    suppressed_exp_ids: tuple[str, ...]
    winner_priority: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_type": self.scope_type,
            "scope_key": self.scope_key,
            "winner_exp_id": self.winner_exp_id,
            "suppressed_exp_ids": list(self.suppressed_exp_ids),
            "winner_priority": self.winner_priority,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ArbitrationOutcome:
    """Final per-layer and mutex-resolved assignment for a single request."""

    config_hash: str
    cache_hit: bool
    selected_by_layer: dict[str, dict[str, Any]]
    conflicts: tuple[ArbitrationConflict, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "selected_by_layer": self.selected_by_layer,
            "conflicts": [c.to_dict() for c in self.conflicts],
        }
