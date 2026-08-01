from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SDKProcessingPayload(BaseModel):
    summary: str = ""
    task_contract: dict[str, Any] = Field(default_factory=dict)
    operation_plan: list[dict[str, Any]] = Field(default_factory=list)
    operation_plan_source: str = "model"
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
