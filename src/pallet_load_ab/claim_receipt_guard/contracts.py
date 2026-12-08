"""Contracts for dedicated-line claim-receipt driven evidence-backed imbalance verdicts.

The subsystem turns inbound ``专线理赔回执`` (dedicated-line claim receipts) into
cryptographically evidenced SRM imbalance verdicts with exactly-once ingestion,
adaptive verification posture (confirmed / provisional / suspended), and
tamper containment that prevents tainted verdicts from tripping the breaker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from pallet_load_ab.srm_claim_monitor.contracts import SrmTestResult

GENESIS_RECEIPT_HASH = "0" * 64

# Ingestion outcomes.
INGEST_ACCEPTED = "ACCEPTED"
INGEST_DUPLICATE = "DUPLICATE"
INGEST_REJECTED = "REJECTED"

# Verification lifecycle of a single ledger row.
VERIFY_PENDING = "PENDING"
VERIFY_VERIFIED = "VERIFIED"
VERIFY_TAMPERED = "TAMPERED"

# Verdict issuance posture decided by the adaptive verification policy.
MODE_CONFIRMED = "CONFIRMED"
MODE_PROVISIONAL = "PROVISIONAL"
MODE_SUSPENDED = "SUSPENDED"

# Verdict business status.
STATUS_BALANCED = "BALANCED"
STATUS_IMBALANCE = "IMBALANCE"
STATUS_INSUFFICIENT = "INSUFFICIENT_SAMPLE"
STATUS_TAINTED = "TAINTED"
STATUS_SUSPENDED = "SUSPENDED"

# Admission / verification plan modes.
ADMIT_CONFIRM = "CONFIRM"
ADMIT_SYNC_VERIFY = "SYNC_VERIFY"
ADMIT_PROVISIONAL = "PROVISIONAL"
ADMIT_SUSPEND = "SUSPEND"

# Reason codes.
REASON_RECEIPT_ACCEPTED = "RECEIPT_ACCEPTED"
REASON_CLAIM_DUPLICATE = "CLAIM_ALREADY_INGESTED_EXACT_ONCE"
REASON_SRM_IMBALANCE = "SRM_IMBALANCE"
REASON_MIN_SAMPLE = "MIN_SAMPLE_NOT_MET"
REASON_NO_RECEIPTS = "NO_RECEIPTS"
REASON_TAMPERED_EVIDENCE = "TAMPERED_EVIDENCE"
REASON_CHAIN_TAMPERED = "CHAIN_TAMPER_QUARANTINE"
REASON_BACKLOG_OVERFLOW = "VERIFICATION_BACKLOG_OVERFLOW"
REASON_PENDING_AGE = "PENDING_AGE_EXCEEDED"
REASON_SYNC_BUDGET = "WITHIN_SYNC_VERIFY_BUDGET"
REASON_PROVISIONAL_BUDGET = "BACKLOG_WITHIN_PROVISIONAL_BUDGET"
REASON_NO_PENDING = "NO_PENDING_VERIFICATION"


class InvalidClaimReceiptError(ValueError):
    """Raised when a claim receipt payload is malformed or violates the contract."""

    code = "INVALID_CLAIM_RECEIPT"

    def __init__(self, message: str, *, claim_id: str | None = None) -> None:
        self.claim_id = claim_id
        super().__init__(message)


def to_iso_z(value: Any) -> str:
    """Normalize an ISO-8601 timestamp (``Z`` / offset / date-only) to UTC second precision."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value).strip()
    if not text:
        return ""
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise InvalidClaimReceiptError(f"malformed ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Canonical field -> accepted input aliases (English + Chinese domain vocabulary).
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "claim_id": (
        "claim_id", "claim_no", "claim_number", "claim_code", "claim_ref",
        "claimId", "claimID", "理赔单号", "理赔编号", "理赔号",
    ),
    "receipt_id": (
        "receipt_id", "receipt_no", "receipt_number", "receipt_code", "voucher_id",
        "receiptId", "回执单号", "回执编号", "凭证号",
    ),
    "scope_key": (
        "scope_key", "scope", "scope_id", "line_id", "line_code", "line",
        "route_id", "route_code", "route", "special_line", "专线", "专线编码", "线路",
    ),
    "bucket_key": (
        "bucket_key", "bucket", "bucket_id", "variant_id", "variant", "variant_code",
        "arm", "group", "treatment", "experiment_variant", "分流桶", "桶", "变体", "实验组",
    ),
    "experiment_id": ("experiment_id", "exp_id", "experiment", "expId", "实验", "实验ID"),
    "layer_id": ("layer_id", "layer", "layerId", "实验层", "层"),
    "is_claim": (
        "is_claim", "claimed", "is_claimed", "claim_flag", "has_claim", "isClaim",
        "是否理赔", "理赔标记",
    ),
    "claim_amount": (
        "claim_amount", "amount", "claim_amount_cny", "amount_cny", "payout",
        "claim_amt", "理赔金额", "金额",
    ),
    "occurred_at_utc": (
        "occurred_at_utc", "occurred_at", "claim_time", "event_ts", "claim_ts",
        "occurredAt", "理赔发生时间", "出险时间",
    ),
    "received_at_utc": (
        "received_at_utc", "received_at", "receive_ts", "receipt_ts", "delivered_at",
        "receivedAt", "回执时间", "送达时间",
    ),
    "source": ("source", "channel", "provider", "source_system", "upstream", "来源", "渠道"),
}

