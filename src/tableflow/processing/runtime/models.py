from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from .operation_graph import OperationGraph
from .formula_semantics import TaskFormulaGraph


class SDKProcessingPayload(BaseModel):
    summary: str = ""
    task_contract: dict[str, Any] = Field(default_factory=dict)
    operation_plan: list[dict[str, Any]] = Field(default_factory=list)
    operation_plan_source: str = "model"
    operation_graph: OperationGraph | None = None
    operation_graph_validation: dict[str, Any] = Field(default_factory=dict)
    candidate_probe_validation: dict[str, Any] = Field(default_factory=dict)
    task_formula_graph: TaskFormulaGraph | None = None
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
