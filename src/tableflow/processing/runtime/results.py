"""Workspace execution, delivery and accounting result."""
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ProcessingRunResult:
    task_id: str
    run_dir: str
    success: bool
    sdk_usage: dict[str, Any]
    transcript_path: str
    selected_output_dir: str = ""
    selected_artifacts: list[str] = field(default_factory=list)
    artifact_delivery: dict[str, Any] = field(default_factory=dict)
    latency_breakdown: dict[str, Any] = field(default_factory=dict)
    task_outcome: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