_ALIAS_TO_CANONICAL: dict[str, str] = {
    alias: canonical for canonical, aliases in _FIELD_ALIASES.items() for alias in aliases
}


def _pick(raw: dict[str, Any], canonical: str) -> Any:
    for name in _FIELD_ALIASES[canonical]:
        if name in raw and raw[name] is not None:
            return raw[name]
    return None


def _coerce_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y", "t", "是", "已理赔", "理赔"}:
        return True
    if text in {"false", "0", "no", "n", "f", "否", "未理赔"}:
        return False
    return bool(value)


def _coerce_amount(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool):
        return float(value)
    try:
        amount = float(value)
    except (TypeError, ValueError) as exc:
        raise InvalidClaimReceiptError(f"claim_amount must be numeric, got {value!r}") from exc
    if amount != amount or amount in (float("inf"), float("-inf")):
        raise InvalidClaimReceiptError("claim_amount must be finite")
    if amount < 0.0:
        raise InvalidClaimReceiptError(f"claim_amount must be >= 0, got {amount}")
    return amount


@dataclass
class ClaimReceipt:
    """Normalized dedicated-line claim receipt — the idempotency unit is ``claim_id``."""

    claim_id: str
    scope_key: str = "ALL"
    bucket_key: str = "UNATTRIBUTED"
    receipt_id: str = ""
    experiment_id: str = ""
    layer_id: str = ""
    is_claim: bool = True
    claim_amount: float = 0.0
    occurred_at_utc: str = ""
    received_at_utc: str = ""
    source: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: Any) -> ClaimReceipt:
        """Validate and normalize a raw receipt dict, preserving every unknown field."""
        if not isinstance(raw, dict):
            raise InvalidClaimReceiptError("claim receipt must be a JSON object")

        claim_raw = _pick(raw, "claim_id")
        if claim_raw is None or not str(claim_raw).strip():
            raise InvalidClaimReceiptError("claim_id is required and must be non-empty")
        claim_id = str(claim_raw).strip()

        scope_raw = _pick(raw, "scope_key")
        scope_key = str(scope_raw).strip() if scope_raw is not None and str(scope_raw).strip() else "ALL"
        bucket_raw = _pick(raw, "bucket_key")
        bucket_key = (
            str(bucket_raw).strip()
            if bucket_raw is not None and str(bucket_raw).strip()
            else "UNATTRIBUTED"
        )

        receipt_id = _as_str(_pick(raw, "receipt_id"))
        experiment_id = _as_str(_pick(raw, "experiment_id"))
        layer_id = _as_str(_pick(raw, "layer_id"))
        source = _as_str(_pick(raw, "source"))
        is_claim = _coerce_bool(_pick(raw, "is_claim"), default=True)
        claim_amount = _coerce_amount(_pick(raw, "claim_amount"))
        occurred_at = to_iso_z(_pick(raw, "occurred_at_utc"))
        received_at = to_iso_z(_pick(raw, "received_at_utc"))

        # Canonical hash-bound payload: known fields under stable names plus all
        # unrecognized source fields preserved verbatim so any tampering is detected.
        payload: dict[str, Any] = {
            "claim_id": claim_id,
            "receipt_id": receipt_id,
            "scope_key": scope_key,
            "bucket_key": bucket_key,
            "experiment_id": experiment_id,
            "layer_id": layer_id,
            "is_claim": is_claim,
            "claim_amount": claim_amount,
            "occurred_at_utc": occurred_at,
            "received_at_utc": received_at,
            "source": source,
        }
        consumed = set(_ALIAS_TO_CANONICAL.keys()) | set(_FIELD_ALIASES.keys())
        for key, value in raw.items():
            if key not in consumed and key not in payload:
                payload[key] = value

        return cls(
            claim_id=claim_id,
            scope_key=scope_key,
            bucket_key=bucket_key,
            receipt_id=receipt_id,
            experiment_id=experiment_id,
            layer_id=layer_id,
            is_claim=is_claim,
            claim_amount=claim_amount,
            occurred_at_utc=occurred_at,
            received_at_utc=received_at,
            source=source,
            payload=payload,
        )

    def with_ingested_time(self, ingested_iso: str) -> ClaimReceipt:
        """Return a copy whose canonical payload carries the service receive timestamp."""
        payload = dict(self.payload)
        if not payload.get("received_at_utc"):
            payload["received_at_utc"] = ingested_iso
            object.__setattr__(self, "received_at_utc", ingested_iso)
        object.__setattr__(self, "payload", payload)
        return self

    def to_dict(self) -> dict[str, Any]:
        return dict(self.payload)


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


