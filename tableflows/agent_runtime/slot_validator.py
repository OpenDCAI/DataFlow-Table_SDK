from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from tableflows.agent_runtime.operation_plan_skeleton import OperationPlanSkeleton, PlanSlot, SlotCandidate, SlotValidationReport


FORBIDDEN_SLOT_TOKENS = (
    "gold",
    "eval.py",
    "answer",
    "ground_truth",
    "hidden",
    "solution",
    "..",
    "://",
)

UNSAFE_EXPRESSION_TOKENS = (
    "read_csv",
    "read_excel",
    "open(",
    "Path(",
    "glob(",
    "rglob(",
    "os.",
    "subprocess",
    "__import__",
    "eval(",
    "exec(",
    "pickle",
)

SUPPORTED_AGG_FUNCS = {"sum", "mean", "average", "avg", "count", "min", "max", "median", "std"}


class SlotValidator:
    def __init__(self, *, skeleton: OperationPlanSkeleton, profiles: list[dict[str, Any]] | None = None) -> None:
        self.skeleton = skeleton
        self.profiles = profiles or []
        self.columns_by_file = {
            str(profile.get("file") or ""): [str(col.get("name")) for col in profile.get("columns", []) if col.get("name")]
            for profile in self.profiles
        }
        self.public_refs = set(self.skeleton.input_files)
        self.public_refs.update(Path(name).stem.lower() for name in self.skeleton.input_files)
        self._columns_before_cache: dict[str, dict[str, list[str]]] = {}

    def validate_skeleton(self) -> list[SlotValidationReport]:
        reports: list[SlotValidationReport] = []
        for step in self.skeleton.steps:
            for slot in step.slots:
                reports.append(self.validate_slot(slot))
        return reports

    def validate_slot(self, slot: PlanSlot) -> SlotValidationReport:
        step = self._step(slot.step_id)
        value = slot.filled_value
        issues: list[str] = []
        suggestions: list[SlotCandidate] = []
        if slot.required and value is None:
            issues.append("required slot is not filled")
            suggestions = list(slot.candidates)
            return self._report(slot, "fail", issues, suggestions=suggestions)
        if _contains_forbidden(value):
            issues.append("slot value contains hidden/gold/evaluator/path traversal reference")
            return self._report(slot, "fail", issues)
        if not slot.allow_model_expression and slot.candidates and not _value_in_candidates(value, slot.candidates):
            issues.append("slot value is not one of the deterministic public candidates")
            suggestions = list(slot.candidates)
            return self._report(slot, "fail", issues, suggestions=suggestions)

        available = self._available_columns_for_slot(slot)
        if slot.slot_type in {"column_name", "derived_column_name", "fallback_target_column", "aggregation_output_name"}:
            if not isinstance(value, str) or not value:
                issues.append("slot requires a non-empty column name")
            elif slot.slot_type != "aggregation_output_name" and step and step.op != "derive_column" and value not in available:
                issues.append(f"column does not exist upstream: {value}")
        elif slot.slot_type in {"column_list", "group_keys", "sort_keys", "projection_columns", "join_key"}:
            values = _as_list(value)
            if not values:
                issues.append("slot requires a non-empty column list")
            missing = [item for item in values if item not in available]
            if missing:
                issues.append(f"columns do not exist upstream: {missing}")
        elif slot.slot_type == "sort_ascending":
            values = _as_list(value)
            sort_keys = self._sibling_value(slot.step_id, "parameters.keys") or []
            sort_keys = _as_list(sort_keys)
            if len(values) != len(sort_keys):
                issues.append("ascending list length must match sort key count")
            if any(not isinstance(item, bool) for item in values):
                issues.append("ascending values must be booleans")
        elif slot.slot_type == "aggregation_function":
            if str(value).lower() not in SUPPORTED_AGG_FUNCS:
                issues.append(f"unsupported aggregation function: {value}")
        elif slot.slot_type == "join_how":
            if str(value).lower() not in {"inner", "left", "right", "outer"}:
                issues.append(f"unsupported join how: {value}")
        elif slot.slot_type == "table_ref":
            if not isinstance(value, str) or value not in self._known_refs_before(slot.step_id):
                issues.append(f"unknown table ref: {value}")
        elif slot.slot_type == "output_path":
            if not isinstance(value, str) or value != Path(value).name or value.lower() != "gt.csv":
                issues.append("output path must be public file name gt.csv")
        elif slot.slot_type == "derived_expression":
            issues.extend(self._validate_expression(value, available))
        elif slot.slot_type == "filter_condition":
            issues.extend(self._validate_condition(value, available))
        elif slot.slot_type == "fallback_value":
            pass
        status = "fail" if issues else "pass"
        return self._report(slot, status, issues, suggestions=suggestions)

    def _validate_expression(self, value: Any, available: list[str]) -> list[str]:
        issues: list[str] = []
        if not isinstance(value, str) or not value:
            return ["derived expression must be a non-empty string"]
        lowered = value.lower()
        if any(token.lower() in lowered for token in UNSAFE_EXPRESSION_TOKENS) or _contains_forbidden(value):
            issues.append("derived expression contains forbidden operations")
        referenced = re.findall(r"__df__\[['\"]([^'\"]+)['\"]\]", value)
        missing = [col for col in referenced if col not in available]
        if missing:
            issues.append(f"derived expression references missing columns: {missing}")
        return issues

    def _validate_condition(self, value: Any, available: list[str]) -> list[str]:
        if not isinstance(value, str) or not value:
            return ["filter condition must be a non-empty string"]
        if _contains_forbidden(value) or any(token.lower() in value.lower() for token in UNSAFE_EXPRESSION_TOKENS):
            return ["filter condition contains forbidden operations"]
        referenced = set(re.findall(r"`([^`]+)`", value))
        if not referenced:
            tokens = re.findall(r"\b[A-Za-z_][A-Za-z0-9_.]*\b", value)
            skip = {"and", "or", "not", "in", "True", "False", "None", "is", "nan", "NaN"}
            referenced = {tok for tok in tokens if tok not in skip and tok in available}
        missing = [col for col in referenced if col not in available]
        return [f"filter condition references missing columns: {missing}"] if missing else []

    def _available_columns_for_slot(self, slot: PlanSlot) -> list[str]:
        step = self._step(slot.step_id)
        if not step:
            return []
        columns_before = self._columns_before(slot.step_id)
        if step.op == "join":
            if slot.field_path.endswith("right_key"):
                return columns_before.get(step.input_refs[1], []) if len(step.input_refs) > 1 else []
            if slot.field_path.endswith("left_key"):
                return columns_before.get(step.input_refs[0], []) if step.input_refs else []
        if step.op == "read_csv":
            return list(self.columns_by_file.get(str(step.parameters.get("path") or ""), []))
        if step.input_refs:
            return columns_before.get(step.input_refs[0], [])
        return []

    def _known_refs_before(self, step_id: str) -> set[str]:
        refs = set(self.public_refs)
        for step in self.skeleton.steps:
            if step.step_id == step_id:
                break
            if step.output_ref:
                refs.add(step.output_ref)
        return refs

    def _columns_before(self, step_id: str) -> dict[str, list[str]]:
        if step_id in self._columns_before_cache:
            return self._columns_before_cache[step_id]
        columns: dict[str, list[str]] = {}
        for file_name, cols in self.columns_by_file.items():
            columns[file_name] = list(cols)
            columns[Path(file_name).stem.lower()] = list(cols)
        for step in self.skeleton.steps:
            if step.step_id == step_id:
                self._columns_before_cache[step_id] = columns
                return columns
            out_cols = self._infer_step_columns(step, columns)
            if step.output_ref:
                columns[step.output_ref] = out_cols
        self._columns_before_cache[step_id] = columns
        return columns

    def _infer_step_columns(self, step: Any, columns: dict[str, list[str]]) -> list[str]:
        if step.op == "read_csv":
            path = str(step.parameters.get("path") or (step.input_refs[0] if step.input_refs else ""))
            return list(columns.get(path) or columns.get(Path(path).stem.lower()) or [])
        if step.op == "join":
            left = columns.get(step.input_refs[0], []) if step.input_refs else []
            right = columns.get(step.input_refs[1], []) if len(step.input_refs) > 1 else []
            left_key = _as_list(step.parameters.get("left_key"))
            right_key = _as_list(step.parameters.get("right_key"))
            out = list(left)
            for col in right:
                if any(l == r == col for l, r in zip(left_key, right_key)):
                    continue
                out.append(col if col not in out else f"{col}_right")
            return out
        if not step.input_refs:
            return []
        source = list(columns.get(step.input_refs[0], []))
        if step.op == "derive_column":
            col = str(step.parameters.get("column") or "")
            if col and col not in source:
                source.append(col)
            return source
        if step.op == "projection":
            return [str(col) for col in step.parameters.get("columns") or []]
        if step.op == "groupby_aggregate":
            out = [str(col) for col in step.parameters.get("keys") or []]
            for agg in step.parameters.get("aggregations") or []:
                out.append(str(agg.get("output_column") or agg.get("column") or ""))
            return [col for col in out if col]
        return source

    def _sibling_value(self, step_id: str, field_path: str) -> Any:
        step = self._step(step_id)
        if not step:
            return None
        for slot in step.slots:
            if slot.field_path == field_path:
                return slot.filled_value
        if field_path.startswith("parameters."):
            return step.parameters.get(field_path.removeprefix("parameters."))
        return None

    def _step(self, step_id: str) -> Any | None:
        for step in self.skeleton.steps:
            if step.step_id == step_id:
                return step
        return None

    @staticmethod
    def _report(
        slot: PlanSlot,
        status: str,
        issues: list[str],
        *,
        suggestions: list[SlotCandidate] | None = None,
    ) -> SlotValidationReport:
        return SlotValidationReport(
            slot_id=slot.slot_id,
            step_id=slot.step_id,
            field_path=slot.field_path,
            slot_type=slot.slot_type,
            status=status,  # type: ignore[arg-type]
            blocking_issues=issues,
            repair_hint="choose one of candidate_suggestions" if issues and suggestions else "",
            candidate_suggestions=suggestions or [],
            evidence={"filled_value": slot.filled_value},
        )


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _value_in_candidates(value: Any, candidates: list[SlotCandidate]) -> bool:
    value_key = repr(value)
    return any(repr(candidate.value) == value_key for candidate in candidates)


def _contains_forbidden(value: Any) -> bool:
    text = str(value).lower()
    return any(token in text for token in FORBIDDEN_SLOT_TOKENS)
