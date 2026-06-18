from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

import pandas as pd

from tableflows.contracts import OutputContract, RepairHint, SchemaLinkReport, TaskContract, ValidationIssue, ValidationReport


@dataclass(frozen=True)
class CSVValidationContext:
    output_path: Path
    task_contract: TaskContract
    output_contract: OutputContract
    input_profiles: dict[str, Any] | None = None
    schema_link_report: SchemaLinkReport | None = None
    generated_code_path: Path | None = None

    def read_output(self) -> pd.DataFrame:
        return pd.read_csv(self.output_path)

    def task_text_lower(self) -> str:
        return (self.task_contract.task_text or "").lower()

    def read_generated_code(self) -> str:
        if not self.generated_code_path or not self.generated_code_path.is_file():
            return ""
        return self.generated_code_path.read_text(encoding="utf-8", errors="replace")


class CSVValidator:
    name = "csv_validator"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        raise NotImplementedError

    def _report(
        self,
        passed: bool,
        *,
        issues: list[ValidationIssue] | None = None,
        warnings: list[ValidationIssue] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> ValidationReport:
        issue_list = issues or []
        hints = [issue.repair_hint for issue in issue_list if issue.repair_hint is not None]
        return ValidationReport(
            validator_name=self.name,
            passed=passed,
            blocking_issues=issue_list,
            warnings=warnings or [],
            repair_hints=hints,
            evidence=evidence or {},
        )

    def _read_or_issue(self, context: CSVValidationContext) -> tuple[pd.DataFrame | None, ValidationReport | None]:
        if not context.output_path.is_file():
            issue = ValidationIssue(
                code="missing_output_csv",
                message=f"output CSV not found: {context.output_path}",
                affected_contract_field="output_path",
                expected=str(context.output_path),
                actual=None,
                repair_hint=RepairHint(
                    failure_stage=self.name,
                    error_type="missing_output_csv",
                    affected_contract_field="output_path",
                    expected=str(context.output_path),
                    allowed_repair_scope=["output_path"],
                ),
            )
            return None, self._report(False, issues=[issue])
        try:
            return context.read_output(), None
        except Exception as exc:
            issue = ValidationIssue(
                code="unreadable_output_csv",
                message=f"cannot read output CSV: {exc!r}",
                affected_contract_field="output_path",
                expected="readable CSV",
                actual=repr(exc),
                repair_hint=RepairHint(
                    failure_stage=self.name,
                    error_type="unreadable_output_csv",
                    affected_contract_field="output_path",
                    expected="readable CSV",
                    actual=repr(exc),
                    allowed_repair_scope=["output_path"],
                ),
            )
            return None, self._report(False, issues=[issue])


def _has_any(text: str, patterns: list[str]) -> bool:
    return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in patterns)


def _mentions_aggregation(text: str) -> bool:
    if re.search(r"\bpivot\b", text, flags=re.IGNORECASE):
        return True
    if re.search(r"\baggregate\b|\baggregation\b", text, flags=re.IGNORECASE):
        return True
    aggregate_terms = r"\bsum\b|\baverage\b|\bmean\b|\bcount\b|\bmedian\b|\bmin\b|\bmax\b"
    group_context = (
        r"\bgroup(?:ed|ing)?\s+(?:by|according to)"
        r"|for each group"
        r"|within the same"
        r"|per\s+[A-Za-z0-9_. -]+"
    )
    if re.search(group_context, text, flags=re.IGNORECASE) and re.search(aggregate_terms, text, flags=re.IGNORECASE):
        return True
    return False


def _contract_has_join(task_contract: TaskContract) -> bool:
    return bool(
        task_contract.joins
        or task_contract.join_keys
        or task_contract.join_cardinality_expectation
        or task_contract.join_contracts
    )


def _contract_has_aggregation(task_contract: TaskContract) -> bool:
    return bool(task_contract.groupby_keys or task_contract.aggregation_functions or task_contract.aggregation_contracts)


