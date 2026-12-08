"""Public facade for orthogonal experiment layer allocation and mutex arbitration."""

from pallet_load_ab.stack_ortho_matrix.contracts import (
    ArbitrationConflict,
    ArbitrationOutcome,
    ExperimentDefinition,
    InvalidExperimentMatrixError,
    LayerMatrixEntry,
    TOTAL_BPS,
    VariantAllocation,
    WindowOverlapError,
)
from pallet_load_ab.stack_ortho_matrix.service import (
    StackOrthoMatrixService,
    allocate_bps_largest_remainder,
    intervals_overlap,
    parse_utc_dt,
)

__all__ = [
    "ArbitrationConflict",
    "ArbitrationOutcome",
    "ExperimentDefinition",
    "InvalidExperimentMatrixError",
    "LayerMatrixEntry",
    "StackOrthoMatrixService",
    "TOTAL_BPS",
    "VariantAllocation",
    "WindowOverlapError",
    "allocate_bps_largest_remainder",
    "intervals_overlap",
    "parse_utc_dt",
]
