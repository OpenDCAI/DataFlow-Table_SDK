"""Concrete execution runner preserving the current full route."""

from .runner import AttemptResult, StandaloneRunResult, run_processing_task
from .preservation_gate import (
    DEFAULT_DUAL_PRESERVATION_TARGETS,
    DatasetPreservationResult,
    DatasetPreservationTarget,
    evaluate_dataset_preservation_gate,
    evaluate_dual_preservation_gate,
    write_preservation_gate_report,
)

__all__ = [
    "AttemptResult",
    "DEFAULT_DUAL_PRESERVATION_TARGETS",
    "DatasetPreservationResult",
    "DatasetPreservationTarget",
    "StandaloneRunResult",
    "evaluate_dataset_preservation_gate",
    "evaluate_dual_preservation_gate",
    "run_processing_task",
    "write_preservation_gate_report",
]
