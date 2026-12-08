"""Contracts for SHA-256 hash-chained A/B assignment and breaker audit ledger."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

GENESIS_HASH = "0" * 64


@dataclass(frozen=True)
class LedgerEntry:
    """Single immutable SHA-256 hash-chained audit record."""

    seq_id: int
    event_type: str
    config_hash: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_id": self.seq_id,
            "event_type": self.event_type,
            "config_hash": self.config_hash,
            "payload": self.payload,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class ChainVerificationResult:
    """Result of cryptographic verification across the full ledger hash chain."""

    valid: bool
    checked_entries: int
    broken_at_seq: int | None
    head_hash: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "checked_entries": self.checked_entries,
            "broken_at_seq": self.broken_at_seq,
            "head_hash": self.head_hash,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LedgerSummary:
    """Cached summary view bound to the active experiment config_hash."""

    config_hash: str
    cache_hit: bool
    total_entries: int
    counts_by_type: dict[str, int]
    head_hash: str
    chain_valid: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "total_entries": self.total_entries,
            "counts_by_type": dict(self.counts_by_type),
            "head_hash": self.head_hash,
            "chain_valid": self.chain_valid,
        }
