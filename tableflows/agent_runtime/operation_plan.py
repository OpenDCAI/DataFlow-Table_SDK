from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tableflows.contracts import ValidationIssue


SupportedOperation = Literal[
    "read_csv",
    "join",
    "filter",
    "groupby_aggregate",
    "sort",
    "derive_column",
    "fillna",
    "groupwise_mode_fill",
    "rename_columns",
    "projection",
    "write_csv",
]


class OperationPlanModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class OperationPlanInput(OperationPlanModel):
    path: str
    ref: str = ""
    description: str = ""


class OperationPlanOutput(OperationPlanModel):
    path: str = "gt.csv"
    columns: list[str] = Field(default_factory=list)
    exact_column_order: bool = False


class OperationPlanStep(OperationPlanModel):
    step_id: str
    op: SupportedOperation
    input_refs: list[str] = Field(default_factory=list)
    output_ref: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    source_contract_fields: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 0.0

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if "op" not in normalized and "op_type" in normalized:
            normalized["op"] = normalized.pop("op_type")
        if "step_id" not in normalized and "source_step_id" in normalized:
            normalized["step_id"] = normalized.pop("source_step_id")
        return normalized


class OperationPlan(OperationPlanModel):
    schema_version: str = "dataflow_table.operation_plan.v1"
    task_id: str = ""
    input_files: list[str] = Field(default_factory=list)
    inputs: list[OperationPlanInput] = Field(default_factory=list)
    operations: list[OperationPlanStep] = Field(default_factory=list)
    final_projection: list[str] = Field(default_factory=list)
    output: OperationPlanOutput | None = None
    output_path: str = "gt.csv"
    assumptions: list[str] = Field(default_factory=list)
    required_columns: list[str] = Field(default_factory=list)
    plan_confidence: float = 0.0

    @model_validator(mode="before")
    @classmethod
    def normalize_output_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        output = normalized.get("output")
        if isinstance(output, dict):
            normalized.setdefault("output_path", output.get("path") or "gt.csv")
            if not normalized.get("final_projection") and output.get("columns"):
                normalized["final_projection"] = output.get("columns")
        for legacy_field in ["required_assertions", "unsupported_steps", "synthesis_mode", "blocked_reasons", "custom_cell_analysis", "lifted_operations", "unsupported_custom_cells", "lift_success_rate"]:
            normalized.pop(legacy_field, None)
        return normalized


class OperationPlanValidationReport(OperationPlanModel):
    validator_name: str = "operation_plan_validator"
    valid: bool = False
    blocking_issues: list[ValidationIssue] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    ambiguity_warnings: list[ValidationIssue] = Field(default_factory=list)
    suggested_repairs: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
