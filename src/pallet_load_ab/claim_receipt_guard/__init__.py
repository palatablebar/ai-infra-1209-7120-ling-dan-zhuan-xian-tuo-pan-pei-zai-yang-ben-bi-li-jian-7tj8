"""claim_receipt_guard: dedicated-line claim-receipt evidence-backed imbalance guard.

Public facade for exactly-once receipt ingestion, SHA-256 chained receipt ledger,
adaptive verification posture, tamper containment and breaker gating.
"""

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
    STATUS_BALANCED,
    STATUS_IMBALANCE,
    STATUS_INSUFFICIENT,
    STATUS_SUSPENDED,
    STATUS_TAINTED,
    VERIFY_PENDING,
    VERIFY_TAMPERED,
    VERIFY_VERIFIED,
    AdmissionPlan,
    BatchIngestResult,
    ClaimReceipt,
    ClaimReceipt as Receipt,
    EvidenceBundle,
    ImbalanceVerdict,
    IngestResult,
    InvalidClaimReceiptError,
    ReceiptChainVerification,
    ReceiptLedgerEntry,
    ReconcileResult,
    VerificationPolicy,
    sequence_ranges,
)
from pallet_load_ab.claim_receipt_guard.service import (
    ClaimReceiptGuardService,
    ClaimReceiptGuard,
    ClaimReceiptLedger,
    ClaimReceiptLedgerService,
    ClaimReceiptReconciler,
    ReceiptGuard,
    ReceiptGuardService,
    ReceiptImbalanceGuard,
    ReceiptImbalanceGuardService,
    ReceiptChainLedgerService,
    compute_receipt_entry_hash,
)
from pallet_load_ab.claim_receipt_guard.store import ClaimDuplicateError, ReceiptStore

# Extra class-name aliases for alternate caller conventions.
ReceiptIngestResult = IngestResult
ReceiptImbalanceVerdict = ImbalanceVerdict
ClaimReceiptVerdict = ImbalanceVerdict
ReceiptEvidence = EvidenceBundle
ReceiptVerificationPolicy = VerificationPolicy
ReceiptChainResult = ReceiptChainVerification
ReceiptChainVerificationResult = ReceiptChainVerification
ClaimReceiptChainEntry = ReceiptLedgerEntry
ReceiptChainEntry = ReceiptLedgerEntry

__all__ = [
    # constants
    "GENESIS_RECEIPT_HASH",
    "INGEST_ACCEPTED",
    "INGEST_DUPLICATE",
    "INGEST_REJECTED",
    "VERIFY_PENDING",
    "VERIFY_VERIFIED",
    "VERIFY_TAMPERED",
    "MODE_CONFIRMED",
    "MODE_PROVISIONAL",
    "MODE_SUSPENDED",
    "STATUS_BALANCED",
    "STATUS_IMBALANCE",
    "STATUS_INSUFFICIENT",
    "STATUS_TAINTED",
    "STATUS_SUSPENDED",
    "ADMIT_CONFIRM",
    "ADMIT_SYNC_VERIFY",
    "ADMIT_PROVISIONAL",
    "ADMIT_SUSPEND",
    # contracts
    "InvalidClaimReceiptError",
    "ClaimReceipt",
    "Receipt",
    "ReceiptLedgerEntry",
    "ReceiptChainVerification",
    "AdmissionPlan",
    "VerificationPolicy",
    "EvidenceBundle",
    "ReceiptEvidence",
    "ImbalanceVerdict",
    "ReceiptImbalanceVerdict",
    "ClaimReceiptVerdict",
    "IngestResult",
    "ReceiptIngestResult",
    "BatchIngestResult",
    "ReconcileResult",
    "ReceiptChainVerification",
    "ReceiptChainResult",
    "ReceiptChainVerificationResult",
    "ReceiptLedgerEntry",
    "ClaimReceiptChainEntry",
    "ReceiptChainEntry",
    "AdmissionPlan",
    "VerificationPolicy",
    "ReceiptVerificationPolicy",
    "sequence_ranges",
    # persistence
    "ReceiptStore",
    "ClaimDuplicateError",
    # service + aliases
    "ClaimReceiptGuardService",
    "ClaimReceiptGuard",
    "ReceiptGuardService",
    "ReceiptGuard",
    "ReceiptImbalanceGuardService",
    "ReceiptImbalanceGuard",
    "ClaimReceiptLedgerService",
    "ClaimReceiptLedger",
    "ReceiptChainLedgerService",
    "ClaimReceiptReconciler",
    "compute_receipt_entry_hash",
]