def _contract_has_numeric_definition(task_contract: TaskContract) -> bool:
    return bool(
        task_contract.numeric_rules
        or task_contract.normalization_rules
        or task_contract.numeric_definition_contracts
    )


def _contract_has_fallback(task_contract: TaskContract) -> bool:
    return bool(task_contract.null_fallback_rules or task_contract.fallback_contracts)


class ContractCoverageValidator(CSVValidator):
    name = "contract_coverage"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        text = context.task_text_lower()
        issues: list[ValidationIssue] = []

        checks = [
            (
                "missing_sort_contract",
                ["sort", "top", "highest", "lowest", "ascending", "descending", "rank"],
                "sort_rules",
                bool(context.task_contract.sort_rules or context.output_contract.sort_keys),
            ),
            (
                "missing_rounding_contract",
                ["round", "decimal", "precision"],
                "rounding",
                bool(context.output_contract.rounding),
            ),
            (
                "missing_join_contract",
                ["join", "match", "merge", "corresponding", "mapping", "based on input"],
                "joins",
                _contract_has_join(context.task_contract),
            ),
            (
                "missing_aggregation_contract",
                [],
                "aggregation_functions",
                _contract_has_aggregation(context.task_contract),
            ),
            (
                "missing_numeric_definition_contract",
                ["normalize", "z-score", "z score", "standardization", "std", "min-max", "min max"],
                "numeric_rules",
                _contract_has_numeric_definition(context.task_contract),
            ),
            (
                "missing_null_fallback_contract",
                ["missing", "null", "unknown", "fallback", "fill"],
                "null_fallback_rules",
                _contract_has_fallback(context.task_contract),
            ),
        ]
        for code, keywords, field, has_contract in checks:
            mentions_family = _mentions_aggregation(text) if code == "missing_aggregation_contract" else any(keyword in text for keyword in keywords)
            if mentions_family and not has_contract:
                issues.append(
                    ValidationIssue(
                        code=code,
                        message=f"task text mentions {field}-related semantics but the public contract does not contain {field}",
                        affected_contract_field=field,
                        expected=f"public {field} extracted before acceptance",
                        actual="missing",
                        evidence={"keywords": [keyword for keyword in keywords if keyword in text], "aggregation_intent": _mentions_aggregation(text) if code == "missing_aggregation_contract" else None},
                    )
                )

        implies_columns = _has_any(
            text,
            [
                r"containing the following columns",
                r"with the following columns",
                r"output(?:ting)? .* columns",
            ],
        )
        if implies_columns and (not context.output_contract.expected_columns or not context.output_contract.exact_column_order):
            issues.append(
                ValidationIssue(
                    code="missing_exact_output_contract",
                    message="task text implies exact output columns/order but OutputContract does not provide an exact list",
                    affected_contract_field="expected_columns",
                    expected="expected_columns and exact_column_order",
                    actual={
                        "expected_columns": context.output_contract.expected_columns,
                        "exact_column_order": context.output_contract.exact_column_order,
                    },
                )
            )
        return self._report(not issues, issues=issues, evidence={"checked_text_length": len(text)})


