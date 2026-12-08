"""Unit tests for ltl_ab_ledger SHA-256 hash chain, cache binding, and atomic JSON export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pallet_load_ab.ltl_ab_ledger import GENESIS_HASH, LedgerEntry, LtlAbLedgerService
from pallet_load_ab.pallet_wal_db import PalletWalDB


class TestLtlAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "ledger.sqlite3"
        self.db = PalletWalDB(self.db_path)
        self.ledger = LtlAbLedgerService(db=self.db)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_empty_chain_verifies_with_genesis_hash(self) -> None:
        res = self.ledger.verify_chain()
        self.assertTrue(res.valid)
        self.assertEqual(res.checked_entries, 0)
        self.assertEqual(res.head_hash, GENESIS_HASH)

    def test_append_links_prev_hash_and_verifies_full_chain(self) -> None:
        e1 = self.ledger.append_event("AB_ASSIGN", "cfg-v1", {"req": "R1", "bucket": 120})
        e2 = self.ledger.append_event("AB_ASSIGN", "cfg-v1", {"req": "R2", "bucket": 450})
        e3 = self.ledger.append_event("BREAKER_TRIP", "cfg-v2", {"reason": "claim_spike"})
        self.assertEqual(e1.prev_hash, GENESIS_HASH)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        self.assertEqual(e3.prev_hash, e2.entry_hash)

        ver = self.ledger.verify_chain()
        self.assertTrue(ver.valid)
        self.assertEqual(ver.checked_entries, 3)
        self.assertEqual(ver.head_hash, e3.entry_hash)

    def test_tampered_payload_detected_at_exact_sequence_id(self) -> None:
        self.ledger.append_event("AB_ASSIGN", "cfg-v1", {"req": "R1", "variant": "ctrl"})
        self.ledger.append_event("AB_ASSIGN", "cfg-v1", {"req": "R2", "variant": "treat"})
        entries = self.ledger.list_entries()
        tampered = [
            entries[0],
            LedgerEntry(
                seq_id=entries[1].seq_id,
                event_type=entries[1].event_type,
                config_hash=entries[1].config_hash,
                payload={"req": "R2", "variant": "TAMPERED"},
                prev_hash=entries[1].prev_hash,
                entry_hash=entries[1].entry_hash,
                created_at_utc=entries[1].created_at_utc,
            ),
        ]
        ver = self.ledger.verify_chain(tampered)
        self.assertFalse(ver.valid)
        self.assertEqual(ver.broken_at_seq, 2)

    def test_broken_prev_hash_link_detected(self) -> None:
        self.ledger.append_event("AB_ASSIGN", "cfg-v1", {"req": "R1"})
        self.ledger.append_event("AB_ASSIGN", "cfg-v1", {"req": "R2"})
        entries = self.ledger.list_entries()
        broken = [
            entries[0],
            LedgerEntry(
                seq_id=entries[1].seq_id,
                event_type=entries[1].event_type,
                config_hash=entries[1].config_hash,
                payload=entries[1].payload,
                prev_hash="f" * 64,
                entry_hash=entries[1].entry_hash,
                created_at_utc=entries[1].created_at_utc,
            ),
        ]
        ver = self.ledger.verify_chain(broken)
        self.assertFalse(ver.valid)
        self.assertIn("PREV_HASH_MISMATCH", ver.reason)

    def test_summary_cache_bound_to_config_hash_and_invalidated(self) -> None:
        self.ledger.append_event("AB_ASSIGN", "cfg-1", {"req": "R1"})
        s1 = self.ledger.summarize("cfg-1")
        s2 = self.ledger.summarize("cfg-1")
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)

        self.ledger.invalidate_cache("cfg-2")
        s3 = self.ledger.summarize("cfg-2")
        self.assertFalse(s3.cache_hit)
        self.assertEqual(self.ledger.cache_stats()["invalidation_count"], 1)

    def test_atomic_json_export_fsync_replace_leaves_no_temp_files(self) -> None:
        self.ledger.append_event("AB_ASSIGN", "cfg-1", {"req": "R1"})
        self.ledger.append_event("EXP_PUBLISH", "cfg-2", {"version": 2})
        out_path = Path(self._tmpdir.name) / "exports" / "ledger_chain.json"
        written = self.ledger.export_atomic_json(out_path, config_hash="cfg-2")
        self.assertEqual(written, out_path)
        doc = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertTrue(doc["verification"]["valid"])
        self.assertEqual(len(doc["entries"]), 2)
        leftover_tmps = list(out_path.parent.glob(".*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_in_memory_mode_without_sqlite_works_independently(self) -> None:
        mem_ledger = LtlAbLedgerService(db=None)
        e1 = mem_ledger.append_event("STANDALONE", "cfg-mem", {"ok": True})
        self.assertEqual(e1.seq_id, 1)
        self.assertTrue(mem_ledger.verify_chain().valid)


if __name__ == "__main__":
    unittest.main()
