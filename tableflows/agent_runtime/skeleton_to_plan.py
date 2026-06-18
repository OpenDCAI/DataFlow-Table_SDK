from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from tableflows.agent_runtime.operation_plan import OperationPlan, OperationPlanInput, OperationPlanStep
from tableflows.agent_runtime.operation_plan_skeleton import OperationPlanSkeleton, SlotFillResult, SlotValidationReport
from tableflows.agent_runtime.operation_plan_validator import OperationPlanValidator
from tableflows.agent_runtime.slot_validator import SlotValidator
from tableflows.contracts import OutputContract, TaskContract


class SkeletonConversionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    status: str = "blocked"
    plan: OperationPlan | None = None
    slot_reports: list[SlotValidationReport] = Field(default_factory=list)
    plan_validation: Any = None
    blocked_slots: list[str] = Field(default_factory=list)
    blocking_reasons: list[str] = Field(default_factory=list)


def apply_slot_fill_result(
    skeleton: OperationPlanSkeleton,
    result: SlotFillResult,
    *,
    expected_slot_id: str,
) -> OperationPlanSkeleton:
    """Apply a model fill/repair to one slot only."""
    if result.slot_id != expected_slot_id:
        raise ValueError(f"slot repair attempted to modify {result.slot_id}, expected {expected_slot_id}")
    updated = skeleton.model_copy(deep=True)
    target = None
    target_step = None
    for step in updated.steps:
        for slot in step.slots:
            if slot.slot_id == expected_slot_id:
                target = slot
                target_step = step
                break
        if target is not None:
            break
    if target is None or target_step is None:
        raise ValueError(f"unknown slot id: {expected_slot_id}")
    if not result.can_fill:
        target.ambiguity = True
        target.source_evidence["model_reason"] = result.reason
        return updated
    target.filled_value = result.value
    target.confidence = result.confidence
    target.ambiguity = bool(result.ambiguities)
    target.source_evidence["model_reason"] = result.reason
    _set_field_path(target_step, target.field_path, result.value)
    return updated


def skeleton_to_operation_plan(
    skeleton: OperationPlanSkeleton,
    *,
    profiles: list[dict[str, Any]] | None = None,
    raw_dir: str | Path | None = None,
    task_contract: TaskContract | None = None,
    output_contract: OutputContract | None = None,
) -> SkeletonConversionResult:
    slot_reports = SlotValidator(skeleton=skeleton, profiles=profiles or []).validate_skeleton()
    blocked = [report for report in slot_reports if report.status == "fail"]
    if blocked:
        return SkeletonConversionResult(
            status="plan_skeleton_blocked",
            slot_reports=slot_reports,
            blocked_slots=[report.slot_id for report in blocked],
            blocking_reasons=[f"{report.slot_id}: {'; '.join(report.blocking_issues)}" for report in blocked],
        )
    operations: list[OperationPlanStep] = []
    for step in skeleton.steps:
        parameters = deepcopy(step.parameters)
        input_refs = list(step.input_refs)
        for slot in step.slots:
            if slot.filled_value is None:
                continue
            if slot.field_path.startswith("parameters."):
                _set_path(parameters, slot.field_path.removeprefix("parameters."), slot.filled_value)
            elif slot.field_path == "input_refs":
                input_refs = [str(item) for item in _as_list(slot.filled_value)]
            elif slot.field_path.startswith("input_refs["):
                idx = int(slot.field_path.split("[", 1)[1].split("]", 1)[0])
                while len(input_refs) <= idx:
                    input_refs.append("")
                input_refs[idx] = str(slot.filled_value)
        operations.append(
            OperationPlanStep(
                step_id=step.step_id,
                op=step.op,  # type: ignore[arg-type]
                input_refs=input_refs,
                output_ref=step.output_ref,
                parameters=parameters,
                source_contract_fields=list(step.source_contract_fields),
                evidence=dict(step.evidence),
                confidence=step.confidence,
            )
        )
    plan = OperationPlan(
        task_id=skeleton.task_id,
        input_files=list(skeleton.input_files),
        inputs=[OperationPlanInput(path=file_name, ref=Path(file_name).stem.lower()) for file_name in skeleton.input_files],
        operations=operations,
        final_projection=list(skeleton.final_projection),
        output_path=skeleton.output_path or "gt.csv",
        assumptions=list(skeleton.assumptions),
        required_columns=list(skeleton.required_columns),
        plan_confidence=skeleton.skeleton_confidence,
    )
    plan_validation = OperationPlanValidator(
        raw_dir=raw_dir,
        task_contract=task_contract,
        output_contract=output_contract,
    ).validate(plan)
    if not plan_validation.valid:
        return SkeletonConversionResult(
            status="operation_plan_invalid",
            plan=plan,
            slot_reports=slot_reports,
            plan_validation=plan_validation,
            blocking_reasons=[issue.message for issue in plan_validation.blocking_issues],
        )
    return SkeletonConversionResult(status="ok", plan=plan, slot_reports=slot_reports, plan_validation=plan_validation)


def _set_field_path(step: Any, field_path: str, value: Any) -> None:
    if field_path.startswith("parameters."):
        _set_path(step.parameters, field_path.removeprefix("parameters."), value)
    elif field_path == "input_refs":
        step.input_refs = [str(item) for item in _as_list(value)]
    elif field_path.startswith("input_refs["):
        idx = int(field_path.split("[", 1)[1].split("]", 1)[0])
        while len(step.input_refs) <= idx:
            step.input_refs.append("")
        step.input_refs[idx] = str(value)


def _set_path(target: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cursor: Any = target
    for idx, part in enumerate(parts):
        list_idx: int | None = None
        if "[" in part and part.endswith("]"):
            name, raw_idx = part[:-1].split("[", 1)
            list_idx = int(raw_idx)
            cursor = cursor.setdefault(name, [])
            while len(cursor) <= list_idx:
                cursor.append({})
            if idx == len(parts) - 1:
                cursor[list_idx] = value
                return
            cursor = cursor[list_idx]
            continue
        if idx == len(parts) - 1:
            cursor[part] = value
            return
        cursor = cursor.setdefault(part, {})


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]
