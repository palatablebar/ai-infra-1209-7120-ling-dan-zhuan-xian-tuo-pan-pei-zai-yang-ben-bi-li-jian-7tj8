"""Hash-chained audit ledger with config_hash-bound cache and fsync+os.replace export."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pallet_load_ab.ltl_ab_ledger.contracts import (
    ChainVerificationResult,
    GENESIS_HASH,
    LedgerEntry,
    LedgerSummary,
)
from pallet_load_ab.pallet_wal_db import PalletWalDB


def compute_entry_hash(
    prev_hash: str,
    event_type: str,
    config_hash: str,
    created_at_utc: str,
    payload: dict[str, Any],
) -> str:
    """Compute canonical SHA-256 digest linking previous record and payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    material = f"{prev_hash}|{event_type}|{config_hash}|{created_at_utc}|{canonical}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class LtlAbLedgerService:
    """Maintains SHA-256 chained audit entries, config_hash-bound summary cache, and atomic export."""

    def __init__(self, db: PalletWalDB | None = None) -> None:
        self._db = db
        self._memory_entries: list[LedgerEntry] = []
        self._active_config_hash: str = ""
        self._summary_cache: dict[str, LedgerSummary] = {}
        self._invalidation_count: int = 0
        self._cache_hits: int = 0
        self._cache_misses: int = 0

    def invalidate_cache(self, new_config_hash: str | None = None) -> None:
        """Invalidate ledger summary cache upon upstream experiment config changes."""
        self._summary_cache.clear()
        if new_config_hash is not None:
            self._active_config_hash = new_config_hash
        self._invalidation_count += 1

    def cache_stats(self) -> dict[str, Any]:
        return {
            "active_config_hash": self._active_config_hash,
            "summary_cache_entries": len(self._summary_cache),
            "invalidation_count": self._invalidation_count,
            "cache_hits": self._cache_hits,
            "cache_misses": self._cache_misses,
        }

    def list_entries(self, limit: int | None = None) -> list[LedgerEntry]:
        if self._db is not None:
            rows = self._db.fetch_ledger_entries(limit=limit)
            return [
                LedgerEntry(
                    seq_id=r["seq_id"],
                    event_type=r["event_type"],
                    config_hash=r["config_hash"],
                    payload=r["payload"],
                    prev_hash=r["prev_hash"],
                    entry_hash=r["entry_hash"],
                    created_at_utc=r["created_at_utc"],
                )
                for r in rows
            ]
        items = list(self._memory_entries)
        return items[:limit] if (limit is not None and limit > 0) else items

    def append_event(
        self,
        event_type: str,
        config_hash: str,
        payload: dict[str, Any],
        created_at_utc: str | None = None,
    ) -> LedgerEntry:
        """Append a new hash-chained audit record and refresh cached summary binding."""
        if self._active_config_hash and self._active_config_hash != config_hash:
            self.invalidate_cache(config_hash)
        elif not self._active_config_hash:
            self._active_config_hash = config_hash

        ts = created_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = self.list_entries()
        prev_hash = existing[-1].entry_hash if existing else GENESIS_HASH
        entry_hash = compute_entry_hash(prev_hash, event_type, config_hash, ts, payload)

        if self._db is not None:
            saved = self._db.append_ledger_entry(
                event_type=event_type,
                config_hash=config_hash,
                payload=payload,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                created_at_utc=ts,
            )
            entry = LedgerEntry(**saved)
        else:
            seq_id = len(self._memory_entries) + 1
            entry = LedgerEntry(
                seq_id=seq_id,
                event_type=event_type,
                config_hash=config_hash,
                payload=dict(payload),
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                created_at_utc=ts,
            )
            self._memory_entries.append(entry)

        # Invalidate cached view for this config_hash because total_entries changed.
        self._summary_cache.pop(config_hash, None)
        return entry

    def verify_chain(self, entries: list[LedgerEntry] | None = None) -> ChainVerificationResult:
        """Verify prev_hash linkage and recompute SHA-256 digests across all entries."""
        chain = self.list_entries() if entries is None else entries
        if not chain:
            return ChainVerificationResult(
                valid=True,
                checked_entries=0,
                broken_at_seq=None,
                head_hash=GENESIS_HASH,
                reason="EMPTY_CHAIN",
            )

        expected_prev = GENESIS_HASH
        for idx, entry in enumerate(chain):
            if entry.prev_hash != expected_prev:
                return ChainVerificationResult(
                    valid=False,
                    checked_entries=idx + 1,
                    broken_at_seq=entry.seq_id,
                    head_hash=chain[-1].entry_hash,
                    reason=f"PREV_HASH_MISMATCH at seq={entry.seq_id}",
                )
            recomputed = compute_entry_hash(
                entry.prev_hash,
                entry.event_type,
                entry.config_hash,
                entry.created_at_utc,
                entry.payload,
            )
            if entry.entry_hash != recomputed:
                return ChainVerificationResult(
                    valid=False,
                    checked_entries=idx + 1,
                    broken_at_seq=entry.seq_id,
                    head_hash=chain[-1].entry_hash,
                    reason=f"ENTRY_HASH_TAMPERED at seq={entry.seq_id}",
                )
            expected_prev = entry.entry_hash

        return ChainVerificationResult(
            valid=True,
            checked_entries=len(chain),
            broken_at_seq=None,
            head_hash=chain[-1].entry_hash,
            reason="CHAIN_VERIFIED",
        )

    def summarize(self, config_hash: str) -> LedgerSummary:
        """Return cached summary if config_hash matches active binding, else recompute."""
        if self._active_config_hash and self._active_config_hash != config_hash:
            self.invalidate_cache(config_hash)
        elif not self._active_config_hash:
            self._active_config_hash = config_hash

        if config_hash in self._summary_cache:
            self._cache_hits += 1
            cached = self._summary_cache[config_hash]
            return LedgerSummary(
                config_hash=cached.config_hash,
                cache_hit=True,
                total_entries=cached.total_entries,
                counts_by_type=cached.counts_by_type,
                head_hash=cached.head_hash,
                chain_valid=cached.chain_valid,
            )

        self._cache_misses += 1
        entries = self.list_entries()
        counts: dict[str, int] = {}
        for item in entries:
            counts[item.event_type] = counts.get(item.event_type, 0) + 1
        ver = self.verify_chain(entries)
        summary = LedgerSummary(
            config_hash=config_hash,
            cache_hit=False,
            total_entries=len(entries),
            counts_by_type=counts,
            head_hash=ver.head_hash,
            chain_valid=ver.valid,
        )
        self._summary_cache[config_hash] = summary
        return summary

    def export_atomic_json(self, output_path: str | Path, config_hash: str | None = None) -> Path:
        """Export ledger chain and verification metadata via fsync + os.replace."""
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        entries = self.list_entries()
        ver = self.verify_chain(entries)
        doc = {
            "config_hash": config_hash or self._active_config_hash,
            "verification": ver.to_dict(),
            "entries": [e.to_dict() for e in entries],
        }
        tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        return target
