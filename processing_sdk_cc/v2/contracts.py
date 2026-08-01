"""Typed public contracts for the Processing V2 workflow."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from processing_sdk_cc.internal.runtime.standalone_runner import StandaloneRunResult


@dataclass(frozen=True)
class ProfileStageResult:
    """Public-input manifest and profile produced before model generation."""

    workspace_manifest: tuple[dict[str, Any], ...]
    public_profile: dict[str, Any]
    profile_source: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlanningStageResult:
    """Deterministic semantic and physical plans for one task."""

    tabular_ir: dict[str, Any]
    optimizer_plan: dict[str, Any]
    schema_plan: dict[str, Any]
    execution_route: dict[str, Any]
    incremental_route: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorkflowPreview:
    """Provider-free view of the workflow decisions for a task."""

    profile: ProfileStageResult
    planning: PlanningStageResult
    policy: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ValidationSummary:
    """Compact public-evidence summary of a completed online run."""

    runtime_accepted: bool
    selected_attempt: int | None
    attempt_count: int
    repair_attempt_count: int
    blocking_issue_codes: tuple[str, ...] = field(default_factory=tuple)
    advisory_issue_codes: tuple[str, ...] = field(default_factory=tuple)
    artifact_paths: tuple[str, ...] = field(default_factory=tuple)
    report_paths: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorkflowRunResult:
    """V2 result with the existing detailed run plus a stable summary."""

    run: StandaloneRunResult
    validation: ValidationSummary

    def to_dict(self) -> dict[str, Any]:
        return {
            "run": self.run.to_dict(),
            "validation": self.validation.to_dict(),
        }