class OutputSchemaValidator(CSVValidator):
    name = "output_schema"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        df, error = self._read_or_issue(context)
        if error:
            return error
        assert df is not None
        expected = list(context.output_contract.expected_columns)
        if not expected:
            return self._report(True, evidence={"reason": "no expected columns in output contract"})
        actual = [str(col) for col in df.columns]
        missing = [col for col in expected if col not in actual]
        extra = [col for col in actual if col not in expected]
        issues: list[ValidationIssue] = []
        if missing:
            issues.append(
                ValidationIssue(
                    code="missing_output_columns",
                    message=f"missing output columns: {missing}",
                    affected_contract_field="expected_columns",
                    expected=expected,
                    actual=actual,
                    repair_hint=RepairHint(
                        failure_stage=self.name,
                        error_type="missing_output_columns",
                        affected_contract_field="expected_columns",
                        expected=expected,
                        actual=actual,
                        allowed_repair_scope=["final_schema_projection", "column_rename"],
                    ),
                )
            )
        if extra and not context.output_contract.allowed_extra_columns:
            issues.append(
                ValidationIssue(
                    code="extra_output_columns",
                    message=f"unexpected output columns: {extra}",
                    affected_contract_field="allowed_extra_columns",
                    expected=expected,
                    actual=actual,
                    repair_hint=RepairHint(
                        failure_stage=self.name,
                        error_type="extra_output_columns",
                        affected_contract_field="allowed_extra_columns",
                        expected=expected,
                        actual=actual,
                        allowed_repair_scope=["final_schema_projection", "helper_column_removal"],
                    ),
                )
            )
        return self._report(not issues, issues=issues, evidence={"expected": expected, "actual": actual})


class ColumnOrderValidator(CSVValidator):
    name = "column_order"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        df, error = self._read_or_issue(context)
        if error:
            return error
        assert df is not None
        expected = list(context.output_contract.expected_columns)
        actual = [str(col) for col in df.columns]
        if not expected or not context.output_contract.exact_column_order:
            return self._report(True, evidence={"reason": "exact column order not required"})
        passed = actual == expected if not context.output_contract.allowed_extra_columns else actual[: len(expected)] == expected
        issue = None
        if not passed:
            issue = ValidationIssue(
                code="wrong_column_order",
                message="output column order does not match the output contract",
                affected_contract_field="exact_column_order",
                expected=expected,
                actual=actual,
                repair_hint=RepairHint(
                    failure_stage=self.name,
                    error_type="wrong_column_order",
                    affected_contract_field="exact_column_order",
                    expected=expected,
                    actual=actual,
                    allowed_repair_scope=["column_order", "final_schema_projection"],
                    forbidden_changes=["filter_logic", "join_logic", "aggregation_logic"],
                ),
            )
        return self._report(passed, issues=[issue] if issue else [], evidence={"expected": expected, "actual": actual})


class SortValidator(CSVValidator):
    name = "sort_order"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        df, error = self._read_or_issue(context)
        if error:
            return error
        assert df is not None
        rules = context.output_contract.sort_keys or context.task_contract.sort_rules
        if not rules:
            return self._report(True, evidence={"reason": "no public sort rules"})
        by: list[str] = []
        ascending: list[bool] = []
        warnings: list[ValidationIssue] = []
        for rule in rules:
            column = str(rule.get("column") or rule.get("column_name") or "")
            if not column:
                continue
            if column not in df.columns:
                warnings.append(
                    ValidationIssue(
                    code="sort_column_missing",
                    message=f"sort column is not present in final output and cannot be verified after projection: {column}",
                    severity="warning",
                    affected_contract_field="sort_keys",
                    expected=column,
                    actual=[str(col) for col in df.columns],
                    )
                )
                continue
            direction = str(rule.get("direction") or rule.get("sort_direction") or "asc").lower()
            by.append(column)
            ascending.append(not direction.startswith("desc"))
        if not by:
            return self._report(True, warnings=warnings, evidence={"reason": "sort rules could not be verified on final output"})
        sorted_df = df.sort_values(by=by, ascending=ascending, kind="mergesort", na_position="last").reset_index(drop=True)
        current = df.reset_index(drop=True)
        passed = current[by].equals(sorted_df[by])
        issue = None
        if not passed:
            issue = ValidationIssue(
                code="wrong_sort_order",
                message="output rows are not sorted according to the public sort contract",
                affected_contract_field="sort_keys",
                expected={"by": by, "ascending": ascending},
                actual="row order differs from stable sort",
                repair_hint=RepairHint(
                    failure_stage=self.name,
                    error_type="wrong_sort_order",
                    affected_contract_field="sort_keys",
                    expected={"by": by, "ascending": ascending},
                    allowed_repair_scope=["sort_direction"],
                    forbidden_changes=["schema", "join_logic", "aggregation_logic"],
                ),
            )
        return self._report(passed, issues=[issue] if issue else [], warnings=warnings, evidence={"by": by, "ascending": ascending})