@dataclass(frozen=True)
class ReceiptLedgerEntry:
    """Single SHA-256 hash-chained claim receipt record."""

    seq_id: int
    claim_id: str
    scope_key: str
    bucket_key: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    received_at_utc: str
    ingested_at_utc: str
    verify_state: str = VERIFY_PENDING

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_id": self.seq_id,
            "claim_id": self.claim_id,
            "scope_key": self.scope_key,
            "bucket_key": self.bucket_key,
            "payload": self.payload,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "received_at_utc": self.received_at_utc,
            "ingested_at_utc": self.ingested_at_utc,
            "verify_state": self.verify_state,
        }


def sequence_ranges(seqs: Any) -> tuple[tuple[int, int], ...]:
    """Collapse sorted sequence ids into inclusive contiguous ranges."""
    ordered = sorted(int(s) for s in seqs)
    if not ordered:
        return ()
    ranges: list[tuple[int, int]] = []
    start = prev = ordered[0]
    for seq in ordered[1:]:
        if seq == prev + 1:
            prev = seq
            continue
        ranges.append((start, prev))
        start = prev = seq
    ranges.append((start, prev))
    return tuple(ranges)


@dataclass(frozen=True)
class ReceiptChainVerification:
    """Result of streaming hash-chain / linkage / meta verification."""

    valid: bool
    checked_entries: int
    broken_at_seq: int | None
    tampered_seqs: tuple[int, ...]
    compromised_ranges: tuple[tuple[int, int], ...]
    head_seq: int
    head_hash: str
    verified_up_to_seq: int
    reason: str
    affected_verdict_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "checked_entries": self.checked_entries,
            "broken_at_seq": self.broken_at_seq,
            "tampered_seqs": list(self.tampered_seqs),
            "compromised_ranges": [list(r) for r in self.compromised_ranges],
            "head_seq": self.head_seq,
            "head_hash": self.head_hash,
            "verified_up_to_seq": self.verified_up_to_seq,
            "reason": self.reason,
            "affected_verdict_ids": list(self.affected_verdict_ids),
        }


@dataclass(frozen=True)
class AdmissionPlan:
    """System decision on verification posture for the current backlog."""

    mode: str
    action: str
    reason: str
    pending_count: int
    oldest_pending_age_seconds: float | None
    sync_verify: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "action": self.action,
            "reason": self.reason,
            "pending_count": self.pending_count,
            "oldest_pending_age_seconds": (
                round(self.oldest_pending_age_seconds, 3)
                if self.oldest_pending_age_seconds is not None
                else None
            ),
            "sync_verify": self.sync_verify,
        }


