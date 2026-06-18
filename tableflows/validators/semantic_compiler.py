from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pandas as pd

from tableflows.contracts import OutputContract, RepairHint, TaskContract, ValidationIssue, ValidationReport


class SemanticCheckCompiler:
    def __init__(
        self,
        *,
        dataset_root: str | Path | None = None,
        task_id: str = "",
        require_provenance: bool = False,
    ) -> None:
        self.dataset_root = Path(dataset_root) if dataset_root else None
        self.task_id = task_id
        self.require_provenance = require_provenance

    def compile_and_run(
        self,
        *,
        output_path: str | Path,
        task_contract: TaskContract,
        output_contract: OutputContract,
        provenance_path: str | Path | None = None,
    ) -> list[ValidationReport]:
        output = Path(output_path)
        reports = [
            self._check_provenance(provenance_path),
            self._check_projection(output, output_contract),
            self._check_sort(output, task_contract, output_contract, provenance_path),
            self._check_numeric_definition(output, task_contract),
            self._check_aggregation(output, task_contract),
            self._check_join_contract(task_contract),
            self._check_fallback(output, task_contract, provenance_path),
        ]
        return reports

    def _read_output(self, output_path: Path) -> pd.DataFrame | None:
        if not output_path.is_file():
            return None
        try:
            return pd.read_csv(output_path)
        except Exception:
            return None

    def _read_provenance(self, provenance_path: str | Path | None) -> dict[str, Any]:
        if not provenance_path:
            return {}
        path = Path(provenance_path)
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _report(self, name: str, issues: list[ValidationIssue] | None = None, warnings: list[ValidationIssue] | None = None, evidence: dict[str, Any] | None = None) -> ValidationReport:
        issue_list = issues or []
        return ValidationReport(
            validator_name=name,
            passed=not issue_list,
            blocking_issues=issue_list,
            warnings=warnings or [],
            repair_hints=[issue.repair_hint for issue in issue_list if issue.repair_hint is not None],
            evidence=evidence or {},
        )

    def _check_provenance(self, provenance_path: str | Path | None) -> ValidationReport:
        provenance = self._read_provenance(provenance_path)
        required = [
            "input_files_read",
            "columns_used",
            "joins_performed",
            "groupby_keys",
            "aggregation_functions",
            "numeric_formulas",
            "sort_keys",
            "top_k",
            "final_projection_columns",
            "output_path",
        ]
        missing = [key for key in required if key not in provenance]
        support_families: list[str] = []
        if provenance and not provenance.get("synthesized"):
            if provenance.get("joins_performed"):
                support_families.append("join")
            if provenance.get("groupby_keys") or provenance.get("aggregation_functions"):
                support_families.append("aggregation")
            if provenance.get("numeric_formulas"):
                support_families.append("numeric")
            if provenance.get("sort_keys"):
                support_families.append("sort")
            if provenance.get("fallbacks") or provenance.get("fallback_values"):
                support_families.append("fallback")
            if provenance.get("final_projection_columns"):
                support_families.append("projection")
        if missing and self.require_provenance:
            issue = ValidationIssue(
                code="missing_required_provenance_fields",
                message="execution provenance sidecar is missing required audit fields",
                affected_contract_field="provenance",
                expected=required,
                actual=missing,
            )
            return self._report("semantic_provenance", [issue], evidence={"provenance_path": str(provenance_path or "")})
        warnings = []
        if missing:
            warnings.append(
                ValidationIssue(
                    code="missing_optional_provenance_fields",
                    message="execution provenance sidecar is missing; semantic checks will rely on contracts/output only",
                    severity="warning",
                    affected_contract_field="provenance",
                    expected=required,
                    actual=missing,
                )
            )
        return self._report(
            "semantic_provenance",
            warnings=warnings,
            evidence={
                "provenance_present": bool(provenance),
                "provenance_synthesized": bool(provenance.get("synthesized")),
                "missing": missing,
                "provenance_support_families": support_families,
            },
        )

    def _check_projection(self, output_path: Path, output_contract: OutputContract) -> ValidationReport:
        df = self._read_output(output_path)
        if df is None or not output_contract.projection_contract:
            return self._report("semantic_projection", evidence={"compiled": False})
        projection = output_contract.projection_contract
        expected = projection.expected_columns or output_contract.expected_columns
        if not expected:
            return self._report("semantic_projection", evidence={"compiled": False, "reason": "no exact projection"})
        actual = [str(col) for col in df.columns]
        if actual != expected:
            issue = ValidationIssue(
                code="semantic_projection_mismatch",
                message="final output columns/order do not match ProjectionContract",
                affected_contract_field="projection_contract",
                expected=expected,
                actual=actual,
                repair_hint=RepairHint(
                    failure_stage="semantic_projection",
                    error_type="semantic_projection_mismatch",
                    affected_contract_field="projection_contract",
                    expected=expected,
                    actual=actual,
                    allowed_repair_scope=["final_projection_fix"],
                ),
            )
            return self._report("semantic_projection", [issue], evidence={"compiled": True})
        return self._report("semantic_projection", evidence={"compiled": True})

    def _check_sort(
        self,
        output_path: Path,
        task_contract: TaskContract,
        output_contract: OutputContract,
        provenance_path: str | Path | None,
    ) -> ValidationReport:
        df = self._read_output(output_path)
        provenance = self._read_provenance(provenance_path)
        contracts = task_contract.sort_contracts
        sort_keys = output_contract.sort_keys or task_contract.sort_rules
        if not sort_keys and contracts:
            sort_keys = contracts[0].sort_keys
        if not sort_keys:
            return self._report("semantic_sort", evidence={"compiled": False})
        if df is None:
            return self._report("semantic_sort", evidence={"compiled": False, "reason": "unreadable output"})
        visible = [rule for rule in sort_keys if str(rule.get("column") or "") in df.columns]
        hidden = [rule for rule in sort_keys if str(rule.get("column") or "") and str(rule.get("column")) not in df.columns]
        provenance_sort_keys = provenance.get("sort_keys") or []
        provenance_key_pairs = {
            (
                str(rule.get("column") or ""),
                "desc" if str(rule.get("direction") or "asc").lower().startswith("desc") else "asc",
            )
            for rule in provenance_sort_keys
            if isinstance(rule, dict)
        }
        missing_hidden = [
            rule
            for rule in hidden
            if (
                str(rule.get("column") or ""),
                "desc" if str(rule.get("direction") or "asc").lower().startswith("desc") else "asc",
            )
            not in provenance_key_pairs
        ]
        if missing_hidden:
            issue = ValidationIssue(
                code="sort_before_projection_evidence_missing",
                message="sort key is projected away and no provenance proves sort-before-projection",
                affected_contract_field="sort_contracts",
                expected=missing_hidden,
                actual=provenance_sort_keys,
            )
            return self._report("semantic_sort", [issue], evidence={"compiled": True, "hidden_sort_keys": hidden})
        if visible:
            by = [str(rule.get("column")) for rule in visible]
            ascending = [not str(rule.get("direction") or "asc").lower().startswith("desc") for rule in visible]
            expected = df.sort_values(by=by, ascending=ascending, kind="mergesort", na_position="last").reset_index(drop=True)
            if not df.reset_index(drop=True)[by].equals(expected[by]):
                issue = ValidationIssue(
                    code="semantic_sort_mismatch",
                    message="output violates SortContract visible key monotonicity",
                    affected_contract_field="sort_contracts",
                    expected={"by": by, "ascending": ascending},
                    actual="row order mismatch",
                    repair_hint=RepairHint(
                        failure_stage="semantic_sort",
                        error_type="semantic_sort_mismatch",
                        affected_contract_field="sort_contracts",
                        expected={"by": by, "ascending": ascending},
                        actual="row order mismatch",
                        allowed_repair_scope=["sort_key_or_direction_fix"],
                    ),
                )
                return self._report("semantic_sort", [issue], evidence={"compiled": True})
        return self._report("semantic_sort", evidence={"compiled": True, "visible_keys": visible, "hidden_keys": hidden})

    def _check_numeric_definition(self, output_path: Path, task_contract: TaskContract) -> ValidationReport:
        df = self._read_output(output_path)
        if df is None:
            return self._report("semantic_numeric_definition", evidence={"compiled": False})
        issues: list[ValidationIssue] = []
        compiled = 0
        for contract in task_contract.numeric_definition_contracts:
            if contract.contract_ambiguous or contract.contract_incomplete:
                issues.append(
                    ValidationIssue(
                        code="numeric_contract_ambiguous",
                        message="numeric definition contract is incomplete or ambiguous",
                        affected_contract_field="numeric_definition_contracts",
                        expected="complete evidence-backed numeric definition",
                        actual=contract.model_dump(mode="json"),
                    )
                )
                continue
            col = contract.output_column or contract.source_column
            if col not in df.columns:
                continue
            compiled += 1
            values = pd.to_numeric(df[col], errors="coerce").dropna()
            if contract.method == "min_max" and len(values):
                lo = float(values.min())
                hi = float(values.max())
                if lo < -1e-9 or hi > 1.0 + 1e-9:
                    issues.append(
                        ValidationIssue(
                            code="minmax_output_out_of_range",
                            message="min-max normalized output is outside expected range",
                            affected_contract_field="numeric_definition_contracts",
                            expected="[0, 1]",
                            actual={"min": lo, "max": hi},
                        )
                    )
            if contract.method == "z_score" and len(values) > 1:
                ddof = int(contract.parameters.get("ddof", 0))
                mean = float(values.mean())
                std = float(values.std(ddof=ddof))
                if abs(mean) > 0.05 or (not math.isclose(std, 1.0, rel_tol=0.05, abs_tol=0.05)):
                    issues.append(
                        ValidationIssue(
                            code="zscore_definition_mismatch",
                            message="z-score output does not have expected mean/std under contract ddof",
                            affected_contract_field="numeric_definition_contracts",
                            expected={"mean": 0, "std": 1, "ddof": ddof},
                            actual={"mean": mean, "std": std},
                            repair_hint=RepairHint(
                                failure_stage="semantic_numeric_definition",
                                error_type="zscore_definition_mismatch",
                                affected_contract_field="numeric_definition_contracts",
                                expected={"ddof": ddof},
                                actual={"mean": mean, "std": std},
                                allowed_repair_scope=["numeric_ddof_fix"],
                            ),
                        )
                    )
        return self._report("semantic_numeric_definition", issues, evidence={"compiled_count": compiled})

    def _source_df(self, table: str) -> pd.DataFrame | None:
        if not self.dataset_root or not self.task_id or not table:
            return None
        path = self.dataset_root / self.task_id / "raw" / table
        if not path.is_file():
            return None
        try:
            return pd.read_csv(path)
        except Exception:
            return None

    def _check_aggregation(self, output_path: Path, task_contract: TaskContract) -> ValidationReport:
        output = self._read_output(output_path)
        issues: list[ValidationIssue] = []
        compiled = 0
        if output is None:
            return self._report("semantic_aggregation", evidence={"compiled_count": 0})
        for contract in task_contract.aggregation_contracts:
            if contract.contract_ambiguous or not contract.groupby_keys or not contract.aggregations:
                issues.append(
                    ValidationIssue(
                        code="aggregation_contract_ambiguous",
                        message="aggregation contract lacks unambiguous group keys or aggregations",
                        affected_contract_field="aggregation_contracts",
                        expected="groupby_keys and aggregations",
                        actual=contract.model_dump(mode="json"),
                    )
                )
                continue
            source = self._source_df(contract.source_table)
            if source is None:
                continue
            compiled += 1
            named = {}
            for agg in contract.aggregations:
                out_col = str(agg.get("output_column") or f"{agg.get('function')}_{agg.get('column')}")
                named[out_col] = (str(agg.get("column")), str(agg.get("function")))
            try:
                expected = source.groupby(contract.groupby_keys, dropna=False).agg(**named).reset_index()
            except Exception as exc:
                issues.append(
                    ValidationIssue(
                        code="aggregation_compile_failed",
                        message="could not compile aggregation contract against public input",
                        affected_contract_field="aggregation_contracts",
                        expected=contract.model_dump(mode="json"),
                        actual=repr(exc),
                    )
                )
                continue
            join_cols = [col for col in contract.groupby_keys if col in output.columns and col in expected.columns]
            measure_cols = [col for col in named if col in output.columns and col in expected.columns]
            if not join_cols or not measure_cols:
                issues.append(
                    ValidationIssue(
                        code="aggregation_output_columns_missing",
                        message="output lacks group keys or aggregation measure columns needed for independent check",
                        affected_contract_field="aggregation_contracts",
                        expected={"group_keys": contract.groupby_keys, "measures": list(named)},
                        actual=list(output.columns),
                    )
                )
                continue
            left = output[join_cols + measure_cols].copy()
            right = expected[join_cols + measure_cols].copy()
            for col in join_cols:
                left[col] = left[col].astype("string").fillna("<NA>")
                right[col] = right[col].astype("string").fillna("<NA>")
            try:
                merged = left.merge(right, on=join_cols, suffixes=("_actual", "_expected"), how="outer")
            except Exception as exc:
                issues.append(
                    ValidationIssue(
                        code="aggregation_compare_failed",
                        message="could not compare aggregation output against public recomputation",
                        affected_contract_field="aggregation_contracts",
                        expected={"group_keys": contract.groupby_keys, "measures": list(named)},
                        actual=repr(exc),
                    )
                )
                continue
            for col in measure_cols:
                actual = pd.to_numeric(merged[f"{col}_actual"], errors="coerce")
                exp = pd.to_numeric(merged[f"{col}_expected"], errors="coerce")
                if not actual.fillna(-999999).round(6).equals(exp.fillna(-999999).round(6)):
                    issues.append(
                        ValidationIssue(
                            code="aggregation_value_mismatch",
                            message="output aggregation values differ from public recomputation",
                            affected_contract_field="aggregation_contracts",
                            expected=col,
                            actual="mismatch",
                            repair_hint=RepairHint(
                                failure_stage="semantic_aggregation",
                                error_type="aggregation_value_mismatch",
                                affected_contract_field="aggregation_contracts",
                                expected=col,
                                actual="mismatch",
                                allowed_repair_scope=["aggregation_func_fix"],
                            ),
                        )
                    )
        return self._report("semantic_aggregation", issues, evidence={"compiled_count": compiled})

    def _check_join_contract(self, task_contract: TaskContract) -> ValidationReport:
        issues = []
        compiled = 0
        for contract in task_contract.join_contracts:
            if contract.contract_ambiguous or not contract.left_on or not contract.right_on:
                issues.append(
                    ValidationIssue(
                        code="join_contract_ambiguous",
                        message="join contract lacks unambiguous key evidence",
                        affected_contract_field="join_contracts",
                        expected="left_on/right_on with evidence",
                        actual=contract.model_dump(mode="json"),
                    )
                )
                continue
            compiled += 1
            if contract.value_overlap_ratio is not None and contract.value_overlap_ratio < 0.2:
                issues.append(
                    ValidationIssue(
                        code="join_key_low_overlap",
                        message="selected join keys have low public value overlap",
                        affected_contract_field="join_contracts",
                        expected="overlap >= 0.2",
                        actual=contract.value_overlap_ratio,
                    )
                )
        return self._report("semantic_join_contract", issues, evidence={"compiled_count": compiled})

    def _check_fallback(self, output_path: Path, task_contract: TaskContract, provenance_path: str | Path | None) -> ValidationReport:
        df = self._read_output(output_path)
        provenance = self._read_provenance(provenance_path)
        issues = []
        compiled = 0
        if df is None:
            return self._report("semantic_fallback", evidence={"compiled_count": 0})
        for contract in task_contract.fallback_contracts:
            if contract.contract_ambiguous:
                issues.append(
                    ValidationIssue(
                        code="fallback_contract_ambiguous",
                        message="fallback contract lacks target columns/evidence",
                        affected_contract_field="fallback_contracts",
                        expected="target columns and fallback policy",
                        actual=contract.model_dump(mode="json"),
                    )
                )
                continue
            compiled += 1
            if not contract.target_columns:
                if contract.fallback_value not in (None, "") and int(df.isna().sum().sum()) > 0:
                    issues.append(
                        ValidationIssue(
                            code="fallback_value_missing",
                            message="fallback contract expects missing values to be filled but output still contains nulls",
                            affected_contract_field="fallback_contracts",
                            expected={"any_output_null": False, "fallback_value": contract.fallback_value},
                            actual={"null_count": int(df.isna().sum().sum())},
                            repair_hint=RepairHint(
                                failure_stage="semantic_fallback",
                                error_type="fallback_value_missing",
                                affected_contract_field="fallback_contracts",
                                expected={"fallback_value": contract.fallback_value},
                                actual={"null_count": int(df.isna().sum().sum())},
                                allowed_repair_scope=["fallback_value_fix"],
                            ),
                        )
                    )
                continue
            for col in contract.target_columns:
                if col in df.columns and contract.fallback_value not in (None, "") and df[col].isna().any():
                    issues.append(
                        ValidationIssue(
                            code="fallback_value_missing",
                            message="fallback contract expects filled values but output still contains nulls",
                            affected_contract_field="fallback_contracts",
                            expected={col: contract.fallback_value},
                            actual={col: int(df[col].isna().sum())},
                            repair_hint=RepairHint(
                                failure_stage="semantic_fallback",
                                error_type="fallback_value_missing",
                                affected_contract_field="fallback_contracts",
                                expected={col: contract.fallback_value},
                                actual={col: int(df[col].isna().sum())},
                                allowed_repair_scope=["fallback_value_fix"],
                            ),
                        )
                    )
        return self._report("semantic_fallback", issues, evidence={"compiled_count": compiled, "provenance_has_fallbacks": bool(provenance.get("fallbacks"))})
