"""Public facade for SRM chi-square testing and Welford claim-rate monitoring."""

from pallet_load_ab.srm_claim_monitor.contracts import (
    ClaimMonitorStats,
    InvalidMonitorInputError,
    SrmTestResult,
)
from pallet_load_ab.srm_claim_monitor.service import (
    SrmClaimMonitorService,
    WelfordClaimAccumulator,
    chi2_sf,
)

__all__ = [
    "ClaimMonitorStats",
    "InvalidMonitorInputError",
    "SrmClaimMonitorService",
    "SrmTestResult",
    "WelfordClaimAccumulator",
    "chi2_sf",
]