@dataclass(frozen=True)
class VerificationPolicy:
    """Adaptive verification policy: trade per-record verification cost against review scope.

    The system chooses one of four postures from measured backlog (pending rows and
    oldest pending age) and known chain integrity:

    * ``CONFIRM``      — nothing pending; the watermark is current.
    * ``SYNC_VERIFY``  — small backlog within ``sync_confirm_limit``; reconcile inline
                         and emit a fully evidenced ``CONFIRMED`` verdict.
    * ``PROVISIONAL``  — larger but bounded backlog; emit a ``PROVISIONAL`` verdict now
                         (暂发判定) while batch reconciliation catches up.
    * ``SUSPEND``      — backlog/age beyond the risk budget or chain tampering; pause
                         credible verdict issuance (暂停采信) and quarantine.
    """

    alpha: float = 0.001
    min_samples: int = 30
    sync_confirm_limit: int = 2000
    provisional_limit: int = 20000
    max_pending_age_seconds: float = 300.0
    verify_batch_size: int = 256
    trip_on_srm: bool = True
    provisional_trip_allowed: bool = False
    expected_bps: dict[str, int] | None = None

    def __post_init__(self) -> None:
        if not (0.0 < float(self.alpha) < 1.0):
            raise InvalidClaimReceiptError("alpha must be in (0, 1)")
        if int(self.min_samples) < 1:
            raise InvalidClaimReceiptError("min_samples must be >= 1")
        if int(self.sync_confirm_limit) < 0:
            raise InvalidClaimReceiptError("sync_confirm_limit must be >= 0")
        if int(self.provisional_limit) < 0:
            raise InvalidClaimReceiptError("provisional_limit must be >= 0")
        if float(self.max_pending_age_seconds) <= 0:
            raise InvalidClaimReceiptError("max_pending_age_seconds must be > 0")
        if int(self.verify_batch_size) < 1:
            raise InvalidClaimReceiptError("verify_batch_size must be >= 1")

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> VerificationPolicy:
        raw = raw or {}
        return cls(
            alpha=float(raw.get("alpha", 0.001)),
            min_samples=int(raw.get("min_samples", 30)),
            sync_confirm_limit=int(raw.get("sync_confirm_limit", 2000)),
            provisional_limit=int(raw.get("provisional_limit", 20000)),
            max_pending_age_seconds=float(raw.get("max_pending_age_seconds", 300.0)),
            verify_batch_size=int(raw.get("verify_batch_size", 256)),
            trip_on_srm=bool(raw.get("trip_on_srm", True)),
            provisional_trip_allowed=bool(raw.get("provisional_trip_allowed", False)),
            expected_bps=raw.get("expected_bps"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha,
            "min_samples": self.min_samples,
            "sync_confirm_limit": self.sync_confirm_limit,
            "provisional_limit": self.provisional_limit,
            "max_pending_age_seconds": self.max_pending_age_seconds,
            "verify_batch_size": self.verify_batch_size,
            "trip_on_srm": self.trip_on_srm,
            "provisional_trip_allowed": self.provisional_trip_allowed,
            "expected_bps": dict(self.expected_bps) if self.expected_bps else None,
        }

    def plan(
        self,
        pending_count: int,
        oldest_pending_age_seconds: float | None = None,
        chain_valid: bool = True,
    ) -> AdmissionPlan:
        """Decide the verification/issuance posture from current backlog metrics."""
        pending = int(pending_count)
        age = oldest_pending_age_seconds

        if not chain_valid:
            return AdmissionPlan(
                mode=ADMIT_SUSPEND,
                action="QUARANTINE",
                reason=REASON_CHAIN_TAMPERED,
                pending_count=pending,
                oldest_pending_age_seconds=age,
            )
        if pending <= 0:
            return AdmissionPlan(
                mode=ADMIT_CONFIRM,
                action="ISSUE_CONFIRMED",
                reason=REASON_NO_PENDING,
                pending_count=0,
                oldest_pending_age_seconds=age,
            )
        if age is not None and age > float(self.max_pending_age_seconds):
            return AdmissionPlan(
                mode=ADMIT_SUSPEND,
                action="SUSPEND_CREDENCE",
                reason=REASON_PENDING_AGE,
                pending_count=pending,
                oldest_pending_age_seconds=age,
            )
        if pending <= int(self.sync_confirm_limit):
            return AdmissionPlan(
                mode=ADMIT_SYNC_VERIFY,
                action="RECONCILE_INLINE_THEN_CONFIRM",
                reason=REASON_SYNC_BUDGET,
                pending_count=pending,
                oldest_pending_age_seconds=age,
                sync_verify=True,
            )
        if pending <= int(self.provisional_limit):
            return AdmissionPlan(
                mode=ADMIT_PROVISIONAL,
                action="ISSUE_PROVISIONAL",
                reason=REASON_PROVISIONAL_BUDGET,
                pending_count=pending,
                oldest_pending_age_seconds=age,
            )
        return AdmissionPlan(
            mode=ADMIT_SUSPEND,
            action="SUSPEND_CREDENCE",
            reason=REASON_BACKLOG_OVERFLOW,
            pending_count=pending,
            oldest_pending_age_seconds=age,
        )


@dataclass(frozen=True)
class EvidenceBundle:
    """Cryptographic evidence anchors backing an imbalance verdict."""

    scope_key: str
    seq_min: int | None
    seq_max: int | None
    receipt_count: int
    claim_id_count: int
    chain_head_seq: int
    chain_head_hash: str
    entry_hash_first: str
    entry_hash_last: str
    verified_up_to_seq: int
    chain_valid: bool
    tampered_seqs: tuple[int, ...]
    stats_fingerprint: str
    srm_chi2: float | None = None
    srm_p_value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_key": self.scope_key,
            "seq_min": self.seq_min,
            "seq_max": self.seq_max,
            "receipt_count": self.receipt_count,
            "claim_id_count": self.claim_id_count,
            "chain_head_seq": self.chain_head_seq,
            "chain_head_hash": self.chain_head_hash,
            "entry_hash_first": self.entry_hash_first,
            "entry_hash_last": self.entry_hash_last,
            "verified_up_to_seq": self.verified_up_to_seq,
            "chain_valid": self.chain_valid,
            "tampered_seqs": list(self.tampered_seqs),
            "stats_fingerprint": self.stats_fingerprint,
            "srm_chi2": None if self.srm_chi2 is None else round(self.srm_chi2, 6),
            "srm_p_value": None if self.srm_p_value is None else round(self.srm_p_value, 10),
        }


