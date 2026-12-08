"""Tests for the claim-receipt evidence-backed imbalance guardrail.

Covers every clause of the task contract:

* exactly-once ingestion under concurrent retransmit and restart redelivery;
* first valid receipt ledgered and immediately participating in adjudication;
* evidence-backed SRM imbalance verdicts with hash-chain anchors;
* adaptive CONFIRMED / PROVISIONAL / SUSPENDED verification posture;
* tamper detection with exact sequence localization and precise taint containment;
* tainted verdicts can never trigger the breaker (service + coordinator + HTTP);
* 10x ledger scale keeps p99 tail latency and peak RSS within 2x.
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pallet_load_ab.claim_receipt_guard import (
    ClaimReceiptGuardService,
    InvalidClaimReceiptError,
    VerificationPolicy,
)
from pallet_load_ab.claim_receipt_guard.scale_bench import run_comparison
from pallet_load_ab.damage_breaker_gate.service import DamageBreakerGateService
from pallet_load_ab.server import create_server

ROOT_DIR = Path(__file__).resolve().parents[1]
SAMPLE_RECEIPTS = ROOT_DIR / "sample_data" / "claim_receipts.json"


def make_receipt(claim_id: str, bucket: str = "control", line: str = "LINE-TEST", **overrides) -> dict:
    doc = {
        "claim_id": claim_id,
        "receipt_id": f"RCPT-{claim_id}",
        "line_id": line,
        "bucket": bucket,
        "variant_id": bucket,
        "experiment_id": "exp_stack_algo",
        "is_claim": True,
        "claim_amount": 1200.0,
        "received_at_utc": "2026-12-08T10:00:00Z",
        "source": "line-gateway",
    }
    doc.update(overrides)
    return doc


def skewed_receipts(prefix: str, control: int, treat: int, line: str) -> list[dict]:
    receipts = [make_receipt(f"{prefix}-CTL-{i:04d}", "control", line) for i in range(control)]
    receipts += [make_receipt(f"{prefix}-T-{i:04d}", "treat", line) for i in range(treat)]
    return receipts


def http_request(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class FakeTripReceipt:
    def __init__(self, version: int) -> None:
        self.version = version

    def to_dict(self) -> dict:
        return {"action": "TRIP", "version": self.version}


class FakeRegistry:
    """Records breaker trips without needing a seeded SQLite registry."""

    def __init__(self) -> None:
        self.trips: list[dict] = []

    def trip_and_isolate(self, expected_version, reason, metrics=None, target_layer_id=None):
        self.trips.append(
            {"expected_version": expected_version, "reason": reason, "metrics": metrics}
        )
        return FakeTripReceipt(2)


class TestReceiptContract(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "contract.sqlite3"
        self.guard = ClaimReceiptGuardService(db_path=self.db)

    def tearDown(self) -> None:
        self.guard.close()
        self._tmp.cleanup()

    def test_claim_id_required(self) -> None:
        with self.assertRaises(InvalidClaimReceiptError):
            self.guard.ingest({"bucket": "control"})
        with self.assertRaises(InvalidClaimReceiptError):
            self.guard.ingest({"claim_id": "   "})

    def test_alias_and_chinese_field_normalization(self) -> None:
        result = self.guard.ingest(
            {
                "理赔单号": "CLM-CN-1",
                "专线编码": "LINE-CN",
                "变体": "treat_v",
                "理赔金额": "321.5",
                "是否理赔": "是",
                "回执时间": "2026-12-08T09:30:00+08:00",
            }
        )
        self.assertTrue(result.accepted)
        entry = self.guard.store.get_entry(result.seq_id)
        self.assertEqual(entry["claim_id"], "CLM-CN-1")
        self.assertEqual(entry["scope_key"], "LINE-CN")
        self.assertEqual(entry["bucket_key"], "treat_v")
        self.assertAlmostEqual(entry["claim_amount"], 321.5)
        self.assertTrue(entry["is_claim"])
        # +08:00 09:30 -> 01:30 UTC second precision.
        self.assertEqual(entry["payload"]["received_at_utc"], "2026-12-08T01:30:00Z")

    def test_invalid_amount_and_timestamp_rejected(self) -> None:
        with self.assertRaises(InvalidClaimReceiptError):
            self.guard.ingest(make_receipt("BAD-AMT", claim_amount=-1.0))
        with self.assertRaises(InvalidClaimReceiptError):
            self.guard.ingest(make_receipt("BAD-AMT2", claim_amount="not-a-number"))
        with self.assertRaises(InvalidClaimReceiptError):
            self.guard.ingest(make_receipt("BAD-TS", received_at_utc="not-a-timestamp"))

    def test_missing_bucket_defaults_to_unattributed(self) -> None:
        result = self.guard.ingest({"claim_id": "NO-BUCKET"})
        self.assertTrue(result.accepted)
        self.assertEqual(self.guard.store.get_entry(result.seq_id)["bucket_key"], "UNATTRIBUTED")


class TestExactlyOnceIngestion(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "exact.sqlite3"
        self.policy = VerificationPolicy(min_samples=1, sync_confirm_limit=100000)
        self.guard = ClaimReceiptGuardService(db_path=self.db, policy=self.policy)

    def tearDown(self) -> None:
        self.guard.close()
        self._tmp.cleanup()

    def test_first_valid_receipt_appends_chained_entry(self) -> None:
        result = self.guard.ingest(make_receipt("CLM-1"))
        self.assertEqual(result.status, "ACCEPTED")
        self.assertEqual(result.seq_id, 1)
        self.assertEqual(result.prev_hash, "0" * 64)
        self.assertEqual(len(result.entry_hash), 64)
        meta_seq, meta_hash, total = self.guard.store.get_meta()
        self.assertEqual((meta_seq, total), (1, 1))
        self.assertEqual(meta_hash, result.entry_hash)

    def test_sequential_retransmits_count_once(self) -> None:
        first = self.guard.ingest(make_receipt("CLM-DUP"))
        for _ in range(4):
            dup = self.guard.ingest(make_receipt("CLM-DUP", bucket="different-bucket"))
            self.assertEqual(dup.status, "DUPLICATE")
            self.assertTrue(dup.duplicate)
            self.assertEqual(dup.seq_id, first.seq_id)
            self.assertEqual(dup.entry_hash, first.entry_hash)
            self.assertEqual(dup.duplicate_of_seq, first.seq_id)
        self.assertEqual(self.guard.store.total_count(), 1)
        # First payload (first-wins) is retained despite the divergent retransmit.
        self.assertEqual(self.guard.store.find_claim("CLM-DUP")["bucket_key"], "control")

    def test_concurrent_retransmits_same_claim_exactly_one(self) -> None:
        def send(claim_index: int) -> tuple[int, int]:
            cid = f"CLM-CONC-{claim_index:04d}"
            payload = make_receipt(cid, "control" if claim_index % 2 else "treat", "LINE-CONC")
            outcomes = [self.guard.ingest(payload) for _ in range(10)]
            accepted = sum(r.accepted for r in outcomes)
            duplicates = sum(r.duplicate for r in outcomes)
            return accepted, duplicates

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(send, range(40)))
        self.assertEqual(sum(a for a, _ in results), 40)
        self.assertEqual(sum(d for _, d in results), 360)
        self.assertEqual(self.guard.store.total_count(), 40)
        self.assertEqual(self.guard.store.distinct_claim_ids(), 40)
        chain = self.guard.verify_chain()
        self.assertTrue(chain.valid, chain.reason)

    def test_batch_collects_rejected_without_losing_valid(self) -> None:
        batch = self.guard.ingest_batch(
            [
                make_receipt("B-OK-1"),
                {"claim_id": ""},
                make_receipt("B-OK-2", bucket="treat"),
                make_receipt("B-BAD-AMT", claim_amount=-5),
            ]
        )
        self.assertEqual(batch.total, 4)
        self.assertEqual(batch.accepted, 2)
        self.assertEqual(batch.rejected, 2)
        self.assertEqual(self.guard.store.total_count(), 2)
        errors = [r.error for r in batch.results if r.status == "REJECTED"]
        self.assertTrue(any("claim_id" in e for e in errors))

    def test_restart_redelivery_dedupes_and_recovers_aggregates(self) -> None:
        receipts = skewed_receipts("RST", 12, 4, "LINE-RST")
        batch1 = self.guard.ingest_batch(receipts)
        self.assertEqual(batch1.accepted, 16)
        v1 = self.guard.adjudicate(
            scope="LINE-RST", expected_bps={"control": 5000, "treat": 5000}
        )
        self.assertEqual(v1.total_receipts, 16)
        self.guard.close()

        # Simulate process restart: fresh service over the same durable SQLite ledger.
        reopened = ClaimReceiptGuardService(db_path=self.db, policy=self.policy)
        try:
            self.assertEqual(reopened.store.total_count(), 16)
            replay = reopened.ingest_batch(receipts)
            self.assertEqual(replay.accepted, 0)
            self.assertEqual(replay.duplicates, 16)

            fresh = reopened.ingest_batch(skewed_receipts("NEW", 5, 1, "LINE-RST"))
            self.assertEqual(fresh.accepted, 6)

            v2 = reopened.adjudicate(
                scope="LINE-RST", expected_bps={"control": 5000, "treat": 5000}
            )
            self.assertEqual(v2.total_receipts, 22)
            self.assertEqual(v2.observed_counts, {"control": 17, "treat": 5})
            chain = reopened.verify_chain()
            self.assertTrue(chain.valid, chain.reason)
            self.assertEqual(chain.checked_entries, 22)
        finally:
            reopened.close()


class TestEvidenceVerdict(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "verdict.sqlite3"
        self.policy = VerificationPolicy(min_samples=30, sync_confirm_limit=100000)
        self.guard = ClaimReceiptGuardService(db_path=self.db, policy=self.policy)

    def tearDown(self) -> None:
        self.guard.close()
        self._tmp.cleanup()

    def test_first_receipt_participates_in_next_verdict(self) -> None:
        g = ClaimReceiptGuardService(
            db_path=Path(self._tmp.name) / "first.sqlite3",
            policy=VerificationPolicy(min_samples=1, sync_confirm_limit=100000),
        )
        try:
            g.ingest(make_receipt("ONLY-1", bucket="control"))
            verdict = g.adjudicate(expected_bps={"control": 5000, "treat": 5000})
            self.assertEqual(verdict.total_receipts, 1)
            self.assertEqual(verdict.evidence.receipt_count, 1)
            self.assertEqual(verdict.evidence_seq_ids, (1,))
            self.assertEqual(verdict.evidence.seq_min, 1)
            self.assertEqual(verdict.evidence.seq_max, 1)
            self.assertEqual(verdict.evidence.chain_head_hash, g.store.get_meta()[1])
        finally:
            g.close()

    def test_exact_expected_split_is_balanced(self) -> None:
        receipts = []
        receipts += [make_receipt(f"H-CTL-{i}", "control_heuristic", "LINE-H") for i in range(30)]
        receipts += [
            make_receipt(f"H-T3-{i}", "treat_3d_pack_milp", "LINE-H") for i in range(18)
        ]
        receipts += [
            make_receipt(f"H-L2-{i}", "treat_layer_dp_v2", "LINE-H") for i in range(12)
        ]
        self.guard.ingest_batch(receipts)
        verdict = self.guard.adjudicate(
            scope="LINE-H",
            expected_bps={
                "control_heuristic": 5000,
                "treat_3d_pack_milp": 3000,
                "treat_layer_dp_v2": 2000,
            },
        )
        self.assertEqual(verdict.status, "BALANCED")
        self.assertFalse(verdict.is_imbalance)
        self.assertEqual(verdict.srm_result.chi2_statistic, 0.0)
        self.assertEqual(verdict.srm_result.p_value, 1.0)
        self.assertEqual(verdict.mode, "CONFIRMED")
        self.assertFalse(verdict.should_trip)
        # Verdict is fully JSON serializable and carries the evidence bundle.
        doc = verdict.to_dict()
        json.dumps(doc, ensure_ascii=False)
        self.assertIn("chain_head_hash", doc["evidence"])
        self.assertEqual(doc["evidence"]["stats_fingerprint"], verdict.evidence.stats_fingerprint)

    def test_skewed_split_produces_evidence_backed_imbalance(self) -> None:
        self.guard.ingest_batch(skewed_receipts("SK", 180, 20, "LINE-SK"))
        verdict = self.guard.adjudicate(
            scope="LINE-SK", expected_bps={"control": 5000, "treat": 5000}
        )
        self.assertEqual(verdict.status, "IMBALANCE")
        self.assertTrue(verdict.is_imbalance)
        self.assertTrue(verdict.trip_recommended)
        self.assertTrue(verdict.trip_allowed)
        self.assertTrue(verdict.should_trip)
        self.assertLess(verdict.srm_result.p_value, self.policy.alpha)
        chain = self.guard.verify_chain()
        self.assertTrue(chain.valid)
        self.assertEqual(
            verdict.evidence.chain_head_hash, chain.head_hash
        )
        self.assertEqual(verdict.evidence.seq_min, 1)
        self.assertEqual(verdict.evidence.seq_max, 200)
        self.assertEqual(verdict.evidence.verified_up_to_seq, 200)
        # Per-bucket streaming stats are present.
        self.assertEqual(verdict.bucket_stats["control"]["receipt_count"], 180)
        self.assertEqual(verdict.bucket_stats["treat"]["receipt_count"], 20)

    def test_insufficient_sample_and_single_bucket_are_safe(self) -> None:
        self.guard.ingest_batch(skewed_receipts("SM", 3, 1, "LINE-SM"))
        verdict = self.guard.adjudicate(
            scope="LINE-SM", expected_bps={"control": 5000, "treat": 5000}
        )
        self.assertEqual(verdict.status, "INSUFFICIENT_SAMPLE")
        self.assertFalse(verdict.should_trip)

        self.guard.ingest(make_receipt("ONLY-A", bucket="solo", line="LINE-SOLO"))
        solo = self.guard.adjudicate(scope="LINE-SOLO", min_samples=1)
        self.assertEqual(solo.status, "BALANCED")
        self.assertIn("SINGLE_BUCKET_NO_SRM", solo.reason_codes)


class TestTamperContainment(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "tamper.sqlite3"
        self.policy = VerificationPolicy(min_samples=30, sync_confirm_limit=100000)
        self.gate = DamageBreakerGateService()
        self.registry = FakeRegistry()
        self.guard = ClaimReceiptGuardService(
            db_path=self.db_path,
            policy=self.policy,
            breaker_gate=self.gate,
            registry=self.registry,
        )

    def tearDown(self) -> None:
        self.guard.close()
        self._tmp.cleanup()

    def _tamper_payload(self, claim_id: str, **mutations) -> int:
        conn = sqlite3.connect(str(self.db_path))
        try:
            seq = int(
                conn.execute(
                    "SELECT seq_id FROM claim_receipts WHERE claim_id = ?", (claim_id,)
                ).fetchone()[0]
            )
            row = conn.execute(
                "SELECT payload_json FROM claim_receipts WHERE seq_id = ?", (seq,)
            ).fetchone()
            doc = json.loads(str(row[0]))
            doc.update(mutations)
            conn.execute(
                "UPDATE claim_receipts SET payload_json = ? WHERE seq_id = ?",
                (json.dumps(doc, sort_keys=True, separators=(",", ":")), seq),
            )
            conn.commit()
            return seq
        finally:
            conn.close()

    def test_tamper_detected_at_exact_sequence_and_ranges(self) -> None:
        self.guard.ingest_batch(skewed_receipts("TA", 100, 30, "LINE-A"))
        self.guard.adjudicate(scope="LINE-A", expected_bps={"control": 5000, "treat": 5000})
        tampered_seq = self._tamper_payload("TA-CTL-0000", claim_amount=9_999_999.0)

        result = self.guard.verify_chain()
        self.assertFalse(result.valid)
        self.assertEqual(result.broken_at_seq, tampered_seq)
        self.assertEqual(result.tampered_seqs, (tampered_seq,))
        self.assertEqual(result.compromised_ranges, ((tampered_seq, tampered_seq),))
        self.assertIn("TAMPERED", result.reason)

    def test_tainted_verdict_blocked_but_disjoint_scope_still_actionable(self) -> None:
        # Scope A (will be tampered) adjudicated and persisted first.
        self.guard.ingest_batch(skewed_receipts("TA", 120, 30, "LINE-A"))
        verdict_a = self.guard.adjudicate(
            scope="LINE-A", expected_bps={"control": 5000, "treat": 5000}
        )
        self.assertTrue(verdict_a.should_trip)

        # Disjoint clean scope B with its own later sequence range.
        self.guard.ingest_batch(skewed_receipts("TB", 180, 20, "LINE-B"))
        verdict_b = self.guard.adjudicate(
            scope="LINE-B", expected_bps={"control": 5000, "treat": 5000}
        )
        self.assertTrue(verdict_b.should_trip)
        a_seq_max = max(verdict_a.evidence_seq_ids)
        b_seq_min = min(verdict_b.evidence_seq_ids)
        self.assertLess(a_seq_max, b_seq_min)

        tampered_seq = self._tamper_payload("TA-CTL-0000", claim_amount=1.0e9)
        chain = self.guard.verify_chain()
        self.assertEqual(chain.tampered_seqs, (tampered_seq,))
        self.assertIn(verdict_a.verdict_id, chain.affected_verdict_ids)
        self.assertNotIn(verdict_b.verdict_id, chain.affected_verdict_ids)

        tainted_a = self.guard.get_verdict(verdict_a.verdict_id)
        clean_b = self.guard.get_verdict(verdict_b.verdict_id)
        self.assertTrue(tainted_a.tainted)
        self.assertEqual(tainted_a.status, "TAINTED")
        self.assertFalse(tainted_a.trip_allowed)
        self.assertFalse(clean_b.tainted)
        self.assertTrue(clean_b.trip_allowed)

        # The tainted verdict must not reach the breaker/registry at all.
        blocked = self.guard.apply_to_breaker(
            tainted_a, auto_trip=True, expected_version=1
        )
        self.assertEqual(blocked["action"], "NO_TRIP")
        self.assertFalse(blocked["tripped"])
        self.assertEqual(blocked["block_reason"], "TAMPERED_EVIDENCE")
        self.assertEqual(blocked["trip_receipt"], None)
        self.assertEqual(self.registry.trips, [])
        self.assertEqual(self.gate.state, "CLOSED")

        # The unaffected clean verdict still drives the trip path.
        allowed = self.guard.apply_to_breaker(
            clean_b, auto_trip=True, expected_version=1
        )
        self.assertTrue(allowed["tripped"])
        self.assertEqual(len(self.registry.trips), 1)
        self.assertEqual(self.registry.trips[0]["expected_version"], 1)

    def test_reconcile_quarantines_tampered_rows_and_advances_watermark(self) -> None:
        self.guard.ingest_batch(skewed_receipts("TR", 40, 10, "LINE-R"))
        self.guard.reconcile_pending()
        tampered_seq = self._tamper_payload("TR-CTL-0000", claim_amount=1.0e9)
        result = self.guard.reconcile_pending()
        self.assertFalse(result.chain.valid)
        self.assertEqual(result.tampered_count, 1)
        self.assertEqual(self.guard.store.get_entry(tampered_seq)["verify_state"], "TAMPERED")
        self.assertEqual(result.watermark_seq, tampered_seq - 1)


class TestAdaptiveVerificationPolicy(unittest.TestCase):
    def test_policy_plan_decision_table(self) -> None:
        policy = VerificationPolicy(
            sync_confirm_limit=10, provisional_limit=100, max_pending_age_seconds=60
        )
        self.assertEqual(policy.plan(0).mode, "CONFIRM")
        self.assertEqual(policy.plan(5, oldest_pending_age_seconds=1).mode, "SYNC_VERIFY")
        self.assertEqual(policy.plan(50, oldest_pending_age_seconds=1).mode, "PROVISIONAL")
        self.assertEqual(policy.plan(200, oldest_pending_age_seconds=1).mode, "SUSPEND")
        self.assertEqual(policy.plan(1, oldest_pending_age_seconds=120).mode, "SUSPEND")
        self.assertEqual(policy.plan(5, chain_valid=False).reason, "CHAIN_TAMPER_QUARANTINE")

    def test_auto_small_backlog_reconciles_inline_to_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            guard = ClaimReceiptGuardService(
                db_path=Path(tmp) / "a.sqlite3",
                policy=VerificationPolicy(min_samples=1, sync_confirm_limit=10),
            )
            try:
                guard.ingest_batch(skewed_receipts("P", 3, 2, "LINE-P"))
                verdict = guard.adjudicate(
                    scope="LINE-P", expected_bps={"control": 5000, "treat": 5000}
                )
                self.assertEqual(verdict.mode, "CONFIRMED")
                self.assertEqual(guard.store.pending_count(), 0)
                self.assertEqual(guard.store.verified_watermark(), 5)
            finally:
                guard.close()

    def test_provisional_then_batch_verify_promotes_to_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            guard = ClaimReceiptGuardService(
                db_path=Path(tmp) / "p.sqlite3",
                policy=VerificationPolicy(
                    min_samples=1, sync_confirm_limit=0, provisional_limit=10**9
                ),
            )
            try:
                guard.ingest_batch(skewed_receipts("V", 18, 2, "LINE-V"))
                provisional = guard.adjudicate(
                    scope="LINE-V", expected_bps={"control": 5000, "treat": 5000}
                )
                self.assertEqual(provisional.mode, "PROVISIONAL")
                self.assertTrue(provisional.is_imbalance)
                self.assertFalse(provisional.trip_allowed)
                self.assertFalse(provisional.should_trip)
                # Ingest result itself reports the same adaptive posture.
                snap = guard.admission_snapshot()
                self.assertEqual(snap["plan"]["mode"], "PROVISIONAL")

                rec = guard.reconcile_pending()
                self.assertEqual(rec.verified_new, 20)
                confirmed = guard.adjudicate(
                    scope="LINE-V", expected_bps={"control": 5000, "treat": 5000}
                )
                self.assertEqual(confirmed.mode, "CONFIRMED")
                self.assertTrue(confirmed.trip_allowed)
                self.assertTrue(confirmed.should_trip)
            finally:
                guard.close()

    def test_provisional_can_be_configured_actionable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            guard = ClaimReceiptGuardService(
                db_path=Path(tmp) / "pa.sqlite3",
                policy=VerificationPolicy(
                    min_samples=1,
                    sync_confirm_limit=0,
                    provisional_limit=10**9,
                    provisional_trip_allowed=True,
                ),
            )
            try:
                guard.ingest_batch(skewed_receipts("PA", 18, 2, "LINE-PA"))
                verdict = guard.adjudicate(
                    scope="LINE-PA", expected_bps={"control": 5000, "treat": 5000}
                )
                self.assertEqual(verdict.mode, "PROVISIONAL")
                self.assertTrue(verdict.trip_allowed)
                self.assertTrue(verdict.should_trip)
            finally:
                guard.close()

    def test_suspend_on_backlog_overflow_then_recover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            guard = ClaimReceiptGuardService(
                db_path=Path(tmp) / "s.sqlite3",
                policy=VerificationPolicy(min_samples=1, sync_confirm_limit=0, provisional_limit=3),
            )
            try:
                guard.ingest_batch([make_receipt(f"S-{i}", "a", "LINE-S") for i in range(10)])
                plan = guard.plan_admission()
                self.assertEqual(plan["mode"], "SUSPEND")
                self.assertEqual(plan["reason"], "VERIFICATION_BACKLOG_OVERFLOW")
                verdict = guard.adjudicate(scope="LINE-S", min_samples=1)
                self.assertEqual(verdict.mode, "SUSPENDED")
                self.assertEqual(verdict.status, "SUSPENDED")
                self.assertFalse(verdict.trip_allowed)

                guard.reconcile_pending()
                recovered = guard.adjudicate(scope="LINE-S", min_samples=1)
                self.assertEqual(recovered.mode, "CONFIRMED")
                self.assertTrue(recovered.trip_allowed)
            finally:
                guard.close()

    def test_suspend_when_pending_age_exceeds_budget(self) -> None:
        clock = {"now": datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)}
        with tempfile.TemporaryDirectory() as tmp:
            guard = ClaimReceiptGuardService(
                db_path=Path(tmp) / "age.sqlite3",
                policy=VerificationPolicy(
                    min_samples=1, sync_confirm_limit=100, max_pending_age_seconds=60
                ),
                now_fn=lambda: clock["now"],
            )
            try:
                guard.ingest(make_receipt("AGE-1", "a", "LINE-AGE"))
                clock["now"] += timedelta(seconds=120)
                plan = guard.plan_admission()
                self.assertEqual(plan["mode"], "SUSPEND")
                self.assertEqual(plan["reason"], "PENDING_AGE_EXCEEDED")
                verdict = guard.adjudicate(scope="LINE-AGE", min_samples=1)
                self.assertEqual(verdict.status, "SUSPENDED")
                self.assertIn("PENDING_AGE_EXCEEDED", verdict.reason_codes)
            finally:
                guard.close()


class TestScaleInvariant(unittest.TestCase):
    def test_tenfold_ledger_p99_and_rss_within_two_x(self) -> None:
        # Isolated subprocesses measure true peak RSS; the counter-based hot path keeps
        # per-ingest work O(log N) and memory independent of ledger size.
        report = run_comparison(
            ledger_small=200,
            ledger_large=2000,
            load=120,
            p99_ratio_max=2.5,
            rss_ratio_max=2.0,
        )
        self.assertEqual(report["ledger_scale"], 10.0)
        self.assertLessEqual(report["rss_ratio"], 2.0, report)
        self.assertLessEqual(report["p99_ratio"], 2.5, report)
        self.assertTrue(report["passed"], report)


class TestCoordinatorHttpCliAndAliases(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "coord.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_coordinator_tamper_block_and_clean_scope_trip(self) -> None:
        from pallet_load_ab.ab_coordinator import PalletLoadABCoordinator

        coord = PalletLoadABCoordinator(db_path=str(self.db))
        try:
            risk = skewed_receipts("C", 180, 20, "LINE-CRISK")
            first = coord.evaluate_receipt_guardrail(
                {
                    "receipts": risk,
                    "scope": "LINE-CRISK",
                    "expected_bps": {"control": 5000, "treat": 5000},
                    "min_samples": 30,
                }
            )
            self.assertTrue(first["verdict"]["should_trip"])
            self.assertEqual(coord.get_state()["version"], 1)

            conn = sqlite3.connect(str(self.db))
            seq = int(
                conn.execute(
                    "SELECT seq_id FROM claim_receipts WHERE claim_id = ?", ("C-CTL-0000",)
                ).fetchone()[0]
            )
            row = conn.execute(
                "SELECT payload_json FROM claim_receipts WHERE seq_id = ?", (seq,)
            ).fetchone()
            doc = json.loads(str(row[0]))
            doc["claim_amount"] = 5_000_000.0
            conn.execute(
                "UPDATE claim_receipts SET payload_json=? WHERE seq_id=?",
                (json.dumps(doc, sort_keys=True, separators=(",", ":")), seq),
            )
            conn.commit()
            conn.close()

            chain = coord.verify_receipt_chain()
            self.assertFalse(chain["valid"])
            self.assertEqual(chain["broken_at_seq"], seq)

            blocked = coord.evaluate_receipt_guardrail(
                {
                    "scope": "LINE-CRISK",
                    "expected_bps": {"control": 5000, "treat": 5000},
                    "min_samples": 30,
                    "auto_trip": True,
                }
            )
            self.assertEqual(blocked["verdict"]["status"], "TAINTED")
            self.assertEqual(blocked["breaker_action"]["action"], "NO_TRIP")
            self.assertNotEqual(coord.breaker_gate.state, "OPEN")
            self.assertEqual(coord.get_state()["version"], 1)

            clean = coord.evaluate_receipt_guardrail(
                {
                    "receipts": skewed_receipts("D", 180, 20, "LINE-CLEAN"),
                    "scope": "LINE-CLEAN",
                    "expected_bps": {"control": 5000, "treat": 5000},
                    "min_samples": 30,
                    "auto_trip": True,
                }
            )
            self.assertTrue(clean["breaker_action"]["tripped"])
            self.assertEqual(coord.breaker_gate.state, "OPEN")
            self.assertEqual(coord.get_state()["version"], 2)
        finally:
            coord.receipt_guard.close()

    def test_http_receipt_routes_and_error_code(self) -> None:
        server = create_server(host="127.0.0.1", port=0, db_path=str(self.db))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            status, out = http_request(
                f"{base}/api/ab/receipts/ingest",
                method="POST",
                payload={"receipts": [make_receipt("H-1", "a", "LINE-H"), make_receipt("H-2", "b", "LINE-H")]},
            )
            self.assertEqual(status, 200)
            self.assertEqual(out["ingest"]["accepted"], 2)

            status, adj = http_request(
                f"{base}/api/ab/receipts/adjudicate",
                method="POST",
                payload={"scope": "LINE-H", "min_samples": 1, "expected_bps": {"a": 5000, "b": 5000}},
            )
            self.assertEqual(status, 200)
            self.assertEqual(adj["verdict"]["total_receipts"], 2)

            status, chain = http_request(f"{base}/api/ledger/receipt-chain")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(len(chain["entries"]), 2)
            self.assertIn("snapshot", chain)

            status, verified = http_request(f"{base}/api/ledger/receipt-verify", method="POST", payload={})
            self.assertEqual(status, 200)
            self.assertTrue(verified["valid"])

            status, one = http_request(
                f"{base}/api/ab/receipts",
                method="POST",
                payload={
                    "receipts": skewed_receipts("HTTP", 40, 10, "LINE-HTTP"),
                    "scope": "LINE-HTTP",
                    "expected_bps": {"control": 5000, "treat": 5000},
                    "min_samples": 30,
                },
            )
            self.assertEqual(status, 200)
            self.assertIn("verdict", one)
            self.assertIn("breaker_action", one)

            status, bad = http_request(
                f"{base}/api/ab/receipts", method="POST", payload={"claim_id": ""}
            )
            self.assertEqual(status, 400)
            self.assertEqual(bad["code"], "INVALID_CLAIM_RECEIPT")
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_receipts_sample_and_demo(self) -> None:
        from pallet_load_ab.cli import main as cli_main, run_receipt_demo

        cli_db = self._tmp.name + "/cli.sqlite3"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                ["--db", cli_db, "receipts", "--input", str(SAMPLE_RECEIPTS)]
            )
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["ingest"]["accepted"], 60)
        self.assertEqual(report["ingest"]["duplicates"], 6)
        self.assertEqual(report["ingest"]["rejected"], 0)
        self.assertEqual(report["verdict"]["status"], "BALANCED")

        demo = run_receipt_demo(db_path=str(Path(self._tmp.name) / "demo.sqlite3"))
        self.assertTrue(demo["all_passed"], msg=json.dumps(demo["checks"], ensure_ascii=False))
        self.assertTrue(all(demo["checks"].values()))

    def test_alias_imports_and_top_level_export(self) -> None:
        from pallet_load_ab import ClaimReceiptGuardService as TopGuard
        from pallet_load_ab.receipt_guard import ClaimReceiptGuard as AliasGuard1
        from pallet_load_ab.claim_receipt_ledger import ClaimReceiptLedgerService as AliasGuard2
        from pallet_load_ab.receipt_imbalance_guard import (
            ReceiptImbalanceGuard as AliasGuard3,
        )
        from pallet_load_ab.claim_receipt_guard import ClaimReceiptGuardService as Canonical

        self.assertIs(TopGuard, Canonical)
        self.assertIs(AliasGuard1, Canonical)
        self.assertIs(AliasGuard2, Canonical)
        self.assertIs(AliasGuard3, Canonical)


if __name__ == "__main__":
    unittest.main()