class NumericRuleValidator(CSVValidator):
    name = "numeric_rules"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        df, error = self._read_or_issue(context)
        if error:
            return error
        assert df is not None
        rules = context.task_contract.numeric_rules
        if not rules:
            return self._report(True, evidence={"reason": "no numeric rules"})
        issues: list[ValidationIssue] = []
        for rule in rules:
            column = str(rule.get("column") or "")
            if not column or column not in df.columns:
                continue
            numeric = pd.to_numeric(df[column], errors="coerce")
            if numeric.isna().any() and df[column].notna().any():
                issues.append(
                    ValidationIssue(
                        code="non_numeric_values",
                        message=f"column has non-numeric values: {column}",
                        affected_contract_field="numeric_rules",
                        expected="numeric parseable values",
                        actual={"column": column, "bad_count": int(numeric.isna().sum())},
                        repair_hint=RepairHint(
                            failure_stage=self.name,
                            error_type="non_numeric_values",
                            affected_contract_field="numeric_rules",
                            expected="numeric parseable values",
                            actual={"column": column},
                            allowed_repair_scope=["numeric_definition"],
                        ),
                    )
                )
            min_value = rule.get("min")
            max_value = rule.get("max")
            if min_value is not None and (numeric.dropna() < float(min_value)).any():
                issues.append(
                    ValidationIssue(
                        code="numeric_below_min",
                        message=f"column has values below minimum: {column}",
                        affected_contract_field="numeric_rules",
                        expected={column: {"min": min_value}},
                        actual={"observed_min": float(numeric.min())},
                    )
                )
            if max_value is not None and (numeric.dropna() > float(max_value)).any():
                issues.append(
                    ValidationIssue(
                        code="numeric_above_max",
                        message=f"column has values above maximum: {column}",
                        affected_contract_field="numeric_rules",
                        expected={column: {"max": max_value}},
                        actual={"observed_max": float(numeric.max())},
                    )
                )
        return self._report(not issues, issues=issues)


class RoundingValidator(CSVValidator):
    name = "rounding"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        if not context.output_contract.rounding:
            return self._report(True, evidence={"reason": "no rounding rules"})
        if not context.output_path.is_file():
            _, error = self._read_or_issue(context)
            assert error is not None
            return error
        raw_df = pd.read_csv(context.output_path, dtype=str, keep_default_na=False)
        issues: list[ValidationIssue] = []
        for column, decimals in context.output_contract.rounding.items():
            if column not in raw_df.columns:
                continue
            bad_examples = []
            for value in raw_df[column].dropna().astype(str):
                text = value.strip()
                if text == "":
                    continue
                if "e" in text.lower():
                    continue
                fractional = text.split(".", 1)[1] if "." in text else ""
                if len(fractional) > int(decimals):
                    bad_examples.append(text)
                    if len(bad_examples) >= 5:
                        break
            if bad_examples:
                issues.append(
                    ValidationIssue(
                        code="rounding_too_many_decimals",
                        message=f"column has values with too many decimal places: {column}",
                        affected_contract_field="rounding",
                        expected={column: decimals},
                        actual={"examples": bad_examples},
                        repair_hint=RepairHint(
                            failure_stage=self.name,
                            error_type="rounding_too_many_decimals",
                            affected_contract_field="rounding",
                            expected={column: decimals},
                            actual={"examples": bad_examples},
                            allowed_repair_scope=["rounding"],
                        ),
                    )
                )
        return self._report(not issues, issues=issues)


