from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from tableflows.agent_runtime.interactive_state import AgentAction, ToolObservation


class TraceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StepInputRef(TraceModel):
    ref: str
    path: str = ""
    ref_type: str = "table"


class StepOutputRef(TraceModel):
    ref: str
    path: str = ""
    ref_type: str = "table"


class StepVerification(TraceModel):
    slot_id: str
    status: str = "verified"
    evidence: dict[str, Any] = Field(default_factory=dict)


class IntermediateArtifact(TraceModel):
    ref: str
    path: str
    shape: list[int] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)


class StepRecord(TraceModel):
    step_id: str
    action: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    input_refs: list[StepInputRef] = Field(default_factory=list)
    output_ref: StepOutputRef | None = None
    output_path: str = ""
    output_shape: list[int] = Field(default_factory=list)
    output_columns: list[str] = Field(default_factory=list)
    verified_slots: list[str] = Field(default_factory=list)
    success: bool = False
    observation_summary: str = ""
    warnings: list[str] = Field(default_factory=list)
    code_snippet: str = ""
    provenance_delta: dict[str, Any] = Field(default_factory=dict)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _shape_from_data(data: dict[str, Any]) -> list[int]:
    if isinstance(data.get("shape"), list):
        return [int(x) for x in data["shape"]]
    preview = data.get("preview") or {}
    if isinstance(preview.get("shape"), list):
        return [int(x) for x in preview["shape"]]
    return []


def _columns_from_data(data: dict[str, Any]) -> list[str]:
    if isinstance(data.get("columns"), list):
        return [str(col) for col in data["columns"]]
    preview = data.get("preview") or {}
    if isinstance(preview.get("columns"), list):
        return [str(col) for col in preview["columns"]]
    return []


def _input_refs_for(action: AgentAction, observation: ToolObservation) -> list[StepInputRef]:
    args = action.arguments
    data = observation.data or {}
    operation = data.get("operation") or {}
    refs: list[StepInputRef] = []
    if action.action == "try_join":
        for key in ("left_path", "right_path"):
            path = str(operation.get(key) or args.get(key) or args.get(key.replace("_path", "_table")) or "")
            if path:
                refs.append(StepInputRef(ref=path, path=path))
    elif action.action in {"try_groupby", "try_sort", "try_filter", "validate_intermediate", "save_final_output"}:
        path = str(
            operation.get("source_path")
            or args.get("path_or_temp_table")
            or args.get("source_path")
            or args.get("path")
            or args.get("df")
            or ""
        )
        if path:
            refs.append(StepInputRef(ref=path, path=path))
    elif action.action in {"diagnose_groupwise_mode", "apply_groupwise_mode_fill", "diagnose_duplicates"}:
        path = str(operation.get("source_path") or args.get("table_ref") or args.get("path_or_temp_table") or args.get("source_path") or args.get("path") or "")
        if path:
            refs.append(StepInputRef(ref=path, path=path))
    elif action.action == "diagnose_mapping_coverage":
        for key in ("left_ref", "right_ref"):
            path = str(operation.get(key) or args.get(key) or args.get(key.replace("_ref", "_path")) or "")
            if path:
                refs.append(StepInputRef(ref=path, path=path))
    elif action.action == "compare_value_sets":
        for key in ("left_ref", "right_ref"):
            path = str(operation.get(key) or args.get(key) or "")
            if path:
                refs.append(StepInputRef(ref=path, path=path))
    elif action.action == "run_python_cell":
        code = str(action.arguments.get("code") or "")
        for match in re.finditer(r"read_csv\(\s*['\"]([^'\"]+\.csv)['\"]", code):
            token = match.group(1)
            if "/" not in token and "\\" not in token:
                refs.append(StepInputRef(ref=token, path=token))
    elif action.action in {"inspect_table", "preview_table", "profile_columns", "column_stats", "value_counts"}:
        path = str(args.get("path") or data.get("path") or "")
        if path:
            refs.append(StepInputRef(ref=path, path=path))
    return refs


def _output_ref_for(step_id: str, action: AgentAction, observation: ToolObservation) -> StepOutputRef | None:
    data = observation.data or {}
    operation = data.get("operation") or {}
    if action.action == "run_python_cell":
        code = str(action.arguments.get("code") or "")
        for match in re.finditer(r"\.to_csv\(\s*['\"]([^'\"]+\.csv)['\"]", code):
            token = match.group(1)
            lowered = token.lower()
            if "/" not in token and "\\" not in token and not any(forbidden in lowered for forbidden in ("gold", "answer", "ground_truth", "hidden", "eval.py")):
                return StepOutputRef(ref=token, path=token)
    path = str(observation.artifact_path or operation.get("artifact_path") or data.get("output_path") or "")
    if not path:
        return None
    return StepOutputRef(ref=path or step_id, path=path)


def step_record_from_action(
    *,
    step_index: int,
    action: AgentAction,
    observation: ToolObservation,
    verified_slots: list[str] | None = None,
) -> StepRecord:
    data = observation.data or {}
    output_ref = _output_ref_for(f"step_{step_index:03d}", action, observation)
    return StepRecord(
        step_id=f"step_{step_index:03d}",
        action=action.action,
        arguments=action.arguments,
        input_refs=_input_refs_for(action, observation),
        output_ref=output_ref,
        output_path=output_ref.path if output_ref else "",
        output_shape=_shape_from_data(data),
        output_columns=_columns_from_data(data),
        verified_slots=list(verified_slots or []),
        success=bool(observation.ok),
        observation_summary=observation.summary,
        warnings=[],
        code_snippet=str(data.get("code") or "") if action.action == "run_python_cell" else "",
        provenance_delta={
            "tool": observation.tool,
            "artifact_path": observation.artifact_path,
            "operation": data.get("operation"),
            "input_refs": [item.model_dump(mode="json") for item in _input_refs_for(action, observation)],
        },
    )