@dataclass
class ImbalanceVerdict:
    """Evidence-backed imbalance determination with breaker-action gating."""

    verdict_id: str
    created_at_utc: str
    scope_key: str
    mode: str
    status: str
    is_imbalance: bool
    tainted: bool
    trip_allowed: bool
    trip_recommended: bool
    reason_codes: tuple[str, ...]
    total_receipts: int
    observed_counts: dict[str, int]
    expected_bps: dict[str, int]
    bucket_stats: dict[str, dict[str, Any]]
    overall_claim_rate: float
    evidence: EvidenceBundle
    evidence_seq_ids: tuple[int, ...] = ()
    srm_result: SrmTestResult | None = None
    admission: dict[str, Any] = field(default_factory=dict)
    policy: dict[str, Any] = field(default_factory=dict)
    chain_verification: dict[str, Any] | None = None

    @property
    def should_trip(self) -> bool:
        """True only when the math recommends a trip AND evidence integrity permits it."""
        return bool(self.trip_allowed and self.trip_recommended)

    @property
    def is_actionable(self) -> bool:
        return self.mode == MODE_CONFIRMED and not self.tainted

    def mark_tainted(self, verification: ReceiptChainVerification) -> None:
        """Quarantine this verdict because its evidence intersects tampered sequences."""
        self.tainted = True
        self.trip_allowed = False
        self.status = STATUS_TAINTED
        codes = list(self.reason_codes)
        if REASON_TAMPERED_EVIDENCE not in codes:
            codes.append(REASON_TAMPERED_EVIDENCE)
        self.reason_codes = tuple(codes)
        self.chain_verification = verification.to_dict()

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict_id": self.verdict_id,
            "created_at_utc": self.created_at_utc,
            "scope_key": self.scope_key,
            "mode": self.mode,
            "status": self.status,
            "is_imbalance": self.is_imbalance,
            "tainted": self.tainted,
            "trip_allowed": self.trip_allowed,
            "trip_recommended": self.trip_recommended,
            "should_trip": self.should_trip,
            "reason_codes": list(self.reason_codes),
            "total_receipts": self.total_receipts,
            "observed_counts": dict(self.observed_counts),
            "expected_bps": dict(self.expected_bps),
            "bucket_stats": {k: dict(v) for k, v in self.bucket_stats.items()},
            "overall_claim_rate": round(self.overall_claim_rate, 8),
            "evidence": self.evidence.to_dict(),
            "evidence_seq_ids": list(self.evidence_seq_ids),
            "srm": None if self.srm_result is None else self.srm_result.to_dict(),
            "admission": dict(self.admission),
            "policy": dict(self.policy),
            "chain_verification": self.chain_verification,
        }

    @classmethod
    def from_dict(cls, doc: dict[str, Any]) -> ImbalanceVerdict:
        """Reconstruct a verdict persisted by :class:`ClaimReceiptGuardService`."""
        evidence_doc = doc.get("evidence") or {}
        evidence = EvidenceBundle(
            scope_key=evidence_doc.get("scope_key", doc.get("scope_key", "ALL")),
            seq_min=evidence_doc.get("seq_min"),
            seq_max=evidence_doc.get("seq_max"),
            receipt_count=int(evidence_doc.get("receipt_count", 0)),
            claim_id_count=int(evidence_doc.get("claim_id_count", 0)),
            chain_head_seq=int(evidence_doc.get("chain_head_seq", 0)),
            chain_head_hash=str(evidence_doc.get("chain_head_hash", GENESIS_RECEIPT_HASH)),
            entry_hash_first=str(evidence_doc.get("entry_hash_first", GENESIS_RECEIPT_HASH)),
            entry_hash_last=str(evidence_doc.get("entry_hash_last", GENESIS_RECEIPT_HASH)),
            verified_up_to_seq=int(evidence_doc.get("verified_up_to_seq", 0)),
            chain_valid=bool(evidence_doc.get("chain_valid", True)),
            tampered_seqs=tuple(evidence_doc.get("tampered_seqs", ())),
            stats_fingerprint=str(evidence_doc.get("stats_fingerprint", "")),
            srm_chi2=evidence_doc.get("srm_chi2"),
            srm_p_value=evidence_doc.get("srm_p_value"),
        )
        return cls(
            verdict_id=str(doc["verdict_id"]),
            created_at_utc=str(doc.get("created_at_utc", "")),
            scope_key=str(doc.get("scope_key", "ALL")),
            mode=str(doc.get("mode", MODE_CONFIRMED)),
            status=str(doc.get("status", STATUS_BALANCED)),
            is_imbalance=bool(doc.get("is_imbalance", False)),
            tainted=bool(doc.get("tainted", False)),
            trip_allowed=bool(doc.get("trip_allowed", False)),
            trip_recommended=bool(doc.get("trip_recommended", False)),
            reason_codes=tuple(doc.get("reason_codes", ())),
            total_receipts=int(doc.get("total_receipts", 0)),
            observed_counts=dict(doc.get("observed_counts", {})),
            expected_bps=dict(doc.get("expected_bps", {})),
            bucket_stats=dict(doc.get("bucket_stats", {})),
            overall_claim_rate=float(doc.get("overall_claim_rate", 0.0)),
            evidence=evidence,
            evidence_seq_ids=tuple(doc.get("evidence_seq_ids", ())),
            srm_result=None,
            admission=dict(doc.get("admission", {})),
            policy=dict(doc.get("policy", {})),
            chain_verification=doc.get("chain_verification"),
        )


