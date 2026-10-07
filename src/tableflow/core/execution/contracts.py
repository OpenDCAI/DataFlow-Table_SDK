"""Shared result contracts and snapshot outcome validation for execution."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field


class ExecutionLimit(RuntimeError):
    """Raised when an execution exceeds its deadline or output budget."""


@dataclass
class ProcessExecutionResult:
    """Unified outcome of one bounded child process run.

    Merges the historical processing ``PythonExecutionResult`` shape with
    the executor-side outcome tuples: returncode/stdout/stderr/command carry
    the process facts, ``timed_out`` separates deadline kills from real exit
    codes, and ``output_files`` lists the file-contract payload.  The first
    five fields keep the positional order of the historical processing
    result so positional callers stay source-compatible.  ``evidence``
    carries bounded private facts (timings, capture state) produced by the
    engine; the processing runner folds them into its own audit events.
    """

    returncode: int
    stdout: str
    stderr: str
    command: list[str]
    output_files: list[str]
    timed_out: bool = False
    # Processing-side extension fields.  They are part of the merged shape so
    # ``PythonExecutionResult`` can be a plain alias of this class.
    workbook_operations: dict = field(default_factory=dict)
    execution_event: dict[str, object] = field(default_factory=dict)
    execution_evidence: dict[str, object] = field(default_factory=dict)
    evidence: dict[str, object] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "ok": self.ok}


def _reject_json_constant(value: str) -> None:
    raise ValueError(value)


def parse_snapshot_outcome(stdout: bytes | str) -> dict:
    """Parse and validate a sandbox worker outcome document.

    Invariants shared by the analysis executors: the document must be a JSON
    object, ``ok`` must be a real bool, a positive outcome must carry a
    dict/list ``result``, and JSON constants such as NaN/Infinity are
    rejected outright.
    """

    outcome = json.loads(stdout, parse_constant=_reject_json_constant)
    if not isinstance(outcome, dict) or type(outcome.get("ok")) is not bool:
        raise ValueError("invalid worker response")
    if outcome["ok"] and not isinstance(outcome.get("result"), (dict, list)):
        raise ValueError("invalid result type")
    return outcome


def invalid_snapshot_outcome(exc: BaseException) -> dict:
    """Degrade a worker-output failure into the structured invalid outcome."""
    return {
        "ok": False,
        "result": None,
        "error": {"type": "invalid_output", "message": str(exc)[:500]},
    }