class NullSanityValidator(CSVValidator):
    name = "null_sanity"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        df, error = self._read_or_issue(context)
        if error:
            return error
        assert df is not None
        required = context.output_contract.required_non_null_columns
        if not required:
            return self._report(True, evidence={"reason": "no required non-null columns"})
        issues: list[ValidationIssue] = []
        for column in required:
            if column not in df.columns:
                continue
            null_count = int(df[column].isna().sum())
            if null_count:
                issues.append(
                    ValidationIssue(
                        code="unexpected_nulls",
                        message=f"required output column contains nulls: {column}",
                        affected_contract_field="required_non_null_columns",
                        expected={column: "non-null"},
                        actual={column: null_count},
                        repair_hint=RepairHint(
                            failure_stage=self.name,
                            error_type="unexpected_nulls",
                            affected_contract_field="required_non_null_columns",
                            expected={column: "non-null"},
                            actual={column: null_count},
                            allowed_repair_scope=["fallback_semantics"],
                        ),
                    )
                )
        return self._report(not issues, issues=issues)


class JoinCardinalityValidator(CSVValidator):
    name = "join_cardinality"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        df, error = self._read_or_issue(context)
        if error:
            return error
        assert df is not None
        expectation = context.task_contract.join_cardinality_expectation
        if not expectation:
            return self._report(True, evidence={"reason": "no join cardinality expectation"})
        output_rows = len(df)
        left_rows = expectation.get("left_rows")
        right_rows = expectation.get("right_rows")
        join_type = str(expectation.get("join_type") or "").lower()
        right_key_unique = bool(expectation.get("right_key_unique"))
        left_key_unique = bool(expectation.get("left_key_unique"))
        issues: list[ValidationIssue] = []

        if left_rows is not None and right_rows is not None:
            upper = int(left_rows) * int(right_rows)
            if output_rows > upper:
                issues.append(self._issue("join_exceeds_cartesian_bound", output_rows, f"<= {upper}", expectation))
        if join_type == "left" and left_rows is not None:
            if output_rows < int(left_rows):
                issues.append(self._issue("left_join_lost_left_rows", output_rows, f">= {left_rows}", expectation))
            if right_key_unique and output_rows != int(left_rows):
                issues.append(self._issue("left_join_unique_right_row_mismatch", output_rows, f"== {left_rows}", expectation))
        if join_type == "inner" and left_rows is not None and right_rows is not None and (left_key_unique or right_key_unique):
            upper = min(int(left_rows), int(right_rows))
            if output_rows > upper:
                issues.append(self._issue("inner_join_unique_key_too_many_rows", output_rows, f"<= {upper}", expectation))
        return self._report(not issues, issues=issues, evidence={"output_rows": output_rows, "expectation": expectation})

    def _issue(self, code: str, actual_rows: int, expected: str, expectation: dict[str, Any]) -> ValidationIssue:
        return ValidationIssue(
            code=code,
            message=f"join output row count violated public cardinality rule: {code}",
            affected_contract_field="join_cardinality_expectation",
            expected=expected,
            actual=actual_rows,
            evidence={"expectation": expectation},
            repair_hint=RepairHint(
                failure_stage=self.name,
                error_type=code,
                affected_contract_field="join_cardinality_expectation",
                expected=expected,
                actual=actual_rows,
                allowed_repair_scope=["join_keys", "join_type", "deduplicate_right_keys"],
            ),
        )