@dataclass(frozen=True)
class IngestResult:
    """Outcome of a single receipt ingestion (accepted / duplicate / rejected)."""

    status: str
    claim_id: str
    seq_id: int | None
    entry_hash: str
    prev_hash: str
    duplicate_of_seq: int | None
    message: str
    admission: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    @property
    def accepted(self) -> bool:
        return self.status == INGEST_ACCEPTED

    @property
    def duplicate(self) -> bool:
        return self.status == INGEST_DUPLICATE

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "accepted": self.accepted,
            "duplicate": self.duplicate,
            "claim_id": self.claim_id,
            "seq_id": self.seq_id,
            "entry_hash": self.entry_hash,
            "prev_hash": self.prev_hash,
            "duplicate_of_seq": self.duplicate_of_seq,
            "message": self.message,
            "admission": self.admission,
            "error": self.error,
        }


@dataclass(frozen=True)
class BatchIngestResult:
    """Aggregate outcome of a batch ingestion with per-receipt results."""

    total: int
    accepted: int
    duplicates: int
    rejected: int
    results: tuple[IngestResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
            "exactly_once_claims": self.accepted,
            "results": [r.to_dict() for r in self.results],
        }


@dataclass(frozen=True)
class ReconcileResult:
    """Outcome of a batch account-verification sweep."""

    verified_new: int
    pending_remaining: int
    tampered_count: int
    watermark_seq: int
    chain: ReceiptChainVerification

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified_new": self.verified_new,
            "pending_remaining": self.pending_remaining,
            "tampered_count": self.tampered_count,
            "watermark_seq": self.watermark_seq,
            "chain": self.chain.to_dict(),
        }
