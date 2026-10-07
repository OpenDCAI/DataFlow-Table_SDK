"""Shared execution engine: bounded processes, file contracts, snapshot workers."""

from .contracts import (
    ExecutionLimit,
    ProcessExecutionResult,
    invalid_snapshot_outcome,
    parse_snapshot_outcome,
)

__all__ = [
    "ExecutionLimit",
    "ProcessExecutionResult",
    "invalid_snapshot_outcome",
    "parse_snapshot_outcome",
]
