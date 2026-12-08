"""LTL pallet load recommendation orthogonal A/B routing and damage breaker package."""

from __future__ import annotations

__all__ = ["__version__"]
__version__ = "0.1.0"

# Lazy re-exports for the claim-receipt evidence guardrail subsystem so that
# ``from pallet_load_ab import ClaimReceiptGuardService`` works without making
# the package import chain eager (and without import cycles).
_LAZY_EXPORTS = {
    "ClaimReceiptGuardService": ("pallet_load_ab.claim_receipt_guard", "ClaimReceiptGuardService"),
    "ClaimReceiptGuard": ("pallet_load_ab.claim_receipt_guard", "ClaimReceiptGuard"),
    "ReceiptGuardService": ("pallet_load_ab.claim_receipt_guard", "ReceiptGuardService"),
    "ReceiptImbalanceGuardService": (
        "pallet_load_ab.claim_receipt_guard",
        "ReceiptImbalanceGuardService",
    ),
    "ClaimReceiptLedgerService": (
        "pallet_load_ab.claim_receipt_guard",
        "ClaimReceiptLedgerService",
    ),
    "ClaimReceipt": ("pallet_load_ab.claim_receipt_guard", "ClaimReceipt"),
    "ImbalanceVerdict": ("pallet_load_ab.claim_receipt_guard", "ImbalanceVerdict"),
    "VerificationPolicy": ("pallet_load_ab.claim_receipt_guard", "VerificationPolicy"),
    "EvidenceBundle": ("pallet_load_ab.claim_receipt_guard", "EvidenceBundle"),
    "IngestResult": ("pallet_load_ab.claim_receipt_guard", "IngestResult"),
    "ReceiptChainVerification": (
        "pallet_load_ab.claim_receipt_guard",
        "ReceiptChainVerification",
    ),
    "InvalidClaimReceiptError": (
        "pallet_load_ab.claim_receipt_guard",
        "InvalidClaimReceiptError",
    ),
}


def __getattr__(name: str):
    if name in _LAZY_EXPORTS:
        import importlib

        module_name, attr = _LAZY_EXPORTS[name]
        value = getattr(importlib.import_module(module_name), attr)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