class TopKSortValidator(CSVValidator):
    name = "topk_sort"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        text = context.task_text_lower()
        if not _has_any(text, [r"\btop\s+\d+", r"\btop-k\b", r"highest", r"lowest", r"largest", r"smallest"]):
            return self._report(True, evidence={"reason": "no top-k language"})
        rules = context.output_contract.sort_keys or context.task_contract.sort_rules
        if not rules:
            issue = ValidationIssue(
                code="topk_without_sort_contract",
                message="task mentions top/highest/lowest semantics but no public sort/top-k contract is available",
                affected_contract_field="sort_rules",
                expected="sort/top-k contract before accepting output",
                actual="missing",
            )
            return self._report(False, issues=[issue])
        df, error = self._read_or_issue(context)
        if error:
            return error
        assert df is not None
        match = re.search(r"\btop\s+(\d+)", text)
        if match and len(df) > int(match.group(1)):
            issue = ValidationIssue(
                code="topk_row_count_exceeds_k",
                message="output row count exceeds public top-k bound",
                affected_contract_field="row_order_requirement",
                expected=f"<= {match.group(1)} rows",
                actual=len(df),
                repair_hint=RepairHint(
                    failure_stage=self.name,
                    error_type="topk_row_count_exceeds_k",
                    affected_contract_field="row_order_requirement",
                    expected=f"<= {match.group(1)} rows",
                    actual=len(df),
                    allowed_repair_scope=["sort_direction"],
                    forbidden_changes=["join_logic", "aggregation_logic", "numeric_definition"],
                ),
            )
            return self._report(False, issues=[issue])
        return self._report(True, evidence={"sort_rules": rules, "rows": len(df)})


class NumericDefinitionValidator(CSVValidator):
    name = "numeric_definition"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        text = context.task_text_lower()
        issues: list[ValidationIssue] = []
        numeric_rules = context.task_contract.numeric_rules + context.task_contract.normalization_rules
        rich_methods = [contract.method for contract in context.task_contract.numeric_definition_contracts]
        methods = " ".join(
            [str(rule.get("method") or rule.get("type") or rule.get("operation") or "") for rule in numeric_rules]
            + rich_methods
        ).lower()
        if _has_any(text, [r"z-score", r"z score", r"standardization", r"\bstd\b"]) and "z" not in methods and "standard" not in methods:
            issues.append(
                ValidationIssue(
                    code="missing_zscore_numeric_definition",
                    message="task mentions z-score/std semantics but numeric contract does not define z-score standardization",
                    affected_contract_field="numeric_rules",
                    expected="numeric rule with method=z_score or equivalent",
                    actual=numeric_rules,
                )
            )
        if _has_any(text, [r"min-max", r"min max"]) and "min" not in methods:
            issues.append(
                ValidationIssue(
                    code="missing_minmax_numeric_definition",
                    message="task mentions min-max normalization but numeric contract does not define min-max semantics",
                    affected_contract_field="numeric_rules",
                    expected="numeric rule with method=min_max or equivalent",
                    actual=numeric_rules,
                )
            )
        return self._report(
            not issues,
            issues=issues,
            evidence={
                "numeric_rule_count": len(numeric_rules),
                "numeric_definition_contract_count": len(context.task_contract.numeric_definition_contracts),
                "methods": methods,
            },
        )


class AggregationContractValidator(CSVValidator):
    name = "aggregation_contract"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        text = context.task_text_lower()
        if not _mentions_aggregation(text):
            return self._report(True, evidence={"reason": "no aggregation language"})
        if _contract_has_aggregation(context.task_contract):
            return self._report(
                True,
                evidence={
                    "groupby_keys": context.task_contract.groupby_keys,
                    "aggregations": context.task_contract.aggregation_functions,
                    "aggregation_contract_count": len(context.task_contract.aggregation_contracts),
                },
            )
        issue = ValidationIssue(
            code="aggregation_semantics_missing_contract",
            message="task mentions aggregation/grouping semantics but no public aggregation contract is available",
            affected_contract_field="aggregation_functions",
            expected="groupby_keys and aggregation_functions",
            actual={"groupby_keys": context.task_contract.groupby_keys, "aggregation_functions": context.task_contract.aggregation_functions},
        )
        return self._report(False, issues=[issue])


