from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pandas as pd

from tableflows.agent_runtime.operation_plan import OperationPlan, OperationPlanValidationReport, OperationPlanStep
from tableflows.contracts import OutputContract, TaskContract, ValidationIssue


FORBIDDEN_PLAN_TOKENS = (
    "gold",
    "eval.py",
    "answer",
    "ground_truth",
    "hidden",
    "solution",
    "..",
    "://",
)

SUPPORTED_OPS = {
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
}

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


class OperationPlanValidator:
    def __init__(
        self,
        *,
        raw_dir: str | Path | None = None,
        task_contract: TaskContract | None = None,
        output_contract: OutputContract | None = None,
    ) -> None:
        self.raw_dir = Path(raw_dir) if raw_dir else None
        self.task_contract = task_contract or TaskContract()
        self.output_contract = output_contract or OutputContract()

    def validate(self, plan: OperationPlan) -> OperationPlanValidationReport:
        issues: list[ValidationIssue] = []
        warnings: list[ValidationIssue] = []
        missing_fields: list[str] = []
        repairs: list[str] = []
        input_columns = self._load_input_columns(plan, issues)
        produced_columns: dict[str, set[str]] = {}
        ref_aliases: dict[str, str] = {}
        seen_step_ids: set[str] = set()
        last_output_ref = ""

        for step in plan.operations:
            if step.step_id in seen_step_ids:
                issues.append(self._issue("duplicate_step_id", f"Duplicate step_id: {step.step_id}", "operations"))
                continue
            seen_step_ids.add(step.step_id)
            if step.op not in SUPPORTED_OPS:
                issues.append(self._issue("unsupported_operation", f"Unsupported operation: {step.op}", step.step_id, actual=step.op))
                continue
            if step.op in {"run_python_cell", "custom_python", "freeform_python"}:
                issues.append(self._issue("freeform_python_forbidden", "OperationPlan cannot include freeform Python steps.", step.step_id))
                continue
            self._check_payload_safety(step.model_dump(mode="json"), f"operation:{step.step_id}", issues)
            resolved_inputs = [ref_aliases.get(ref, ref) for ref in step.input_refs]
            for ref in resolved_inputs:
                if ref not in input_columns and ref not in produced_columns and ref != "":
                    issues.append(self._issue("unknown_input_ref", f"Unknown input_ref: {ref}", step.step_id, actual=ref))
            output_columns = self._infer_step_output_columns(step, resolved_inputs, input_columns, produced_columns, issues, warnings)
            if step.output_ref:
                produced_columns[step.output_ref] = output_columns
                last_output_ref = step.output_ref
            if step.op == "read_csv" and step.output_ref:
                path = str(step.parameters.get("path") or (step.input_refs[0] if step.input_refs else ""))
                if path:
                    ref_aliases[step.output_ref] = path

        expected_columns = self.output_contract.expected_columns or plan.final_projection
        if self.output_contract.projection_contract and self.output_contract.projection_contract.expected_columns:
            expected_columns = list(self.output_contract.projection_contract.expected_columns)
        if expected_columns and plan.final_projection and list(plan.final_projection) != list(expected_columns):
            issues.append(
                self._issue(
                    "final_projection_contract_mismatch",
                    "OperationPlan final_projection does not match OutputContract.",
                    "final_projection",
                    expected=expected_columns,
                    actual=plan.final_projection,
                )
            )
        final_ref = self._final_ref(plan, last_output_ref)
        final_columns = produced_columns.get(final_ref) or input_columns.get(final_ref) or set()
        if plan.final_projection:
            missing = [col for col in plan.final_projection if col not in final_columns]
            if missing:
                issues.append(
                    self._issue(
                        "final_projection_missing_columns",
                        "Final projection references columns not present at final step.",
                        "final_projection",
                        expected=plan.final_projection,
                        actual={"missing": missing, "available": sorted(final_columns)},
                    )
                )
                missing_fields.extend(f"final_projection.{col}" for col in missing)
        if not plan.operations:
            issues.append(self._issue("empty_plan", "OperationPlan contains no operations.", "operations"))
        if not final_ref:
            issues.append(self._issue("final_output_unreachable", "No final output ref is reachable.", "operations"))
        self._check_payload_safety({"input_files": plan.input_files, "output_path": plan.output_path}, "plan", issues)
        return OperationPlanValidationReport(
            valid=not issues,
            blocking_issues=issues,
            missing_fields=missing_fields,
            ambiguity_warnings=warnings,
            suggested_repairs=repairs,
            evidence={
                "input_files": sorted(input_columns),
                "produced_refs": sorted(produced_columns),
                "final_ref": final_ref,
                "final_columns": sorted(final_columns),
            },
        )

    def _load_input_columns(self, plan: OperationPlan, issues: list[ValidationIssue]) -> dict[str, set[str]]:
        columns: dict[str, set[str]] = {}
        files = set(plan.input_files)
        files.update(item.path for item in plan.inputs)
        for step in plan.operations:
            if step.op == "read_csv":
                path = str(step.parameters.get("path") or (step.input_refs[0] if step.input_refs else ""))
                if path:
                    files.add(path)
        for file_name in sorted(files):
            if self._unsafe_text(file_name):
                issues.append(self._issue("forbidden_input_path", "Input path contains forbidden token.", "input_files", actual=file_name))
                continue
            if Path(file_name).is_absolute() or "/" in file_name or "\\" in file_name:
                issues.append(self._issue("non_public_input_path", "Input path must be a public file name, not a path.", "input_files", actual=file_name))
                continue
            if self.raw_dir:
                path = self.raw_dir / file_name
                if not path.is_file():
                    issues.append(self._issue("missing_public_input", f"Public input file is missing: {file_name}", "input_files", actual=file_name))
                    continue
                try:
                    columns[file_name] = {str(col) for col in pd.read_csv(path, nrows=0).columns}
                except Exception as exc:
                    issues.append(self._issue("input_schema_read_failed", f"Could not read public input schema: {file_name}", "input_files", actual=repr(exc)))
            else:
                columns[file_name] = set()
        return columns

    def _infer_step_output_columns(
        self,
        step: OperationPlanStep,
        input_refs: list[str],
        input_columns: dict[str, set[str]],
        produced_columns: dict[str, set[str]],
        issues: list[ValidationIssue],
        warnings: list[ValidationIssue],
    ) -> set[str]:
        def cols(ref: str) -> set[str]:
            return set(produced_columns.get(ref) or input_columns.get(ref) or set())

        if step.op == "read_csv":
            path = str(step.parameters.get("path") or (input_refs[0] if input_refs else ""))
            return cols(path)
        if step.op == "join":
            left_ref = str(step.parameters.get("left_path") or (input_refs[0] if input_refs else ""))
            right_ref = str(step.parameters.get("right_path") or (input_refs[1] if len(input_refs) > 1 else ""))
            left_cols = cols(left_ref)
            right_cols = cols(right_ref)
            self._require_columns(step, left_cols, self._list_param(step, "left_key"), "left_key", issues)
            self._require_columns(step, right_cols, self._list_param(step, "right_key"), "right_key", issues)
            return set(left_cols) | set(right_cols)
        if not input_refs:
            issues.append(self._issue("missing_input_ref", f"{step.op} step needs an input_ref.", step.step_id))
            return set()
        source_cols = cols(input_refs[0])
        if step.op in {"filter"}:
            self._check_condition_columns(step, source_cols, issues)
            return set(source_cols)
        if step.op in {"sort"}:
            self._require_columns(step, source_cols, self._list_param(step, "keys"), "keys", issues)
            return set(source_cols)
        if step.op == "projection":
            columns = [str(col) for col in step.parameters.get("columns") or []]
            self._require_columns(step, source_cols, columns, "columns", issues)
            return set(columns)
        if step.op == "rename_columns":
            mapping = {str(k): str(v) for k, v in (step.parameters.get("mapping") or {}).items()}
            self._require_columns(step, source_cols, list(mapping), "mapping", issues)
            collisions = [
                target
                for source, target in mapping.items()
                if target in source_cols and target not in mapping
            ]
            if collisions:
                issues.append(
                    self._issue(
                        "rename_target_collision",
                        "rename_columns would create duplicate column names.",
                        f"{step.step_id}.mapping",
                        expected="rename target must not already exist unless that column is also renamed away",
                        actual={"collisions": collisions, "available": sorted(source_cols)},
                    )
                )
            out = set(source_cols)
            out.difference_update(mapping)
            out.update(mapping.values())
            return out
        if step.op == "derive_column":
            column = str(step.parameters.get("column") or "")
            expression = str(step.parameters.get("expression") or "")
            if not column:
                issues.append(self._issue("derive_column_missing_target", "derive_column missing target column.", step.step_id))
            if not expression:
                issues.append(self._issue("derive_column_missing_expression", "derive_column missing expression.", step.step_id))
            if self._unsafe_expression(expression):
                issues.append(self._issue("derive_column_unsafe_expression", "derive_column expression contains forbidden tokens.", step.step_id, actual=expression[:240]))
            self._require_columns(step, source_cols, self._expression_columns(expression), "expression", issues)
            out = set(source_cols)
            if column:
                out.add(column)
            return out
        if step.op == "fillna":
            columns = [str(col) for col in step.parameters.get("columns") or []]
            if columns:
                self._require_columns(step, source_cols, columns, "columns", issues)
            return set(source_cols)
        if step.op == "groupwise_mode_fill":
            group_keys = self._list_param(step, "group_keys")
            if not group_keys:
                issues.append(self._issue("missing_required_plan_field", "groupwise_mode_fill missing group_keys.", f"{step.step_id}.group_keys"))
            required = list(group_keys)
            target = str(step.parameters.get("target_column") or "")
            if not target:
                issues.append(self._issue("missing_required_plan_field", "groupwise_mode_fill missing target_column.", f"{step.step_id}.target_column"))
            if target:
                required.append(target)
            self._require_columns(step, source_cols, required, "groupwise_mode_fill", issues)
            return set(source_cols)
        if step.op == "groupby_aggregate":
            keys = self._list_param(step, "keys")
            self._require_columns(step, source_cols, keys, "keys", issues)
            out = set(keys)
            for agg in step.parameters.get("aggregations") or []:
                col = str(agg.get("column") or "")
                out_col = str(agg.get("output_column") or col)
                if col:
                    self._require_columns(step, source_cols, [col], "aggregation.column", issues)
                if out_col:
                    out.add(out_col)
            return out
        if step.op == "write_csv":
            return set(source_cols)
        warnings.append(self._issue("unknown_output_schema", f"Could not infer output columns for {step.op}.", step.step_id, severity="warning"))
        return set(source_cols)

    def _final_ref(self, plan: OperationPlan, last_output_ref: str) -> str:
        for step in reversed(plan.operations):
            if step.op == "write_csv" and step.input_refs:
                return step.input_refs[0]
        return last_output_ref

    @staticmethod
    def _list_param(step: OperationPlanStep, name: str) -> list[str]:
        value = step.parameters.get(name)
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item) for item in value]
        return [str(value)]

    def _require_columns(
        self,
        step: OperationPlanStep,
        available: set[str],
        required: list[str],
        field: str,
        issues: list[ValidationIssue],
    ) -> None:
        if not required:
            issues.append(self._issue("missing_required_plan_field", f"{step.op} missing {field}.", f"{step.step_id}.{field}"))
            return
        missing = [col for col in required if col not in available]
        if missing:
            issues.append(
                self._issue(
                    "missing_input_column",
                    f"{step.op} references missing columns.",
                    f"{step.step_id}.{field}",
                    expected=required,
                    actual={"missing": missing, "available": sorted(available)},
                )
            )

    def _check_condition_columns(self, step: OperationPlanStep, available: set[str], issues: list[ValidationIssue]) -> None:
        condition = str(step.parameters.get("condition") or "")
        if not condition:
            issues.append(self._issue("filter_missing_condition", "filter missing condition.", step.step_id))
            return
        if self._unsafe_expression(condition):
            issues.append(self._issue("filter_unsafe_condition", "filter condition contains forbidden tokens.", step.step_id, actual=condition[:240]))
        referenced = set(re.findall(r"`([^`]+)`", condition))
        if not referenced:
            tokens = re.findall(r"\b[A-Za-z_][A-Za-z0-9_.]*\b", condition)
            skip = {"and", "or", "not", "in", "True", "False", "None", "is", "nan", "NaN"}
            referenced = {tok for tok in tokens if tok in available and tok not in skip}
        if referenced:
            self._require_columns(step, available, sorted(referenced), "condition", issues)

    @staticmethod
    def _expression_columns(expression: str) -> list[str]:
        columns: list[str] = []
        for pattern in [r"__df__\[['\"]([^'\"]+)['\"]\]"]:
            columns.extend(re.findall(pattern, expression))
        return sorted(set(columns))

    def _check_payload_safety(self, payload: Any, affected: str, issues: list[ValidationIssue]) -> None:
        text = str(payload)
        if self._unsafe_text(text):
            issues.append(self._issue("forbidden_plan_reference", "Plan payload contains forbidden benchmark-only reference.", affected, actual=text[:240]))

    @staticmethod
    def _unsafe_text(text: str) -> bool:
        lowered = text.lower()
        return any(token in lowered for token in FORBIDDEN_PLAN_TOKENS)

    @staticmethod
    def _unsafe_expression(expression: str) -> bool:
        lowered = expression.lower()
        return any(token.lower() in lowered for token in UNSAFE_EXPRESSION_TOKENS) or any(token in lowered for token in FORBIDDEN_PLAN_TOKENS)

    @staticmethod
    def _issue(
        code: str,
        message: str,
        affected: str,
        *,
        expected: Any = None,
        actual: Any = None,
        severity: str = "error",
    ) -> ValidationIssue:
        return ValidationIssue(
            code=code,
            message=message,
            severity=severity,  # type: ignore[arg-type]
            affected_contract_field=affected,
            expected=expected,
            actual=actual,
        )
