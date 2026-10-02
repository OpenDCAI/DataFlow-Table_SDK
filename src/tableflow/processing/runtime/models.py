from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field
from typing import Any, Literal

from pydantic import BaseModel, Field

from .operation_graph import OperationGraph
from .formula_semantics import TaskFormulaGraph


@dataclass(frozen=True)
class SDKCompletionAction:
    """Runtime-owned completion decision.

    The model can supply either ``final_script`` or ``selected_candidate_id``
    in :class:`SDKProcessingPayload`.  This small typed value is constructed
    only after the runtime has validated that choice; it is never accepted as
    a model-authored permission or artifact path.
    """

    kind: Literal["execute_script", "publish_candidate", "incomplete", "invalid", "needs_clarification", "unsupported"]
    selection_origin: Literal["model", "recovery", "none"] = "none"
    candidate_id: str = ""
    script_path: str = ""
    artifact_refs: tuple[str, ...] = dataclass_field(default_factory=tuple)
    execution_evidence_ref: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "dataflow.processing.completion_action.v1",
            "kind": self.kind,
            "selection_origin": self.selection_origin,
            "candidate_id": self.candidate_id,
            "script_path": self.script_path,
            "artifact_refs": list(self.artifact_refs),
            "execution_evidence_ref": self.execution_evidence_ref,
            "reason": self.reason,
        }


class SDKProcessingPayload(BaseModel):
    summary: str = ""
    completion_status: Literal["completed", "needs_clarification", "unsupported"] = "completed"
    questions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    task_contract: dict[str, Any] = Field(default_factory=dict)
    operation_plan: list[dict[str, Any]] = Field(default_factory=list)
    operation_plan_source: str = "model"
    operation_graph: OperationGraph | None = None
    operation_graph_validation: dict[str, Any] = Field(default_factory=dict)
    candidate_probe_validation: dict[str, Any] = Field(default_factory=dict)
    task_formula_graph: TaskFormulaGraph | None = None
    selected_candidate_id: str = ""
    final_script: str = ""
    output_files: list[str] = Field(default_factory=list)
    self_checks: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


class SDKWorkspaceInput(BaseModel):
    input_index: int
    source_path: str
    workspace_path: str
    local_name: str
    suffix: str = ""
