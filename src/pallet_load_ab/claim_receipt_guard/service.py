"""Claim-receipt guardrail service: exactly-once receipt intake, evidence-backed
SRM imbalance verdicts, adaptive verification posture, and tamper containment.

Invariants enforced here and covered by ``tests/test_claim_receipt_guard.py``:

1. Every valid first-arriving ``claim_id`` is appended to the SHA-256 chain ledger
   in the same transaction that updates the streaming bucket aggregates, so the
   receipt participates in the very next imbalance determination.
2. Concurrent retransmissions and restart redelivery collapse to one counted claim
   (service lock + ``UNIQUE(claim_id)`` index + durable chain meta).
3. Full chain verification enumerates every tampered sequence; verdicts whose
   evidence intersects those sequences are marked ``TAINTED`` and
   ``trip_allowed=False``, and the breaker application path refuses to trip on them.
4. The :class:`VerificationPolicy` chooses ``CONFIRMED`` / ``PROVISIONAL`` /
   ``SUSPENDED`` from measured pending backlog and age: small backlogs are
   reconciled inline (fast, fully evidenced), bounded backlogs yield provisional
   verdicts (暂发判定), overflow or stale verification suspends credible issuance
   (暂停采信).
5. Hot-path ingestion is O(1) with bounded in-memory state; chain scans stream.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from pallet_load_ab.claim_receipt_guard.contracts import (
    ADMIT_CONFIRM,
    ADMIT_PROVISIONAL,
    ADMIT_SUSPEND,
    ADMIT_SYNC_VERIFY,
    GENESIS_RECEIPT_HASH,
    INGEST_ACCEPTED,
    INGEST_DUPLICATE,
    INGEST_REJECTED,
    MODE_CONFIRMED,
    MODE_PROVISIONAL,
    MODE_SUSPENDED,
    REASON_BACKLOG_OVERFLOW,
    REASON_CLAIM_DUPLICATE,
    REASON_MIN_SAMPLE,
    REASON_NO_RECEIPTS,
    REASON_PENDING_AGE,
    REASON_TAMPERED_EVIDENCE,
    STATUS_BALANCED,
    STATUS_IMBALANCE,
    STATUS_INSUFFICIENT,
    STATUS_SUSPENDED,
    STATUS_TAINTED,
    BatchIngestResult,
    ClaimReceipt,
    ClaimReceipt as Receipt,  # alias for callers preferring the short name
    EvidenceBundle,
    ImbalanceVerdict,
    IngestResult,
    InvalidClaimReceiptError,
    ReceiptChainVerification,
    ReconcileResult,
    VerificationPolicy,
    sequence_ranges,
)
from pallet_load_ab.claim_receipt_guard.store import ClaimDuplicateError, ReceiptStore
from pallet_load_ab.pallet_wal_db import PalletWalDB
from pallet_load_ab.srm_claim_monitor.service import SrmClaimMonitorService
from pallet_load_ab.pallet_req_router.service import normalize_utc_timestamp


def compute_receipt_entry_hash(
    prev_hash: str,
    seq_id: int,
    payload: dict[str, Any],
) -> str:
    """Canonical SHA-256 digest binding chain position, predecessor and receipt payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    material = f"{prev_hash}|{int(seq_id)}|{canonical}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# Mode mapping from policy plan to verdict issuance posture.
_PLAN_TO_MODE = {
    ADMIT_CONFIRM: MODE_CONFIRMED,
    ADMIT_SYNC_VERIFY: MODE_CONFIRMED,
    ADMIT_PROVISIONAL: MODE_PROVISIONAL,
    ADMIT_SUSPEND: MODE_SUSPENDED,
}


