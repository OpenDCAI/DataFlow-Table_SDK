"""Public preservation-gate facade for benchmark promotion checks."""

from processing_sdk_cc.internal.runtime.preservation_gate import (
    DEFAULT_DUAL_PRESERVATION_TARGETS,
    DatasetPreservationResult,
    DatasetPreservationTarget,
    evaluate_dataset_preservation_gate,
    evaluate_dual_preservation_gate,
    load_preservation_summary,
    load_preservation_targets,
    write_preservation_gate_report,
)

__all__ = [
    "DEFAULT_DUAL_PRESERVATION_TARGETS",
    "DatasetPreservationResult",
    "DatasetPreservationTarget",
    "evaluate_dataset_preservation_gate",
    "evaluate_dual_preservation_gate",
    "load_preservation_summary",
    "load_preservation_targets",
    "write_preservation_gate_report",
]
