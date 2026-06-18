from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from tableflows.agent_runtime.agenda import ActionTask, ActionTaskStatus, ArgumentFillResult
from tableflows.agent_runtime.interactive_state import InteractiveTableAgentState


class RuntimeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ArgumentValidationReport(RuntimeModel):
    valid: bool = True
    action_family: str = ""
    reason: str = ""
    missing_arguments: list[str] = Field(default_factory=list)
    invalid_arguments: dict[str, str] = Field(default_factory=dict)
    candidate_table_refs: list[str] = Field(default_factory=list)
    candidate_columns: dict[str, list[str]] = Field(default_factory=dict)
    action_family_violation: bool = False


def table_refs(state: InteractiveTableAgentState) -> list[str]:
    refs: list[str] = []
    for value in [*state.input_files, *state.intermediate_artifacts]:
        if value and value not in refs:
            refs.append(value)
    return refs


def columns_for_table(state: InteractiveTableAgentState, table_ref: str) -> list[str]:
    if table_ref in state.table_profiles:
        return [str(col) for col in state.table_profiles[table_ref].get("columns", [])]
    for step in reversed(state.executed_steps):
        data = step.observation.data or {}
        operation = data.get("operation") or {}
        if step.observation.artifact_path == table_ref or operation.get("artifact_path") == table_ref or data.get("path") == table_ref:
            columns = data.get("columns") or (data.get("preview") or {}).get("columns") or []
            return [str(col) for col in columns]
    return []


def validate_no_gold_paths(value: Any) -> bool:
    forbidden = ("gold", "eval.py", "ground_truth", "hidden", "answer", "..", "http://", "https://")
    if isinstance(value, dict):
        return all(validate_no_gold_paths(item) for item in value.values())
    if isinstance(value, list):
        return all(validate_no_gold_paths(item) for item in value)
    if isinstance(value, str):
        lowered = value.lower()
        return not any(token in lowered for token in forbidden)
    return True


