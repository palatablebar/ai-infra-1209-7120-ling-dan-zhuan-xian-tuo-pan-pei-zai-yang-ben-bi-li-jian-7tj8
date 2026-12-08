"""Optimistic-locked experiment version registry with 3-downstream cache invalidation."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from pallet_load_ab.damage_breaker_gate.contracts import BreakerPolicy
from pallet_load_ab.damage_breaker_gate.service import DamageBreakerGateService
from pallet_load_ab.ltl_ab_ledger.service import LtlAbLedgerService
from pallet_load_ab.pallet_exp_registry.contracts import (
    ConfigChangeReceipt,
    ExperimentStateSnapshot,
    InvalidRegistryPayloadError,
)
from pallet_load_ab.pallet_wal_db import PalletWalDB, VersionNotFoundError
from pallet_load_ab.stack_ortho_matrix.service import StackOrthoMatrixService


def compute_config_hash(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hash over layers and guardrail policy."""
    canonical = json.dumps(
        {
            "layers": payload.get("layers", []),
            "guardrail_policy": payload.get("guardrail_policy", {}),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PalletExpRegistryService:
    """Manages versioned experiment configs and broadcasts cache invalidation to 3 modules."""

    DOWNSTREAM_NAMES: tuple[str, ...] = (
        "stack_ortho_matrix",
        "damage_breaker_gate",
        "ltl_ab_ledger",
    )

    def __init__(
        self,
        db: PalletWalDB,
        stack_matrix: StackOrthoMatrixService | None = None,
        breaker_gate: DamageBreakerGateService | None = None,
        ledger: LtlAbLedgerService | None = None,
    ) -> None:
        self.db = db
        self.stack_matrix = stack_matrix or StackOrthoMatrixService()
        self.breaker_gate = breaker_gate or DamageBreakerGateService()
        self.ledger = ledger or LtlAbLedgerService(db=db)

    def initialize_from_seed(
        self,
        seed_data: dict[str, Any],
        policy_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Seed SQLite WAL store if empty and synchronize downstream caches."""
        payload = {
            "layers": copy.deepcopy(seed_data.get("layers") or []),
            "guardrail_policy": copy.deepcopy(policy_data or seed_data.get("guardrail_policy") or {}),
        }
        config_hash = compute_config_hash(payload)
        active = self.db.seed_if_empty(
            payload=payload,
            config_hash=config_hash,
            reason=str(seed_data.get("reason", "initial-seed")),
            version=int(seed_data.get("version", 1)),
        )
        self._broadcast_invalidation(active["config_hash"], active["payload"].get("guardrail_policy"))
        return active

    def get_state(self) -> ExperimentStateSnapshot:
        active = self.db.get_active_config()
        if active is None:
            raise VersionNotFoundError("no active experiment config seeded")
        payload = active["payload"]
        return ExperimentStateSnapshot(
            version=active["version"],
            config_hash=active["config_hash"],
            status=active["status"],
            reason=active["reason"],
            source_version=active["source_version"],
            created_at_utc=active["created_at_utc"],
            layers=payload.get("layers", []),
            guardrail_policy=payload.get("guardrail_policy", {}),
            cache_bindings={
                "stack_ortho_matrix": self.stack_matrix.cache_stats(),
                "damage_breaker_gate": self.breaker_gate.cache_stats(),
                "ltl_ab_ledger": self.ledger.cache_stats(),
            },
        )

    def publish_config(
        self,
        expected_version: int,
        layers: list[dict[str, Any]],
        reason: str = "config-publish",
        guardrail_policy: dict[str, Any] | None = None,
        reject_overlaps: bool = True,
    ) -> ConfigChangeReceipt:
        """Optimistically publish a new config version and invalidate 3 downstream caches."""
        if not isinstance(layers, list) or not layers:
            raise InvalidRegistryPayloadError("layers must be a non-empty list")

        current = self.db.get_active_config()
        if current is None:
            raise VersionNotFoundError("no active experiment config to update")

        merged_policy = copy.deepcopy(
            guardrail_policy if guardrail_policy is not None else current["payload"].get("guardrail_policy", {})
        )
        payload = {
            "layers": copy.deepcopy(layers),
            "guardrail_policy": merged_policy,
        }
        new_hash = compute_config_hash(payload)
        # Validate layer structure, BPS conservation, and UTC half-open window overlaps before commit.
        self.stack_matrix.compile_layers(layers, new_hash, reject_overlaps=reject_overlaps)

        saved = self.db.publish_version_optimistic(
            expected_version=int(expected_version),
            payload=payload,
            config_hash=new_hash,
            reason=str(reason or "config-publish"),
            status="ACTIVE",
            target_modules=self.DOWNSTREAM_NAMES,
        )
        self._broadcast_invalidation(saved["config_hash"], merged_policy)
        self.breaker_gate.set_state("CLOSED")
        self.ledger.append_event(
            event_type="EXP_PUBLISH",
            config_hash=saved["config_hash"],
            payload={
                "version": saved["version"],
                "expected_version": int(expected_version),
                "reason": saved["reason"],
            },
        )
        return ConfigChangeReceipt(
            action="PUBLISH",
            version=saved["version"],
            previous_version=int(expected_version),
            source_version=saved["source_version"],
            config_hash=saved["config_hash"],
            status=saved["status"],
            reason=saved["reason"],
            invalidated_modules=self.DOWNSTREAM_NAMES,
            created_at_utc=saved["created_at_utc"],
        )

    def trip_and_isolate(
        self,
        expected_version: int,
        reason: str,
        metrics: dict[str, Any] | None = None,
        target_layer_id: str | None = None,
    ) -> ConfigChangeReceipt:
        """Trip breaker under optimistic lock, isolate treatment traffic to baseline, and invalidate caches."""
        current = self.db.get_active_config()
        if current is None:
            raise VersionNotFoundError("no active experiment config")

        prev_state = self.breaker_gate.state
        payload = copy.deepcopy(current["payload"])
        new_layers = payload.get("layers", [])
        for layer in new_layers:
            if target_layer_id and layer.get("layer_id") != target_layer_id:
                continue
            for exp in layer.get("experiments", []):
                variants = exp.get("variants") or []
                if len(variants) >= 2:
                    # Force 100% weight to first control variant during tripped isolation.
                    for idx, var in enumerate(variants):
                        var["weight"] = 1.0 if idx == 0 else 0.0

        new_hash = compute_config_hash(payload)
        saved = self.db.record_breaker_trip_optimistic(
            expected_version=int(expected_version),
            prev_state=prev_state,
            next_state="OPEN",
            reason=str(reason or "damage-guardrail-trip"),
            metrics=dict(metrics or {}),
            new_payload=payload,
            new_config_hash=new_hash,
            target_modules=self.DOWNSTREAM_NAMES,
        )
        self._broadcast_invalidation(saved["config_hash"], payload.get("guardrail_policy"))
        self.breaker_gate.set_state("OPEN")
        self.ledger.append_event(
            event_type="BREAKER_TRIP",
            config_hash=saved["config_hash"],
            payload={
                "version": saved["version"],
                "tripped_from_version": int(expected_version),
                "prev_state": prev_state,
                "next_state": "OPEN",
                "reason": saved["reason"],
                "metrics": dict(metrics or {}),
            },
        )
        return ConfigChangeReceipt(
            action="TRIP",
            version=saved["version"],
            previous_version=int(expected_version),
            source_version=saved["source_version"],
            config_hash=saved["config_hash"],
            status=saved["status"],
            reason=saved["reason"],
            invalidated_modules=self.DOWNSTREAM_NAMES,
            created_at_utc=saved["created_at_utc"],
        )

    def rollback_version(
        self,
        expected_version: int,
        target_version: int | None = None,
        reason: str = "rollback-to-healthy-version",
    ) -> ConfigChangeReceipt:
        """Roll back to a prior healthy config version via monotonic new version publish."""
        current = self.db.get_active_config()
        if current is None:
            raise VersionNotFoundError("no active experiment config")

        versions = self.db.list_versions()
        chosen: dict[str, Any] | None = None
        if target_version is not None:
            chosen = self.db.get_version(int(target_version))
            if chosen is None:
                raise VersionNotFoundError(f"target version {target_version} does not exist")
        else:
            for item in reversed(versions):
                if item["version"] < current["version"] and item["status"] == "ACTIVE":
                    chosen = item
                    break
            if chosen is None:
                chosen = self.db.get_version(1)

        if chosen is None:
            raise VersionNotFoundError("no rollback target version available")

        restored_payload = copy.deepcopy(chosen["payload"])
        new_hash = compute_config_hash(restored_payload)
        saved = self.db.publish_version_optimistic(
            expected_version=int(expected_version),
            payload=restored_payload,
            config_hash=new_hash,
            reason=str(reason or f"rollback-to-v{chosen['version']}"),
            status="ACTIVE",
            target_modules=self.DOWNSTREAM_NAMES,
            source_version=chosen["version"],
        )
        self._broadcast_invalidation(saved["config_hash"], restored_payload.get("guardrail_policy"))
        self.breaker_gate.set_state("CLOSED")
        self.ledger.append_event(
            event_type="EXP_ROLLBACK",
            config_hash=saved["config_hash"],
            payload={
                "version": saved["version"],
                "expected_version": int(expected_version),
                "source_version": chosen["version"],
                "reason": saved["reason"],
            },
        )
        return ConfigChangeReceipt(
            action="ROLLBACK",
            version=saved["version"],
            previous_version=int(expected_version),
            source_version=chosen["version"],
            config_hash=saved["config_hash"],
            status=saved["status"],
            reason=saved["reason"],
            invalidated_modules=self.DOWNSTREAM_NAMES,
            created_at_utc=saved["created_at_utc"],
        )

    def _broadcast_invalidation(
        self,
        new_config_hash: str,
        raw_policy: dict[str, Any] | None,
    ) -> None:
        self.stack_matrix.invalidate_cache(new_config_hash)
        if raw_policy:
            self.breaker_gate.update_policy(BreakerPolicy.from_dict(raw_policy), new_config_hash)
        else:
            self.breaker_gate.invalidate_cache(new_config_hash)
        self.ledger.invalidate_cache(new_config_hash)
