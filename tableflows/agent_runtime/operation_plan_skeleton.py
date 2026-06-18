from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


SlotType = Literal[
    "table_ref",
    "column_name",
    "column_list",
    "join_key",
    "join_how",
    "group_keys",
    "aggregation_source_column",
    "aggregation_function",
    "aggregation_output_name",
    "sort_keys",
    "sort_ascending",
    "filter_condition",
    "derived_column_name",
    "derived_expression",
    "fallback_target_column",
    "fallback_value",
    "projection_columns",
    "output_path",
]

SlotValidationStatus = Literal["unknown", "pass", "fail", "ambiguous", "repaired"]


class SkeletonModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SlotCandidate(SkeletonModel):
    value: Any
    label: str = ""
    source: str = "deterministic"
    confidence: float = 0.0
    evidence: dict[str, Any] = Field(default_factory=dict)


class SlotConstraint(SkeletonModel):
    kind: str
    params: dict[str, Any] = Field(default_factory=dict)
    message: str = ""


class PlanSlot(SkeletonModel):
    slot_id: str
    step_id: str
    field_path: str
    slot_type: SlotType
    required: bool = True
    candidates: list[SlotCandidate] = Field(default_factory=list)
    constraints: list[SlotConstraint] = Field(default_factory=list)
    filled_value: Any = None
    confidence: float = 0.0
    source_evidence: dict[str, Any] = Field(default_factory=dict)
    ambiguity: bool = False
    validation_status: SlotValidationStatus = "unknown"
    allow_model_expression: bool = False

    @property
    def is_filled(self) -> bool:
        return self.filled_value is not None


class SkeletonStep(SkeletonModel):
    step_id: str
    op: str
    input_refs: list[str] = Field(default_factory=list)
    output_ref: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    slots: list[PlanSlot] = Field(default_factory=list)
    source_contract_fields: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 0.0


class OperationPlanSkeleton(SkeletonModel):
    schema_version: str = "dataflow_table.operation_plan_skeleton.v1"
    task_id: str = ""
    task_text: str = ""
    input_files: list[str] = Field(default_factory=list)
    steps: list[SkeletonStep] = Field(default_factory=list)
    final_projection: list[str] = Field(default_factory=list)
    output_path: str = "gt.csv"
    assumptions: list[str] = Field(default_factory=list)
    required_columns: list[str] = Field(default_factory=list)
    skeleton_confidence: float = 0.0
    builder_warnings: list[str] = Field(default_factory=list)

    def all_slots(self) -> list[PlanSlot]:
        slots: list[PlanSlot] = []
        for step in self.steps:
            slots.extend(step.slots)
        return slots

    def required_slots(self) -> list[PlanSlot]:
        return [slot for slot in self.all_slots() if slot.required]


class SlotFillResult(SkeletonModel):
    slot_id: str
    can_fill: bool = False
    value: Any = None
    selected_candidates: list[Any] = Field(default_factory=list)
    reason: str = ""
    confidence: float = 0.0
    ambiguities: list[str] = Field(default_factory=list)
    needs_more_evidence: bool = False


class SlotValidationReport(SkeletonModel):
    slot_id: str
    step_id: str = ""
    field_path: str = ""
    slot_type: str = ""
    status: SlotValidationStatus = "unknown"
    blocking_issues: list[str] = Field(default_factory=list)
    repair_hint: str = ""
    candidate_suggestions: list[SlotCandidate] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status in {"pass", "repaired"}