def _listify(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _candidate_columns(state: InteractiveTableAgentState) -> dict[str, list[str]]:
    return {ref: columns_for_table(state, ref) for ref in table_refs(state)}


def _base_report(action_family: str, state: InteractiveTableAgentState) -> ArgumentValidationReport:
    return ArgumentValidationReport(
        action_family=action_family,
        candidate_table_refs=table_refs(state),
        candidate_columns=_candidate_columns(state),
    )


def _require(report: ArgumentValidationReport, args: dict[str, Any], names: list[str]) -> None:
    for name in names:
        value = args.get(name)
        if value in (None, "", []):
            report.missing_arguments.append(name)


def validate_table_ref(state: InteractiveTableAgentState, table_ref: str, report: ArgumentValidationReport, argument_name: str) -> None:
    if not table_ref:
        report.missing_arguments.append(argument_name)
        return
    if table_ref not in table_refs(state):
        report.invalid_arguments[argument_name] = f"unknown table ref {table_ref!r}"


def validate_column_exists(
    state: InteractiveTableAgentState,
    table_ref: str,
    column: str,
    report: ArgumentValidationReport,
    argument_name: str,
) -> None:
    columns = columns_for_table(state, table_ref)
    if not column:
        report.missing_arguments.append(argument_name)
        return
    if columns and column not in columns:
        report.invalid_arguments[argument_name] = f"column {column!r} not found in {table_ref}"


def validate_column_list_exists(
    state: InteractiveTableAgentState,
    table_ref: str,
    columns: Any,
    report: ArgumentValidationReport,
    argument_name: str,
) -> None:
    values = [str(item) for item in _listify(columns) if str(item)]
    if not values:
        report.missing_arguments.append(argument_name)
        return
    known = columns_for_table(state, table_ref)
    missing = [col for col in values if known and col not in known]
    if missing:
        report.invalid_arguments[argument_name] = f"columns not found in {table_ref}: {missing}"


def validate_join_keys(state: InteractiveTableAgentState, args: dict[str, Any], report: ArgumentValidationReport) -> None:
    left = str(args.get("left_path") or "")
    right = str(args.get("right_path") or "")
    validate_table_ref(state, left, report, "left_path")
    validate_table_ref(state, right, report, "right_path")
    validate_column_list_exists(state, left, args.get("left_key"), report, "left_key")
    validate_column_list_exists(state, right, args.get("right_key"), report, "right_key")
    how = str(args.get("how") or "inner").lower()
    if how not in {"inner", "left", "right", "outer", "cross"}:
        report.invalid_arguments["how"] = f"unsupported join how {how!r}"


def validate_sort_keys(state: InteractiveTableAgentState, args: dict[str, Any], report: ArgumentValidationReport) -> None:
    table_ref = str(args.get("path_or_temp_table") or args.get("source_path") or args.get("path") or "")
    validate_table_ref(state, table_ref, report, "path_or_temp_table")
    validate_column_list_exists(state, table_ref, args.get("keys") or args.get("sort_keys"), report, "keys")
    keys = _listify(args.get("keys") or args.get("sort_keys"))
    ascending = _listify(args.get("ascending"))
    if ascending and len(ascending) not in {1, len(keys)}:
        report.invalid_arguments["ascending"] = "ascending must be one bool or same length as keys"


def validate_groupby_args(state: InteractiveTableAgentState, args: dict[str, Any], report: ArgumentValidationReport) -> None:
    table_ref = str(args.get("path_or_temp_table") or args.get("source_path") or args.get("path") or "")
    validate_table_ref(state, table_ref, report, "path_or_temp_table")
    validate_column_list_exists(state, table_ref, args.get("keys") or args.get("groupby_keys"), report, "keys")
    aggregations = args.get("aggregations")
    if not isinstance(aggregations, list) or not aggregations:
        report.missing_arguments.append("aggregations")
        return
    for index, aggregation in enumerate(aggregations):
        if not isinstance(aggregation, dict):
            report.invalid_arguments[f"aggregations[{index}]"] = "aggregation must be an object"
            continue
        column = str(aggregation.get("column") or "")
        func = str(aggregation.get("function") or aggregation.get("agg") or "")
        if not func:
            report.invalid_arguments[f"aggregations[{index}].function"] = "aggregation function is required"
        if column:
            validate_column_exists(state, table_ref, column, report, f"aggregations[{index}].column")


def validate_filter_args(state: InteractiveTableAgentState, args: dict[str, Any], report: ArgumentValidationReport) -> None:
    table_ref = str(args.get("path_or_temp_table") or args.get("source_path") or args.get("path") or "")
    validate_table_ref(state, table_ref, report, "path_or_temp_table")
    condition = args.get("condition")
    conditions = args.get("conditions")
    if not condition and not conditions:
        report.missing_arguments.append("condition")
    if isinstance(condition, str) and not validate_no_gold_paths(condition):
        report.invalid_arguments["condition"] = "condition contains forbidden path or oracle text"
    if isinstance(conditions, list):
        for index, item in enumerate(conditions):
            if not isinstance(item, dict):
                report.invalid_arguments[f"conditions[{index}]"] = "condition must be an object"
                continue
            validate_column_exists(state, table_ref, str(item.get("column") or ""), report, f"conditions[{index}].column")


def validate_output_path(args: dict[str, Any], report: ArgumentValidationReport) -> None:
    output_path = str(args.get("output_path") or args.get("path") or "gt.csv")
    if output_path != "gt.csv":
        report.invalid_arguments["output_path"] = "final output path must be gt.csv"


def validate_action_arguments(action_task: ActionTask, args: dict[str, Any], state: InteractiveTableAgentState) -> ArgumentValidationReport:
    report = _base_report(action_task.action_family, state)
    if not validate_no_gold_paths(args):
        report.invalid_arguments["arguments"] = "arguments contain forbidden path or oracle text"

    family = action_task.action_family
    if family == "inspect_table":
        validate_table_ref(state, str(args.get("path") or ""), report, "path")
    elif family == "infer_join_keys":
        validate_table_ref(state, str(args.get("left_path") or ""), report, "left_path")
        validate_table_ref(state, str(args.get("right_path") or ""), report, "right_path")
    elif family == "try_join":
        validate_join_keys(state, args, report)
    elif family == "diagnose_mapping_coverage":
        validate_join_keys(state, args, report)
    elif family == "try_groupby":
        validate_groupby_args(state, args, report)
    elif family == "apply_groupwise_mode_fill":
        table_ref = str(args.get("table_ref") or args.get("path_or_temp_table") or "")
        validate_table_ref(state, table_ref, report, "table_ref")
        validate_column_list_exists(state, table_ref, args.get("group_keys"), report, "group_keys")
        validate_column_exists(state, table_ref, str(args.get("target_column") or ""), report, "target_column")
    elif family == "try_filter":
        validate_filter_args(state, args, report)
    elif family == "try_sort":
        validate_sort_keys(state, args, report)
    elif family == "validate_intermediate":
        table_ref = str(args.get("path_or_temp_table") or args.get("source_path") or args.get("path") or "")
        validate_table_ref(state, table_ref, report, "path_or_temp_table")
        if args.get("required_columns"):
            validate_column_list_exists(state, table_ref, args.get("required_columns"), report, "required_columns")
    elif family == "check_final_schema":
        validate_output_path(args, report)
    elif family == "run_python_cell":
        _require(report, args, ["code"])
    elif family == "fail":
        _require(report, args, ["reason"])

    report.valid = not report.missing_arguments and not report.invalid_arguments and not report.action_family_violation
    if not report.valid and not report.reason:
        report.reason = "missing or invalid arguments"
    return report


def parse_argument_fill_payload(action_task: ActionTask, payload: dict[str, Any]) -> tuple[ArgumentFillResult | None, ArgumentValidationReport | None]:
    requested_family = payload.get("action_family") or payload.get("action")
    if requested_family and str(requested_family) != action_task.action_family:
        report = ArgumentValidationReport(
            valid=False,
            action_family=action_task.action_family,
            reason=f"action_family_violation: model tried {requested_family!r} but controller scheduled {action_task.action_family!r}",
            action_family_violation=True,
        )
        return None, report
    payload = {key: value for key, value in payload.items() if key not in {"action", "action_family"}}
    return ArgumentFillResult.model_validate(payload), None


def deterministic_argument_fill(action_task: ActionTask, state: InteractiveTableAgentState) -> ArgumentFillResult:
    args = dict(action_task.candidate_arguments)
    for spec in action_task.required_arguments:
        if spec.default is not None and args.get(spec.name) in (None, "", []):
            args[spec.name] = spec.default
    if action_task.action_family == "check_final_schema":
        args.setdefault("output_path", "gt.csv")
    if action_task.action_family == "finalize":
        return ArgumentFillResult(can_fill=True, arguments={}, reason="finalize has no runtime arguments")
    report = validate_action_arguments(action_task, args, state)
    if report.valid:
        return ArgumentFillResult(can_fill=True, arguments=args, reason="deterministic arguments validated")
    return ArgumentFillResult(
        can_fill=False,
        arguments=args,
        ambiguities=[report.reason] + report.missing_arguments + [f"{k}: {v}" for k, v in report.invalid_arguments.items()],
        needed_observation="model_or_additional_tool_evidence",
        reason="deterministic fill incomplete",
    )


def block_task_after_invalid_attempts(action_task: ActionTask, attempts: int, reason: str, *, max_attempts: int = 2) -> ActionTask:
    if attempts >= max_attempts:
        return action_task.model_copy(update={"status": ActionTaskStatus.BLOCKED, "reason": reason})
    return action_task


def compact_validation_error(report: ArgumentValidationReport, limit: int = 6000) -> str:
    text = json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2)
    return text if len(text) <= limit else text[:limit] + f"...[{len(text) - limit} more]"