class ClaimReceiptGuardService:
    """Guardrail that turns dedicated-line claim receipts into evidenced imbalance verdicts."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy: VerificationPolicy | dict[str, Any] | None = None,
        *,
        db: PalletWalDB | ReceiptStore | None = None,
        ledger_path: str | Path | None = None,
        path: str | Path | None = None,
        verification_policy: VerificationPolicy | dict[str, Any] | None = None,
        srm_monitor: SrmClaimMonitorService | None = None,
        breaker_gate: Any | None = None,
        registry: Any | None = None,
        now_fn: Callable[[], datetime] | None = None,
        clock: Callable[[], float] | None = None,
        config_hash: str = "claim-receipt-guard-v1",
    ) -> None:
        # Flexible positional/keyword construction for different caller conventions.
        if isinstance(db_path, VerificationPolicy) or isinstance(db_path, dict):
            policy = db_path
            db_path = None
        if isinstance(policy, (VerificationPolicy, dict)) and verification_policy is None:
            verification_policy = policy
        if isinstance(db, PalletWalDB):
            db_path = db.db_path
            db = None
        if isinstance(db, ReceiptStore):
            self._store = db
            db = None
        resolved_path = ledger_path or path or db_path
        if not hasattr(self, "_store"):
            self._store = ReceiptStore(resolved_path)

        if verification_policy is None:
            verification_policy = VerificationPolicy()
        self.policy = (
            verification_policy
            if isinstance(verification_policy, VerificationPolicy)
            else VerificationPolicy.from_dict(verification_policy)
        )
        self.srm_monitor = srm_monitor or SrmClaimMonitorService(alpha=self.policy.alpha)
        self.breaker_gate = breaker_gate
        self.registry = registry
        self.config_hash = config_hash
        if now_fn is not None:
            self._now_fn = now_fn
        elif clock is not None:
            # Epoch-seconds clock adapter (useful for age-based policy tests).
            self._now_fn = lambda: datetime.fromtimestamp(clock(), tz=timezone.utc)
        else:
            self._now_fn = lambda: datetime.now(timezone.utc)

        self._lock = threading.RLock()
        self._chain_status: ReceiptChainVerification | None = None
        self._tampered_seqs: frozenset[int] = frozenset()
        # Continue verdict numbering across restart so persisted verdict ids stay unique.
        self._verdict_seq = len(self._store.list_verdicts())

    # ------------------------------------------------------------------ lifecycle

    @property
    def store(self) -> ReceiptStore:
        return self._store

    def close(self) -> None:
        self._store.close()

    def __enter__(self) -> ClaimReceiptGuardService:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ time helpers

    def _now_iso(self) -> str:
        return self._now_fn().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _pending_age_seconds(self, oldest_iso: str | None, now_dt: datetime) -> float | None:
        if not oldest_iso:
            return None
        try:
            oldest_dt = normalize_utc_timestamp(oldest_iso)
        except Exception:
            return None
        return max(0.0, (now_dt.astimezone(timezone.utc) - oldest_dt).total_seconds())

    # ------------------------------------------------------------------ ingestion

    def ingest(self, raw_receipt: Any) -> IngestResult:
        """Validate, dedup and append one receipt; the first valid claim wins."""
        receipt = ClaimReceipt.from_raw(raw_receipt)
        with self._lock:
            existing = self._store.find_claim(receipt.claim_id)
            if existing is not None:
                return self._duplicate_result(receipt.claim_id, existing)

            now_dt = self._now_fn().astimezone(timezone.utc)
            ingested_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            received_iso = receipt.received_at_utc or ingested_iso
            receipt.received_at_utc = received_iso
            receipt.payload["received_at_utc"] = received_iso

            head_seq, head_hash, _total = self._store.get_meta()
            next_seq = head_seq + 1
            entry_hash = compute_receipt_entry_hash(head_hash, next_seq, receipt.payload)

            try:
                row = self._store.insert_receipt(
                    receipt=receipt,
                    payload=receipt.payload,
                    prev_hash=head_hash,
                    entry_hash=entry_hash,
                    received_at_utc=received_iso,
                    ingested_at_utc=ingested_iso,
                )
            except ClaimDuplicateError as dup:
                return self._duplicate_result(receipt.claim_id, dup.existing)

            plan = self._current_plan_locked(now_dt=now_dt)
            return IngestResult(
                status=INGEST_ACCEPTED,
                claim_id=receipt.claim_id,
                seq_id=row["seq_id"],
                entry_hash=row["entry_hash"],
                prev_hash=row["prev_hash"],
                duplicate_of_seq=None,
                message="RECEIPT_ACCEPTED_AND_LEDGERED",
                admission=plan.to_dict(),
            )

    # Aliases for caller conventions.
    ingest_receipt = ingest
    receive_receipt = ingest
    submit_receipt = ingest
    add_receipt = ingest
    record_receipt = ingest
    receive = ingest
    submit = ingest
    add_claim = ingest
    ingest_claim = ingest

    def _duplicate_result(self, claim_id: str, existing: dict[str, Any]) -> IngestResult:
        now_dt = self._now_fn().astimezone(timezone.utc)
        plan = self._current_plan_locked(now_dt=now_dt)
        return IngestResult(
            status=INGEST_DUPLICATE,
            claim_id=claim_id,
            seq_id=int(existing["seq_id"]),
            entry_hash=str(existing["entry_hash"]),
            prev_hash=str(existing["prev_hash"]),
            duplicate_of_seq=int(existing["seq_id"]),
            message=REASON_CLAIM_DUPLICATE,
            admission=plan.to_dict(),
        )

    def ingest_batch(self, receipts: Sequence[Any], *, on_error: str = "collect") -> BatchIngestResult:
        """Ingest many receipts; ``on_error='collect'`` records per-item failures."""
        if not isinstance(receipts, (list, tuple)):
            receipts = list(receipts)
        results: list[IngestResult] = []
        accepted = duplicates = rejected = 0
        for index, raw in enumerate(receipts):
            try:
                result = self.ingest(raw)
            except InvalidClaimReceiptError as exc:
                if on_error == "raise":
                    raise
                claim_id = ""
                if isinstance(raw, dict):
                    claim_id = str(raw.get("claim_id") or raw.get("claim_no") or "")
                results.append(
                    IngestResult(
                        status=INGEST_REJECTED,
                        claim_id=claim_id,
                        seq_id=None,
                        entry_hash="",
                        prev_hash="",
                        duplicate_of_seq=None,
                        message="INVALID_RECEIPT",
                        error=str(exc),
                    )
                )
                rejected += 1
                continue
            results.append(result)
            if result.accepted:
                accepted += 1
            elif result.duplicate:
                duplicates += 1
        return BatchIngestResult(
            total=len(receipts),
            accepted=accepted,
            duplicates=duplicates,
            rejected=rejected,
            results=tuple(results),
        )

    def ingest_document(self, document: Any) -> BatchIngestResult:
        """Accept a list, a ``{"receipts": [...]}`` document, or a single receipt dict."""
        if isinstance(document, list):
            return self.ingest_batch(document)
        if isinstance(document, dict):
            if isinstance(document.get("receipts"), list):
                return self.ingest_batch(document["receipts"])
            if isinstance(document.get("claims"), list):
                return self.ingest_batch(document["claims"])
            if "claim_id" in document or "claim_no" in document:
                result = self.ingest(document)
                return BatchIngestResult(1, 1 if result.accepted else 0, 1 if result.duplicate else 0, 0, (result,))
        raise InvalidClaimReceiptError(
            "receipt document must be a list, {'receipts': [...]}, or a single receipt object"
        )

    # Aliases.
    ingest_receipts = ingest_batch
    ingest_many = ingest_batch
    add_receipts = ingest_batch
    receive_batch = ingest_batch
    ingest_claims = ingest_document

    # ------------------------------------------------------------------ adaptive policy

    def _current_plan_locked(self, now_dt: datetime | None = None) -> Any:
        now_dt = (now_dt or self._now_fn()).astimezone(timezone.utc)
        pending = self._store.pending_count()
        oldest_iso = self._store.oldest_pending_ingested_at()
        age = self._pending_age_seconds(oldest_iso, now_dt)
        chain_valid = self._chain_status.valid if self._chain_status is not None else True
        return self.policy.plan(pending, age, chain_valid=chain_valid)

    def _backlog_plan_locked(self, now_dt: datetime | None = None) -> Any:
        """Posture plan based on backlog/age alone (chain integrity handled separately)."""
        now_dt = (now_dt or self._now_fn()).astimezone(timezone.utc)
        pending = self._store.pending_count()
        oldest_iso = self._store.oldest_pending_ingested_at()
        age = self._pending_age_seconds(oldest_iso, now_dt)
        return self.policy.plan(pending, age, chain_valid=True)

    def admission_snapshot(self) -> dict[str, Any]:
        """Return current backlog metrics and the system's planned posture."""
        with self._lock:
            plan = self._current_plan_locked()
            return {
                "policy": self.policy.to_dict(),
                "pending_count": plan.pending_count,
                "oldest_pending_age_seconds": plan.oldest_pending_age_seconds,
                "total_receipts": self._store.total_count(),
                "chain_valid": self._chain_status.valid if self._chain_status else None,
                "plan": plan.to_dict(),
            }

    def plan_admission(
        self,
        pending_count: int | None = None,
        oldest_pending_age_seconds: float | None = None,
        chain_valid: bool | None = None,
    ) -> dict[str, Any]:
        """Explicitly evaluate the adaptive decision (defaults to live metrics)."""
        with self._lock:
            if pending_count is None:
                pending_count = self._store.pending_count()
            if oldest_pending_age_seconds is None:
                oldest_iso = self._store.oldest_pending_ingested_at()
                oldest_pending_age_seconds = self._pending_age_seconds(
                    oldest_iso, self._now_fn().astimezone(timezone.utc)
                )
            if chain_valid is None:
                chain_valid = self._chain_status.valid if self._chain_status is not None else True
            return self.policy.plan(
                int(pending_count), oldest_pending_age_seconds, chain_valid=chain_valid
            ).to_dict()

    # ------------------------------------------------------------------ verification

    def verify_chain(self, *, propagate: bool = True) -> ReceiptChainVerification:
        """Stream-verify the whole receipt hash chain and enumerate tampered sequences."""
        with self._lock:
            expected_prev = GENESIS_RECEIPT_HASH
            checked = 0
            tampered: list[int] = []
            broken_at: int | None = None
            head_seq = 0
            head_hash = GENESIS_RECEIPT_HASH

            for entry in self._store.iter_entries(batch_size=1000):
                checked += 1
                seq = int(entry["seq_id"])
                head_seq = seq
                head_hash = str(entry["entry_hash"])
                bad_here = False
                if str(entry["prev_hash"]) != expected_prev:
                    tampered.append(seq)
                    bad_here = True
                    if broken_at is None:
                        broken_at = seq
                recomputed = compute_receipt_entry_hash(
                    str(entry["prev_hash"]), seq, entry["payload"]
                )
                if not hmac.compare_digest(recomputed, str(entry["entry_hash"])):
                    if seq not in tampered:
                        tampered.append(seq)
                    bad_here = True
                    if broken_at is None:
                        broken_at = seq
                # Link expectations follow the stored digest so one corrupted row does
                # not produce cascading false positives downstream.
                expected_prev = str(entry["entry_hash"])

            meta_seq, meta_hash, meta_total = self._store.get_meta()
            meta_ok = meta_seq == head_seq and meta_hash == head_hash and meta_total == checked
            if not meta_ok and broken_at is None:
                broken_at = max(meta_seq, head_seq) if max(meta_seq, head_seq) > 0 else None
            if not meta_ok and broken_at is not None and broken_at not in tampered:
                tampered.append(broken_at)

            tampered_tuple = tuple(sorted(set(tampered)))
            valid = not tampered_tuple and meta_ok
            if valid:
                reason = "RECEIPT_CHAIN_VERIFIED"
            elif broken_at is not None:
                reason = f"RECEIPT_CHAIN_TAMPERED at seq={broken_at}"
            else:
                reason = "RECEIPT_CHAIN_META_MISMATCH"

            watermark = self._store.verified_watermark()
            result = ReceiptChainVerification(
                valid=valid,
                checked_entries=checked,
                broken_at_seq=broken_at,
                tampered_seqs=tampered_tuple,
                compromised_ranges=sequence_ranges(tampered_tuple),
                head_seq=head_seq,
                head_hash=head_hash,
                verified_up_to_seq=watermark,
                reason=reason,
            )
            self._chain_status = result
            self._tampered_seqs = frozenset(tampered_tuple)

            affected: tuple[str, ...] = ()
            if not valid and propagate:
                affected = self._propagate_taint_locked(result)
            return ReceiptChainVerification(
                valid=result.valid,
                checked_entries=result.checked_entries,
                broken_at_seq=result.broken_at_seq,
                tampered_seqs=result.tampered_seqs,
                compromised_ranges=result.compromised_ranges,
                head_seq=result.head_seq,
                head_hash=result.head_hash,
                verified_up_to_seq=result.verified_up_to_seq,
                reason=result.reason,
                affected_verdict_ids=affected,
            )

    # Common aliases.
    verify_ledger = verify_chain
    verify_receipt_chain = verify_chain
    reconcile_chain = verify_chain
    check_chain_integrity = verify_chain
    verify = verify_chain
    check_integrity = verify_chain

    def reconcile_pending(
        self,
        *,
        max_batches: int | None = None,
        batch_size: int | None = None,
    ) -> ReconcileResult:
        """Run batch account verification over pending receipts and advance the watermark."""
        with self._lock:
            pending_before = self._store.pending_count()
            chain = self.verify_chain(propagate=True)

            if chain.valid:
                # Drain all pending rows in bounded chunks, marking each batch
                # verified immediately so the next fetch advances the watermark.
                batch_size_eff = batch_size or self.policy.verify_batch_size
                verified_new = 0
                batches = 0
                while True:
                    rows = self._store.fetch_pending_batch(batch_size_eff)
                    if not rows:
                        break
                    chunk_ids = [int(r["seq_id"]) for r in rows]
                    self._store.mark_verified(chunk_ids, self._now_iso())
                    verified_new += len(chunk_ids)
                    batches += 1
                    if max_batches is not None and batches >= max_batches:
                        break
                pending_remaining = self._store.pending_count()
            else:
                # Quarantine exactly the tampered rows; leave the rest pending for review.
                self._store.mark_tampered(list(chain.tampered_seqs))
                verified_new = 0
                pending_remaining = self._store.pending_count()
                # Re-read watermark after marking tampered.
            watermark = self._store.verified_watermark()
            return ReconcileResult(
                verified_new=verified_new,
                pending_remaining=pending_remaining,
                tampered_count=len(chain.tampered_seqs),
                watermark_seq=watermark,
                chain=chain,
            )

    verify_pending = reconcile_pending
    run_verification = reconcile_pending
    drain_verification = reconcile_pending
    reconcile_accounts = reconcile_pending
    reconcile = reconcile_pending

    def _propagate_taint_locked(self, verification: ReceiptChainVerification) -> tuple[str, ...]:
        """Mark every persisted verdict whose evidence references a tampered sequence."""
        bad = set(verification.tampered_seqs)
        affected: list[str] = []
        for doc in self._store.list_verdicts():
            verdict_doc = doc["verdict"]
            evidence_seqs = set(int(s) for s in verdict_doc.get("evidence_seq_ids", ()))
            if evidence_seqs & bad:
                verdict = ImbalanceVerdict.from_dict(verdict_doc)
                verdict.mark_tainted(verification)
                self._store.save_verdict(verdict.to_dict())
                affected.append(verdict.verdict_id)
        return tuple(affected)

    def propagate_taint(self, verification: ReceiptChainVerification | None = None) -> dict[str, Any]:
        """Public taint propagation (re-runs verification if no result is supplied)."""
        with self._lock:
            result = verification or self.verify_chain()
            ids = self._propagate_taint_locked(result) if not result.valid else ()
            return {"tampered_seqs": list(result.tampered_seqs), "affected_verdict_ids": list(ids)}

    # ------------------------------------------------------------------ adjudication

    @staticmethod
    def _resolve_expected_bps(
        explicit: dict[str, int | float] | None,
        policy_bps: dict[str, int] | None,
        observed: dict[str, int],
    ) -> tuple[dict[str, int], str]:
        source = "CALL"
        raw: dict[str, int | float] | None = explicit
        if raw is None:
            raw = policy_bps
            source = "POLICY" if policy_bps else "UNIFORM_FALLBACK"
        if not raw:
            keys = sorted(observed.keys())
            if not keys:
                return {}, "EMPTY"
            # Equal-weight fallback across every observed bucket.
            return {k: 10000 // len(keys) for k in keys}, source
        expected = {str(k): int(round(float(v))) for k, v in raw.items()}
        return expected, source

    def adjudicate(
        self,
        *,
        scope: str = "ALL",
        expected_bps: dict[str, int | float] | None = None,
        alpha: float | None = None,
        min_samples: int | None = None,
        mode: str = "auto",
        now_fn: Callable[[], datetime] | None = None,
    ) -> ImbalanceVerdict:
        """Build the evidence-backed imbalance verdict for a scope and apply the policy posture."""
        if mode not in ("auto", MODE_CONFIRMED, MODE_PROVISIONAL):
            raise InvalidClaimReceiptError(
                f"unknown adjudication mode: {mode!r} (use auto/CONFIRMED/PROVISIONAL)"
            )
        with self._lock:
            now_dt = (now_fn or self._now_fn)().astimezone(timezone.utc)
            pol = self.policy
            eff_alpha = pol.alpha if alpha is None else float(alpha)
            eff_min_samples = pol.min_samples if min_samples is None else int(min_samples)

            scope_key = "ALL" if scope is None else str(scope)
            stat_rows = self._store.bucket_stats_rows(None if scope_key == "ALL" else scope_key)

            # Aggregate per (scope, bucket) rows up to the adjudication scope. For
            # scope=ALL the same bucket appears once per dedicated line; counts must
            # be summed and Welford states merged with Chan's parallel formula rather
            # than overwritten.
            agg: dict[str, dict[str, Any]] = {}
            for row in stat_rows:
                bucket = row["bucket_key"]
                n = int(row["receipt_count"])
                if n <= 0:
                    continue
                slot = agg.setdefault(
                    bucket,
                    {"n": 0, "claims": 0, "amount_sum": 0.0, "mean": 0.0, "m2": 0.0},
                )
                other_mean = float(row["amount_mean"])
                other_m2 = float(row["amount_m2"])
                if slot["n"] == 0:
                    slot["mean"] = other_mean
                    slot["m2"] = other_m2
                else:
                    merged_n = slot["n"] + n
                    delta = other_mean - slot["mean"]
                    slot["m2"] = max(
                        0.0,
                        slot["m2"]
                        + other_m2
                        + delta * delta * (slot["n"] * n / merged_n),
                    )
                    slot["mean"] = slot["mean"] + delta * (n / merged_n)
                slot["n"] += n
                slot["claims"] += int(row["claim_count"])
                slot["amount_sum"] += float(row["amount_sum"])

            observed_counts: dict[str, int] = {b: int(a["n"]) for b, a in agg.items()}
            bucket_stats: dict[str, dict[str, Any]] = {}
            total_claims = 0
            for bucket, a in agg.items():
                n = int(a["n"])
                claim_count = int(a["claims"])
                total_claims += claim_count
                bucket_stats[bucket] = {
                    "receipt_count": n,
                    "claim_count": claim_count,
                    "claim_rate": round(claim_count / n, 8) if n else 0.0,
                    "amount_sum": round(float(a["amount_sum"]), 6),
                    "amount_mean": round(float(a["mean"]), 8),
                    "amount_variance_m2": round(float(a["m2"]), 10),
                }
            total_receipts = sum(observed_counts.values())
            overall_claim_rate = total_claims / total_receipts if total_receipts else 0.0

            expected_bps_resolved, expected_source = self._resolve_expected_bps(
                expected_bps, pol.expected_bps, observed_counts
            )

            evidence_seqs = tuple(self._store.evidence_seq_ids(
                None if scope_key == "ALL" else scope_key
            ))
            claim_id_count = self._store.distinct_claim_ids(
                None if scope_key == "ALL" else scope_key
            )

            # Adaptive posture decision (and optional inline reconciliation).
            # Issuance posture is driven by verification backlog/age only; known chain
            # tampering is enforced per-verdict via exact evidence-sequence intersection
            # below, so unaffected scopes keep issuing actionable determinations.
            plan = self._current_plan_locked(now_dt=now_dt)
            posture_plan = self._backlog_plan_locked(now_dt)
            reconciled: ReconcileResult | None = None
            if mode == "auto":
                if posture_plan.mode == ADMIT_SYNC_VERIFY:
                    reconciled = self.reconcile_pending()
                    plan = self._current_plan_locked(now_dt=now_dt)
                    posture_plan = self._backlog_plan_locked(now_dt)
                resolved_mode = _PLAN_TO_MODE[posture_plan.mode]
            elif mode == MODE_CONFIRMED:
                reconciled = self.reconcile_pending()
                plan = self._current_plan_locked(now_dt=now_dt)
                posture_plan = self._backlog_plan_locked(now_dt)
                resolved_mode = MODE_CONFIRMED
            else:
                resolved_mode = MODE_PROVISIONAL

            # Statistical determination.
            srm_result = None
            reason_codes: list[str] = []
            is_imbalance = False
            if total_receipts == 0:
                status = STATUS_INSUFFICIENT
                reason_codes.append(REASON_NO_RECEIPTS)
            elif total_receipts < eff_min_samples:
                status = STATUS_INSUFFICIENT
                reason_codes.append(REASON_MIN_SAMPLE)
            elif len(expected_bps_resolved) < 2:
                # A single attribution bucket has no ratio to test; record it as
                # balanced-but-univariate instead of letting the chi-square engine raise.
                status = STATUS_BALANCED
                reason_codes.append("SINGLE_BUCKET_NO_SRM")
            else:
                srm_result = self.srm_monitor.check_srm(
                    expected_bps_resolved, observed_counts, alpha=eff_alpha
                )
                is_imbalance = bool(srm_result.is_srm)
                status = STATUS_IMBALANCE if is_imbalance else STATUS_BALANCED
                if is_imbalance:
                    reason_codes.append("SRM_IMBALANCE")

            # Tamper containment: exact sequence intersection with verified bad rows.
            bad_seqs = set(self._tampered_seqs)
            tainted = bool(set(evidence_seqs) & bad_seqs)
            if tainted:
                status = STATUS_TAINTED
                if REASON_TAMPERED_EVIDENCE not in reason_codes:
                    reason_codes.append(REASON_TAMPERED_EVIDENCE)

            # Suspended posture withholds credible issuance.
            if resolved_mode == MODE_SUSPENDED and not tainted:
                status = STATUS_SUSPENDED
                reason_codes.append(posture_plan.reason or REASON_BACKLOG_OVERFLOW)

            trip_recommended = bool(pol.trip_on_srm and is_imbalance and total_receipts >= eff_min_samples)
            if tainted:
                trip_allowed = False
            elif resolved_mode == MODE_SUSPENDED:
                trip_allowed = False
            elif resolved_mode == MODE_PROVISIONAL:
                trip_allowed = bool(pol.provisional_trip_allowed)
            else:
                trip_allowed = True

            # Evidence bundle anchored to the hash chain head and boundary entries.
            head_seq, head_hash, _ = self._store.get_meta()
            seq_min = evidence_seqs[0] if evidence_seqs else None
            seq_max = evidence_seqs[-1] if evidence_seqs else None
            first_hash = (
                str(self._store.get_entry(seq_min)["entry_hash"]) if seq_min is not None else GENESIS_RECEIPT_HASH
            )
            last_hash = (
                str(self._store.get_entry(seq_max)["entry_hash"]) if seq_max is not None else GENESIS_RECEIPT_HASH
            )
            fingerprint_material = json.dumps(
                {
                    "scope": scope_key,
                    "observed": observed_counts,
                    "expected_bps": expected_bps_resolved,
                    "alpha": eff_alpha,
                    "expected_source": expected_source,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            fingerprint = hashlib.sha256(fingerprint_material.encode("utf-8")).hexdigest()[:16]
            # Evidence validity is scoped to this verdict's own sequences: a tampered
            # row elsewhere in the global chain does not invalidate a disjoint scope.
            evidence = EvidenceBundle(
                scope_key=scope_key,
                seq_min=seq_min,
                seq_max=seq_max,
                receipt_count=total_receipts,
                claim_id_count=claim_id_count,
                chain_head_seq=head_seq,
                chain_head_hash=head_hash,
                entry_hash_first=first_hash,
                entry_hash_last=last_hash,
                verified_up_to_seq=self._store.verified_watermark(),
                chain_valid=not tainted,
                tampered_seqs=tuple(sorted(bad_seqs)),
                stats_fingerprint=fingerprint,
                srm_chi2=None if srm_result is None else srm_result.chi2_statistic,
                srm_p_value=None if srm_result is None else srm_result.p_value,
            )

            self._verdict_seq += 1
            verdict_id = f"VRD-{self._verdict_seq:06d}-{head_hash[:8]}"
            verdict = ImbalanceVerdict(
                verdict_id=verdict_id,
                created_at_utc=now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                scope_key=scope_key,
                mode=resolved_mode,
                status=status,
                is_imbalance=is_imbalance,
                tainted=tainted,
                trip_allowed=trip_allowed,
                trip_recommended=trip_recommended,
                reason_codes=tuple(reason_codes),
                total_receipts=total_receipts,
                observed_counts=dict(observed_counts),
                expected_bps=dict(expected_bps_resolved),
                bucket_stats=bucket_stats,
                overall_claim_rate=overall_claim_rate,
                evidence=evidence,
                evidence_seq_ids=evidence_seqs,
                srm_result=srm_result,
                admission={**posture_plan.to_dict(), "global_plan": plan.to_dict()},
                policy=pol.to_dict(),
                chain_verification=(
                    self._chain_status.to_dict() if self._chain_status is not None else None
                ),
            )
            self._store.save_verdict(verdict.to_dict())
            return verdict

    # Common aliases.
    evaluate = adjudicate
    assess_imbalance = adjudicate
    check_imbalance = adjudicate
    issue_verdict = adjudicate
    determine_imbalance = adjudicate
    judge = adjudicate
    issue_imbalance_verdict = adjudicate
    adjudicate_receipts = adjudicate
    evaluate_receipts = adjudicate

    def list_verdicts(self) -> list[ImbalanceVerdict]:
        with self._lock:
            return [ImbalanceVerdict.from_dict(doc["verdict"]) for doc in self._store.list_verdicts()]

    def get_verdict(self, verdict_id: str) -> ImbalanceVerdict | None:
        with self._lock:
            doc = self._store.get_verdict_doc(verdict_id)
            return ImbalanceVerdict.from_dict(doc) if doc else None

    def latest_verdict(self, scope: str = "ALL") -> ImbalanceVerdict | None:
        verdicts = self.list_verdicts()
        scoped = [v for v in verdicts if scope in ("ALL", None) or v.scope_key == scope]
        return scoped[-1] if scoped else None

    # ------------------------------------------------------------------ breaker wiring

    def apply_to_breaker(
        self,
        verdict: ImbalanceVerdict | None = None,
        *,
        breaker_gate: Any | None = None,
        registry: Any | None = None,
        config_hash: str | None = None,
        auto_trip: bool = False,
        expected_version: int | None = None,
        observed_claim_rate: float | None = None,
        observed_crush_rate: float = 0.0,
        claim_z_score: float = 0.0,
        reason_prefix: str = "claim-receipt-imbalance",
    ) -> dict[str, Any]:
        """Gate the existing damage breaker on verdict evidence integrity.

        A tainted / suspended / provisional-without-permission verdict can never trip
        the breaker through this path; the block is reported explicitly and the
        breaker state is left untouched. The receipt-stream SRM signal is passed as
        ``is_srm``; the physical claim/crush rates remain caller-supplied because a
        claim receipt is a claim event, not a rate observation.
        """
        with self._lock:
            if verdict is None:
                verdict = self.adjudicate()
            gate = breaker_gate or self.breaker_gate
            reg = registry or self.registry
            cfg_hash = config_hash or self.config_hash

            if not verdict.should_trip:
                block_reason = (
                    REASON_TAMPERED_EVIDENCE
                    if verdict.tainted
                    else (
                        REASON_BACKLOG_OVERFLOW
                        if verdict.mode == MODE_SUSPENDED
                        else (
                            "PROVISIONAL_VERDICT_NOT_ACTIONABLE"
                            if verdict.mode == MODE_PROVISIONAL
                            else "IMBALANCE_CRITERIA_NOT_MET"
                        )
                    )
                )
                return {
                    "action": "NO_TRIP",
                    "tripped": False,
                    "blocked": not verdict.trip_allowed or not verdict.trip_recommended,
                    "block_reason": block_reason,
                    "verdict_id": verdict.verdict_id,
                    "verdict_status": verdict.status,
                    "verdict_mode": verdict.mode,
                    "breaker_decision": None,
                    "trip_receipt": None,
                }

            breaker_decision = None
            if gate is not None:
                breaker_decision = gate.evaluate_guardrail(
                    config_hash=cfg_hash,
                    observed_claim_rate=0.0 if observed_claim_rate is None else float(observed_claim_rate),
                    observed_crush_rate=float(observed_crush_rate),
                    claim_z_score=float(claim_z_score),
                    is_srm=verdict.is_imbalance,
                    apply_transition=True,
                )

            trip_receipt = None
            if auto_trip and reg is not None and expected_version is not None:
                trip_receipt = reg.trip_and_isolate(
                    expected_version=int(expected_version),
                    reason=f"{reason_prefix}:{','.join(verdict.reason_codes)}",
                    metrics=verdict.to_dict(),
                ).to_dict()

            return {
                "action": "TRIP" if (breaker_decision is None or breaker_decision.should_trip or auto_trip) else "EVALUATED",
                "tripped": bool(trip_receipt is not None or (breaker_decision is not None and breaker_decision.should_trip)),
                "blocked": False,
                "block_reason": None,
                "verdict_id": verdict.verdict_id,
                "verdict_status": verdict.status,
                "verdict_mode": verdict.mode,
                "breaker_decision": None if breaker_decision is None else breaker_decision.to_dict(),
                "trip_receipt": trip_receipt,
            }

    # ------------------------------------------------------------------ one-shot facade

    def run_guardrail(
        self,
        document: Any,
        *,
        scope: str = "ALL",
        expected_bps: dict[str, int | float] | None = None,
        alpha: float | None = None,
        min_samples: int | None = None,
        mode: str = "auto",
        verify_first: bool = False,
        reconcile: bool = False,
        auto_trip: bool = False,
        expected_version: int | None = None,
        observed_claim_rate: float | None = None,
        observed_crush_rate: float = 0.0,
        claim_z_score: float = 0.0,
        breaker_gate: Any | None = None,
        registry: Any | None = None,
    ) -> dict[str, Any]:
        """Ingest a receipt document, verify optionally, adjudicate and gate the breaker."""
        batch = self.ingest_document(document)
        chain = None
        reconcile_out = None
        if verify_first:
            chain = self.verify_chain().to_dict()
        if reconcile:
            reconcile_out = self.reconcile_pending().to_dict()
        verdict = self.adjudicate(
            scope=scope,
            expected_bps=expected_bps,
            alpha=alpha,
            min_samples=min_samples,
            mode=mode,
        )
        breaker_out = self.apply_to_breaker(
            verdict,
            breaker_gate=breaker_gate,
            registry=registry,
            auto_trip=auto_trip,
            expected_version=expected_version,
            observed_claim_rate=observed_claim_rate,
            observed_crush_rate=observed_crush_rate,
            claim_z_score=claim_z_score,
        )
        return {
            "ingest": batch.to_dict(),
            "chain": chain,
            "reconcile": reconcile_out,
            "verdict": verdict.to_dict(),
            "breaker_action": breaker_out,
            "admission": self.admission_snapshot(),
        }

    # ------------------------------------------------------------------ diagnostics

    def list_receipt_entries(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Return chain entries as dicts (optionally the newest ``limit`` rows)."""
        with self._lock:
            entries = list(self._store.iter_entries(batch_size=1000))
            if limit is not None and int(limit) > 0:
                return entries[-int(limit):]
            return entries

    def last_chain_verification(self) -> dict[str, Any] | None:
        with self._lock:
            return None if self._chain_status is None else self._chain_status.to_dict()

    def stats_snapshot(self) -> dict[str, Any]:
        """Compact O(buckets) operational snapshot (never loads the ledger)."""
        with self._lock:
            return {
                "total_receipts": self._store.total_count(),
                "distinct_claims": self._store.distinct_claim_ids(),
                "pending_count": self._store.pending_count(),
                "watermark_seq": self._store.verified_watermark(),
                "chain_head": {
                    "seq": self._store.get_meta()[0],
                    "hash": self._store.get_meta()[1],
                },
                "chain_valid": self._chain_status.valid if self._chain_status is not None else None,
                "tampered_seqs": list(self._tampered_seqs),
                "bucket_stats": self._store.bucket_stats_rows(),
                "verdict_count": len(self._store.list_verdicts()),
                "policy": self.policy.to_dict(),
            }


# Convenience aliases for callers that prefer a ``Guard`` / ``Ledger`` naming.
ClaimReceiptGuard = ClaimReceiptGuardService
ReceiptGuardService = ClaimReceiptGuardService
ReceiptGuard = ClaimReceiptGuardService
ReceiptImbalanceGuardService = ClaimReceiptGuardService
ReceiptImbalanceGuard = ClaimReceiptGuardService
ClaimReceiptLedgerService = ClaimReceiptGuardService
ClaimReceiptLedger = ClaimReceiptGuardService
ReceiptChainLedgerService = ClaimReceiptGuardService
ClaimReceiptReconciler = ClaimReceiptGuardService