class JoinKeyCoverageValidator(CSVValidator):
    name = "join_key_coverage"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        text = context.task_text_lower()
        if not _has_any(text, [r"\bjoin\b", r"\bmatch", r"\bmerge\b", r"corresponding", r"mapping table", r"based on input"]):
            return self._report(True, evidence={"reason": "no join/mapping language"})
        if _contract_has_join(context.task_contract):
            return self._report(
                True,
                evidence={
                    "joins": context.task_contract.joins,
                    "join_keys": context.task_contract.join_keys,
                    "join_contract_count": len(context.task_contract.join_contracts),
                },
            )
        issue = ValidationIssue(
            code="join_key_semantics_missing_contract",
            message="task mentions join/match/merge/mapping semantics but no public join key contract is available",
            affected_contract_field="joins",
            expected="joins or join_keys before accepting output",
            actual={"joins": context.task_contract.joins, "join_keys": context.task_contract.join_keys},
        )
        return self._report(False, issues=[issue])


class FallbackSemanticsValidator(CSVValidator):
    name = "fallback_semantics"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        text = context.task_text_lower()
        if not _has_any(text, [r"missing", r"\bnull\b", r"unknown", r"fallback", r"fill(?:ed)?"]):
            return self._report(True, evidence={"reason": "no fallback language"})
        if _contract_has_fallback(context.task_contract):
            return self._report(
                True,
                evidence={
                    "null_fallback_rules": context.task_contract.null_fallback_rules,
                    "fallback_contract_count": len(context.task_contract.fallback_contracts),
                },
            )
        issue = ValidationIssue(
            code="fallback_semantics_missing_contract",
            message="task mentions missing/null/fallback behavior but no public fallback contract is available",
            affected_contract_field="null_fallback_rules",
            expected="null_fallback_rules before accepting output",
            actual=context.task_contract.null_fallback_rules,
        )
        return self._report(False, issues=[issue])


class DuplicateKeyPolicyValidator(CSVValidator):
    name = "duplicate_key_policy"

    def validate(self, context: CSVValidationContext) -> ValidationReport:
        if not _contract_has_join(context.task_contract):
            return self._report(True, evidence={"reason": "no join contract"})
        has_policy = bool(context.task_contract.join_cardinality_expectation)
        for join in context.task_contract.joins:
            has_policy = has_policy or any(key in join for key in ("validate", "duplicate_policy", "right_key_unique", "left_key_unique"))
        if has_policy:
            return self._report(True, evidence={"join_cardinality_expectation": context.task_contract.join_cardinality_expectation})
        warning = ValidationIssue(
            code="join_duplicate_policy_missing",
            message="join contract exists but does not specify duplicate-key/cardinality policy",
            severity="warning",
            affected_contract_field="join_cardinality_expectation",
            expected="duplicate-key/cardinality policy",
            actual="missing",
        )
        return self._report(True, warnings=[warning], evidence={"reason": "policy missing but not blocking without public duplicate requirement"})


DEFAULT_CSV_VALIDATORS: tuple[type[CSVValidator], ...] = (
    ContractCoverageValidator,
    OutputSchemaValidator,
    ColumnOrderValidator,
    SortValidator,
    TopKSortValidator,
    NumericRuleValidator,
    NumericDefinitionValidator,
    AggregationContractValidator,
    JoinKeyCoverageValidator,
    FallbackSemanticsValidator,
    DuplicateKeyPolicyValidator,
    RoundingValidator,
    NullSanityValidator,
    JoinCardinalityValidator,
)


def run_csv_validators(
    output_path: str | Path,
    task_contract: TaskContract,
    output_contract: OutputContract,
    *,
    validators: list[CSVValidator] | None = None,
    input_profiles: dict[str, Any] | None = None,
    schema_link_report: SchemaLinkReport | None = None,
    generated_code_path: str | Path | None = None,
) -> list[ValidationReport]:
    context = CSVValidationContext(
        output_path=Path(output_path),
        task_contract=task_contract,
        output_contract=output_contract,
        input_profiles=input_profiles,
        schema_link_report=schema_link_report,
        generated_code_path=Path(generated_code_path) if generated_code_path else None,
    )
    active = validators or [validator_cls() for validator_cls in DEFAULT_CSV_VALIDATORS]
    return [validator.validate(context) for validator in active]
