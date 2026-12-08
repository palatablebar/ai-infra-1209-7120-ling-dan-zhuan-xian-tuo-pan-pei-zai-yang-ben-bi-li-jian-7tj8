"""Contracts for versioned experiment config snapshots and downstream invalidations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class InvalidRegistryPayloadError(ValueError):
    """Raised when experiment publish or rollback payload is invalid."""


@dataclass(frozen=True)
class ConfigChangeReceipt:
    """Receipt returned on publish, breaker trip, or rollback with invalidation targets."""

    action: str
    version: int
    previous_version: int
    source_version: int | None
    config_hash: str
    status: str
    reason: str
    invalidated_modules: tuple[str, ...]
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "version": self.version,
            "previous_version": self.previous_version,
            "source_version": self.source_version,
            "config_hash": self.config_hash,
            "status": self.status,
            "reason": self.reason,
            "invalidated_modules": list(self.invalidated_modules),
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class ExperimentStateSnapshot:
    """Current active experiment registry state and downstream cache bindings."""

    version: int
    config_hash: str
    status: str
    reason: str
    source_version: int | None
    created_at_utc: str
    layers: list[dict[str, Any]]
    guardrail_policy: dict[str, Any]
    cache_bindings: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "config_hash": self.config_hash,
            "status": self.status,
            "reason": self.reason,
            "source_version": self.source_version,
            "created_at_utc": self.created_at_utc,
            "layers": self.layers,
            "guardrail_policy": self.guardrail_policy,
            "cache_bindings": self.cache_bindings,
        }
