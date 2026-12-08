"""Unit tests for pallet_exp_registry SQLite WAL optimistic locking and cache invalidation."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from pallet_load_ab.damage_breaker_gate import DamageBreakerGateService
from pallet_load_ab.ltl_ab_ledger import LtlAbLedgerService
from pallet_load_ab.pallet_exp_registry import InvalidRegistryPayloadError, PalletExpRegistryService
from pallet_load_ab.pallet_wal_db import PalletWalDB, StaleConfigVersionError, VersionNotFoundError
from pallet_load_ab.stack_ortho_matrix import StackOrthoMatrixService, parse_utc_dt

SEED_PATH = Path(__file__).resolve().parents[1] / "configs" / "exp_layer_seed.json"
POLICY_PATH = Path(__file__).resolve().parents[1] / "configs" / "pallet_ab_policy.json"


class TestPalletExpRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "registry.sqlite3"
        self.db = PalletWalDB(self.db_path)
        self.matrix = StackOrthoMatrixService()
        self.gate = DamageBreakerGateService()
        self.ledger = LtlAbLedgerService(db=self.db)
        self.registry = PalletExpRegistryService(
            db=self.db,
            stack_matrix=self.matrix,
            breaker_gate=self.gate,
            ledger=self.ledger,
        )
        self.seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        self.policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
        self.registry.initialize_from_seed(self.seed, self.policy)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_seed_creates_version_one_and_binds_config_hash(self) -> None:
        state = self.registry.get_state()
        self.assertEqual(state.version, 1)
        self.assertEqual(state.status, "ACTIVE")
        self.assertEqual(self.matrix.cache_stats()["active_config_hash"], state.config_hash)
        self.assertEqual(self.gate.cache_stats()["active_config_hash"], state.config_hash)
        self.assertEqual(self.ledger.cache_stats()["active_config_hash"], state.config_hash)

    def test_publish_updates_config_hash_and_broadcasts_three_downstream_invalidations(self) -> None:
        v1 = self.registry.get_state()
        # Prime caches in all three downstream modules under v1 hash.
        self.matrix.assign_from_buckets(
            v1.layers, v1.config_hash, {"layer_stack_algo": 100}, parse_utc_dt("2026-06-15T10:00:00Z")
        )
        self.gate.assess_request_ood("REQ-1", [3.5, 0.1, -0.5, -1.0], 0.4, 0.4, 0.4, v1.config_hash)
        self.ledger.summarize(v1.config_hash)
        self.assertEqual(self.matrix.cache_stats()["compiled_entries"], 1)
        self.assertEqual(self.gate.cache_stats()["ood_cache_entries"], 1)
        self.assertEqual(self.ledger.cache_stats()["summary_cache_entries"], 1)

        new_layers = copy.deepcopy(v1.layers)
        new_layers[0]["experiments"][0]["variants"] = [
            {"variant_id": "control_heuristic", "weight": 0.25},
            {"variant_id": "treat_3d_pack_milp", "weight": 0.50},
            {"variant_id": "treat_layer_dp_v2", "weight": 0.25},
        ]
        receipt = self.registry.publish_config(expected_version=1, layers=new_layers, reason="ramp-up")
        self.assertEqual(receipt.version, 2)
        self.assertNotEqual(receipt.config_hash, v1.config_hash)
        self.assertEqual(
            receipt.invalidated_modules,
            ("stack_ortho_matrix", "damage_breaker_gate", "ltl_ab_ledger"),
        )
        # Verify all three downstream caches were cleared and rebound to v2 config_hash.
        self.assertEqual(self.matrix.cache_stats()["compiled_entries"], 0)
        self.assertEqual(self.matrix.cache_stats()["active_config_hash"], receipt.config_hash)
        self.assertEqual(self.gate.cache_stats()["ood_cache_entries"], 0)
        self.assertEqual(self.gate.cache_stats()["active_config_hash"], receipt.config_hash)
        self.assertEqual(self.ledger.cache_stats()["summary_cache_entries"], 0)
        self.assertEqual(self.ledger.cache_stats()["active_config_hash"], receipt.config_hash)

    def test_stale_expected_version_rejected_without_mutating_active_state(self) -> None:
        v1 = self.registry.get_state()
        new_layers = copy.deepcopy(v1.layers)
        new_layers[1]["experiments"][0]["priority_rank"] = 99
        self.registry.publish_config(expected_version=1, layers=new_layers, reason="advance-to-v2")

        with self.assertRaises(StaleConfigVersionError) as ctx:
            self.registry.publish_config(expected_version=1, layers=v1.layers, reason="stale-writer")
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        self.assertEqual(self.registry.get_state().version, 2)

    def test_trip_and_isolate_forces_control_weight_and_sets_open_state(self) -> None:
        receipt = self.registry.trip_and_isolate(
            expected_version=1,
            reason="claim_spike_0.045",
            metrics={"claim_rate": 0.045},
        )
        self.assertEqual(receipt.version, 2)
        self.assertEqual(receipt.status, "TRIPPED")
        self.assertEqual(self.gate.state, "OPEN")
        state = self.registry.get_state()
        variants = state.layers[0]["experiments"][0]["variants"]
        self.assertEqual(variants[0]["weight"], 1.0)
        self.assertEqual(variants[1]["weight"], 0.0)

    def test_rollback_restores_prior_healthy_payload_with_monotonic_version(self) -> None:
        v1 = self.registry.get_state()
        self.registry.trip_and_isolate(expected_version=1, reason="spike")
        rb = self.registry.rollback_version(expected_version=2, target_version=1, reason="recover-v1")
        self.assertEqual(rb.version, 3)
        self.assertEqual(rb.source_version, 1)
        self.assertEqual(rb.config_hash, v1.config_hash)
        self.assertEqual(self.gate.state, "CLOSED")

    def test_empty_layers_and_unknown_rollback_target_rejected(self) -> None:
        with self.assertRaises(InvalidRegistryPayloadError):
            self.registry.publish_config(expected_version=1, layers=[], reason="empty")
        with self.assertRaises(VersionNotFoundError):
            self.registry.rollback_version(expected_version=1, target_version=999)

    def test_wal_invalidation_log_records_version_history(self) -> None:
        v1 = self.registry.get_state()
        new_layers = copy.deepcopy(v1.layers)
        new_layers[0]["experiments"][0]["priority_rank"] = 120
        self.registry.publish_config(expected_version=1, layers=new_layers, reason="v2")
        logs = self.db.list_invalidation_logs()
        self.assertGreaterEqual(len(logs), 1)
        self.assertEqual(logs[-1]["version"], 2)
        self.assertEqual(
            logs[-1]["target_modules"],
            ["stack_ortho_matrix", "damage_breaker_gate", "ltl_ab_ledger"],
        )


if __name__ == "__main__":
    unittest.main()
