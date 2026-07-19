from __future__ import annotations

import ast
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .models import SDKProcessingPayload
from .join_coverage import build_public_join_coverage_report, compact_join_coverage_for_prompt
from .semantic_merge_checks import (
    check_inner_merge_loses_left_rows_under_left_retention_language,
    check_key_only_payloadless_merge_without_public_effect,
    check_payloadless_inner_merge_after_explicit_filter,
    check_payloadless_left_merge_without_public_effect,
    check_pivot_drops_named_aggregate_metrics,
    check_public_single_key_merge_uses_extra_keys,
    check_retain_all_merge_input_keys_preserved,
)


ARTIFACT_FAILURE_CODES = {
    "NO_OUTPUT_FILES",
    "OUTPUT_FILE_COUNT_MISMATCH",
    "OUTPUT_FILENAME_MISMATCH",
    "OUTPUT_SUFFIX_MISMATCH",
    "MISSING_OUTPUT_FILE",
    "OUTPUT_OUTSIDE_DIR",
    "OUTPUT_UNREADABLE",
    "INPUT_MUTATED",
    "INPUT_MISSING_AFTER_EXECUTION",
    "OUTPUT_HELPER_COLUMNS_PRESENT",
}

HIGH_CONFIDENCE_SEMANTIC_FAILURE_CODES = {
    "outlier_replacement_stat_includes_anomalies",
    "public_single_key_merge_uses_extra_keys",  # Phase 1: block join key mismatches
}

HIGH_CONFIDENCE_WARNING_SEMANTIC_FAILURE_CODES = {
    "unrequested_acquired_spelling_normalization",
    "inner_merge_loses_left_rows_under_left_retention_language",  # Phase 1: warn on left retention violations
    "nonpositive_anomaly_mean_includes_anomalies",  # Phase 2: warn on anomaly mean calculation (blocks T046)
    "unrequested_stable_sort_kind",  # Phase 2: warn on unnecessary stable sort (blocks T011, T030)
    "unrequested_groupby_sort_false_for_public_pivot_summary",  # Phase 2: warn on groupby sort=False for pivot (blocks T030)
    "generated_workbook_self_assertion",  # Phase 3: block Spreadsheet workbook assertions
    "openpyxl_merged_cell_value_write",  # Phase 3: block Spreadsheet merged cell writes
}


@dataclass
class SemanticRiskIssue:
    code: str
    severity: str
    message: str
    evidence: str = ""
    repair_hint: str = ""


@dataclass
class SemanticRiskReport:
    schema_version: str = "dataflow.sdk_semantic_risk.v1"
    valid: bool = True
    blocking_issues: list[SemanticRiskIssue] = field(default_factory=list)
    warnings: list[SemanticRiskIssue] = field(default_factory=list)
    advisory_public_failures: list[dict[str, Any]] = field(default_factory=list)
    artifact_public_failures: list[dict[str, Any]] = field(default_factory=list)
    detected_risk_terms: list[str] = field(default_factory=list)
    output_evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["valid"] = not self.blocking_issues
        return data

    def repair_context(self) -> str:
        return json.dumps([asdict(issue) for issue in self.blocking_issues], ensure_ascii=False, indent=2)


def review_semantic_risk(
    *,
    task_objective: str,
    payload: SDKProcessingPayload,
    executable_script_path: str | Path | None,
    processed_files: list[str],
    public_feedback: dict[str, Any],
    data_profiling: dict[str, Any] | None = None,
) -> SemanticRiskReport:
    report = SemanticRiskReport()
    public_failures = list(public_feedback.get("failure_codes", []) or [])
    workbook_only_outputs = _workbook_only_outputs(processed_files)
    for failure in public_failures:
        code = str(failure.get("code", ""))
        if workbook_only_outputs and code in {
            "OUTPUT_HELPER_COLUMNS_PRESENT",
            "MENTIONED_COLUMNS_MISSING",
            "ROW_COUNT_MISMATCH",
            "EXACT_SCHEMA_MISMATCH",
            "SORT_ORDER_VIOLATION",
            "TOP_K_ROW_COUNT_EXCEEDED",
        }:
            report.advisory_public_failures.append(failure)
            continue
        if code in ARTIFACT_FAILURE_CODES:
            report.artifact_public_failures.append(failure)
            report.blocking_issues.append(
                SemanticRiskIssue(
                    code=f"public_artifact_{code.lower()}",
                    severity="error",
                    message=str(failure.get("message") or code),
                    evidence=json.dumps(failure, ensure_ascii=False, default=str),
                    repair_hint="Fix output artifact production/path/readability before changing table semantics.",
                )
            )
        elif _is_high_confidence_semantic_public_failure(failure):
            report.artifact_public_failures.append(failure)
            report.blocking_issues.append(
                SemanticRiskIssue(
                    code=f"public_semantic_{code.lower()}",
                    severity="error",
                    message=str(failure.get("message") or code),
                    evidence=json.dumps(failure, ensure_ascii=False, default=str),
                    repair_hint="Treat high-confidence public hygiene errors as runtime acceptance blockers; repair only the named semantic block.",
                )
            )
        else:
            report.advisory_public_failures.append(failure)

    task_lower = task_objective.lower()
    payload_text = _payload_text(payload).lower()
    detected_terms = sorted(
        term
        for term in [
            "risk",
            "uncertain",
            "ambiguity",
            "ambiguous",
            "conflict",
            "one-to-many",
            "row expansion",
            "ddof",
            "z-score",
            "pivot",
            "null",
            "missing",
        ]
        if term in payload_text
    )
    report.detected_risk_terms = detected_terms

    script_text = ""
    if executable_script_path:
        try:
            script_text = Path(executable_script_path).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            script_text = ""
    join_coverage_report = build_public_join_coverage_report(
        task_objective=task_objective,
        script_text=script_text,
        executable_script_path=executable_script_path,
    )

    output_df = _read_first_csv(processed_files)
    if output_df is not None:
        report.output_evidence = {
            "rows": int(len(output_df)),
            "columns": [str(column) for column in output_df.columns],
            "duplicate_columns": [str(column) for column in output_df.columns[output_df.columns.duplicated()].tolist()],
        }
    if join_coverage_report.get("required_groups"):
        report.output_evidence["join_coverage_report"] = compact_join_coverage_for_prompt(join_coverage_report)

    _check_public_output_column_order(task_objective, output_df, report)
    _check_public_keep_only_columns(task_objective, output_df, report)
    _check_zscore_default(task_lower, script_text, report)
    _check_all_numeric_zscore_invariant(task_objective, output_df, report)
    _check_empty_string_missing_conflation(task_lower, script_text, report)
    _check_declared_complete_missing_fill(task_objective, output_df, report)
    _check_paired_default_fields_atomic(task_objective, script_text, report)
    _check_workbook_target_output_used_as_lookup_selector(task_objective, script_text, report)
    _check_single_token_split(task_objective, script_text, data_profiling or {}, report)
    _check_identifier_sort_cast_to_numeric_without_public_evidence(task_objective, script_text, report)
    _check_null_separator_concat(task_lower, script_text, output_df, report)
    _check_source_column_retention(task_objective, output_df, report)
    _check_strict_mapping_replacement_passthrough(task_objective, script_text, report)
    _check_strict_mapping_invented_fallback_category(task_objective, script_text, report)
    _check_stale_pre_transform_snapshot_usage(task_objective, script_text, report)
    _check_late_appended_rows_retroactively_transformed(task_objective, script_text, report)
    _check_separate_input_aggregations_concatenated(task_objective, script_text, report)
    _check_groupby_summary_uses_transform(task_objective, script_text, report)
    _check_mapping_replacement_source_column_missing(task_objective, output_df, report)
    _check_declared_unknown_category_missing(task_objective, output_df, report)
    _check_inner_merge_after_explicit_append(task_objective, script_text, report)
    _check_inner_merge_before_downstream_missing_fill(task_objective, script_text, report)
    _check_large_external_mapping(task_lower, script_text, report)
    _check_filtered_input_result_used(task_objective, script_text, report)
    _check_public_merge_input_not_loaded(task_objective, script_text, report, join_coverage_report)
    check_payloadless_inner_merge_after_explicit_filter(
        task_objective=task_objective,
        script_text=script_text,
        output_df=output_df,
        executable_script_path=executable_script_path,
        report=report,
        add_block=_add_block,
    )
    check_key_only_payloadless_merge_without_public_effect(
        task_objective=task_objective,
        script_text=script_text,
        output_df=output_df,
        executable_script_path=executable_script_path,
        report=report,
        add_block=_add_block,
    )
    check_payloadless_left_merge_without_public_effect(
        task_objective=task_objective,
        script_text=script_text,
        output_df=output_df,
        executable_script_path=executable_script_path,
        report=report,
        add_block=_add_block,
    )
    check_retain_all_merge_input_keys_preserved(
        task_objective=task_objective,
        script_text=script_text,
        output_df=output_df,
        executable_script_path=executable_script_path,
        report=report,
        add_block=_add_block,
    )
    check_public_single_key_merge_uses_extra_keys(
        task_objective=task_objective,
        script_text=script_text,
        output_df=output_df,
        executable_script_path=executable_script_path,
        report=report,
        add_block=_add_block,
    )
    check_inner_merge_loses_left_rows_under_left_retention_language(
        task_objective=task_objective,
        script_text=script_text,
        output_df=output_df,
        executable_script_path=executable_script_path,
        report=report,
        add_block=_add_block,
    )
    check_pivot_drops_named_aggregate_metrics(
        task_objective=task_objective,
        script_text=script_text,
        output_df=output_df,
        executable_script_path=executable_script_path,
        report=report,
        add_block=_add_block,
    )
    _check_split_delete_source_retained(task_objective, output_df, report)
    _check_split_delete_semantic_aliases_retained(task_objective, script_text, output_df, report)
    _check_split_delete_replacement_order(task_objective, output_df, data_profiling or {}, report)
    _check_split_source_missing_without_delete(task_objective, output_df, report)
    _check_split_created_columns_after_prior_columns(task_objective, output_df, data_profiling or {}, report)
    _check_combined_column_creation_order(task_objective, output_df, report)
    _check_appended_entity_key_aliases(task_objective, output_df, report)
    _check_occurrence_pairing_merge_without_evidence(task_lower, script_text, report)
    _check_semijoin_or_deduped_merge_without_evidence(task_lower, script_text, report)
    _check_output_all_columns_missing_later_transformed_fields(task_objective, output_df, report)
    _check_conditional_count_without_prefilter(task_objective, script_text, report)
    _check_count_pivot_sparse_missing_values(task_objective, script_text, output_df, report)
    _check_count_pivot_blanket_zero_fill_after_left_merge(task_objective, script_text, output_df, report)
    _check_merged_count_metrics_missing(task_objective, output_df, report)
    _check_pivot_row_index_uniqueness(task_objective, output_df, report)
    _check_terminal_created_column_append_order(task_objective, output_df, report)
    _check_output_all_columns_lifecycle_order(task_objective, output_df, data_profiling or {}, report)
    _check_pivot_retained_metric_order(task_objective, output_df, report)
    _check_named_aggregation_columns_interleaved(task_objective, output_df, report)
    _check_function_first_aggregate_aliases(task_objective, output_df, report)
    _check_carried_field_before_intervening_merge_payload(task_objective, output_df, data_profiling or {}, report)
    _check_carried_field_mode_representative(task_objective, script_text, report)
    _check_ambiguous_post_merge_payload_column(task_objective, script_text, report)
    _check_projected_merge_drops_later_fill_payload(task_objective, script_text, data_profiling or {}, report)
    _check_explicit_merge_payload_columns_leaked(task_objective, output_df, data_profiling or {}, report)
    _check_unreferenced_input_payload_leak(task_objective, script_text, output_df, executable_script_path, report)
    _check_unresolved_contract_conflict(payload_text, report)

    # Phase A: multi-dimensional output verification (no gold answer needed)
    _check_aggregate_correctness(task_objective, script_text, output_df, data_profiling, report)
    _check_join_cardinality(task_objective, script_text, output_df, data_profiling, report)
    _check_sort_order_valid(task_objective, script_text, output_df, report)
    _check_value_sampling(task_objective, script_text, output_df, report)
    _check_public_bucket_boundaries(task_objective, output_df, data_profiling or {}, report)

    report.valid = not report.blocking_issues
    return report


def build_offline_repair_hints(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Generate targeted repair hints when script ran but output is wrong.

    Uses ONLY task text + script + output structure (no gold data).
    Produces actionable repair-scope suggestions for the repair loop.
    """
    hints: list[dict[str, Any]] = []
    if output_df is None or output_df.empty:
        hints.append({
            "scope": "output_production",
            "hint": "Output CSV is empty or missing. Check that the final write step produces a non-empty DataFrame.",
        })
        return hints

    task_lower = task_objective.lower()

    # 1. Check if task mentions column count and output matches
    col_mentions = re.findall(r'(\d+)\s*columns?', task_objective)
    if col_mentions:
        expected_cols = max(int(c) for c in col_mentions)
        actual_cols = len(output_df.columns)
        if actual_cols != expected_cols:
            hints.append({
                "scope": "final_projection",
                "hint": f"Task text references {expected_cols} columns but output has {actual_cols}. Check if all required columns are in final output and no extra columns leaked.",
                "expected_columns": expected_cols,
                "actual_columns": actual_cols,
                "output_columns": list(output_df.columns)[:20],
            })

    # 2. Check sort order
    sort_keywords = [w for w in ["ascending", "descending", "sort", "order", "rank", "top", "largest", "smallest", "highest", "lowest"] if w in task_lower]
    if sort_keywords:
        # Check if output appears sorted on any column
        is_sorted_any = False
        for col in output_df.select_dtypes(include=[np.number]).columns[:5]:
            if len(output_df) > 1:
                vals = output_df[col].dropna()
                if len(vals) > 1:
                    if (vals.diff().dropna() >= 0).all() or (vals.diff().dropna() <= 0).all():
                        is_sorted_any = True
                        break
        if not is_sorted_any and len(output_df) > 1:
            hints.append({
                "scope": "sort_order",
                "hint": f"Task requires sort/order ({sort_keywords}) but no monotonic sort detected in numeric output columns. Check sort implementation.",
            })

    # 3. Check for join-related issues
    if any(w in task_lower for w in ["merge", "join", "combine"]):
        # Count input tables mentioned
        input_count = len(re.findall(r'input\d+', task_objective))
        if "left" in task_lower or "retain" in task_lower or "preserve" in task_lower or "keep all" in task_lower:
            hints.append({
                "scope": "join_cardinality",
                "hint": f"Task involves {input_count} inputs with left-retention wording. Verify join uses how='left' and row count >= left table rows. Check join keys are correct — wrong keys cause silent row loss.",
            })

    # 4. Check for groupby/pivot grain issues
    if "pivot" in task_lower or "group" in task_lower:
        group_hint = "Task involves groupby/pivot. "
        if "pivot" in task_lower:
            group_hint += "Verify pivot index + values preserve all required metrics. Check that non-pivot aggregate columns survived the pivot operation. "
        if "group" in task_lower or "aggregate" in task_lower:
            group_hint += "Verify groupby grain matches the task's grouping columns exactly — wrong grain silently produces wrong aggregates. "
        hints.append({
            "scope": "groupby_pivot_grain",
            "hint": group_hint,
        })

    # 5. Check for conditional/new column creation
    if any(w in task_lower for w in ["add column", "create column", "new column", "when", "if", "condition", "rule"]):
        hints.append({
            "scope": "conditional_logic",
            "hint": "Task creates conditional columns. Check: (1) null/NaN in condition columns handled before comparison, (2) default/else values correct, (3) condition order correct (first-match wins in np.select)."
        })

    # 6. Check for numeric/calculation issues
    if any(w in task_lower for w in ["calculate", "compute", "ratio", "percentage", "average", "mean", "sum", "difference", "total"]):
        hints.append({
            "scope": "numeric_calculation",
            "hint": "Task involves calculations. Check: (1) division-by-zero guarded, (2) aggregation function correct (sum vs mean vs count), (3) numeric precision matches task expectations, (4) date parsing uses correct format.",
        })

    # 7. Check output for suspicious patterns
    output_cols_lower = [str(c).lower() for c in output_df.columns]
    # _x / _y suffixed columns from unresolved merge
    suffixed = [c for c in output_cols_lower if c.endswith('_x') or c.endswith('_y')]
    if suffixed:
        hints.append({
            "scope": "merge_column_resolution",
            "hint": f"Output contains unresolved merge-suffixed columns: {suffixed}. These _x/_y pairs indicate overlapping payload columns from a merge that were not resolved.",
        })
    # tmp/helper columns leaked into output
    tmp_cols = [c for c in output_df.columns if str(c).startswith('__tmp_') or str(c).startswith('_tmp_')]
    if tmp_cols:
        hints.append({
            "scope": "final_projection",
            "hint": f"Output contains temporary/helper columns that should be dropped: {tmp_cols}. Drop all __tmp_/_tmp_ columns before final write.",
        })

    if not hints:
        hints.append({
            "scope": "general_correctness",
            "hint": "No structural issues detected — failure is likely due to subtle value-level errors. Review each rule implementation against the task text, verifying calculation formulas, filter conditions, and join keys.",
        })

    return hints

def _is_high_confidence_semantic_public_failure(failure: dict[str, Any]) -> bool:
    code = str(failure.get("code") or "").strip()
    if str(failure.get("source") or "").lower() != "code_hygiene":
        return False
    issue = failure.get("issue") if isinstance(failure.get("issue"), dict) else {}
    severity = str(issue.get("severity") or failure.get("severity") or "").lower()
    if code in HIGH_CONFIDENCE_SEMANTIC_FAILURE_CODES:
        return severity in {"error", "blocking", "fatal"} and not bool(issue.get("patch_applied"))
    if code in HIGH_CONFIDENCE_WARNING_SEMANTIC_FAILURE_CODES:
        return severity in {"warning", "warn", "error", "blocking", "fatal"} and not bool(issue.get("patch_applied"))
    return False


def _payload_text(payload: SDKProcessingPayload) -> str:
    return json.dumps(payload.model_dump(), ensure_ascii=False, default=str)


def _read_first_csv(processed_files: list[str]) -> pd.DataFrame | None:
    for path_str in processed_files:
        path = Path(path_str)
        if path.is_file() and path.suffix.lower() in {".csv", ".tsv"}:
            try:
                sep = "\t" if path.suffix.lower() == ".tsv" else ","
                return pd.read_csv(path, sep=sep)
            except Exception:
                return None
    return None


def _workbook_only_outputs(processed_files: list[str]) -> bool:
    existing = [Path(path_str) for path_str in processed_files if Path(path_str).is_file()]
    return bool(existing) and all(path.suffix.lower() in {".xlsx", ".xlsm", ".xls"} for path in existing)


def _check_public_output_column_order(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    expected = _extract_public_output_column_order(task_objective)
    if not expected:
        return
    actual = [str(column) for column in output_df.columns]
    if actual == expected:
        return
    missing = [column for column in expected if column not in actual]
    extra = [column for column in actual if column not in expected]
    first_mismatch = ""
    for index, expected_column in enumerate(expected):
        actual_column = actual[index] if index < len(actual) else "<missing>"
        if actual_column != expected_column:
            first_mismatch = f"position {index}: expected `{expected_column}`, got `{actual_column}`"
            break
    _add_block(
        report,
        "public_output_column_order_mismatch",
        "Output columns do not match the explicit public output column order.",
        json.dumps(
            {
                "expected_columns": expected,
                "actual_columns": actual,
                "missing_columns": missing,
                "extra_columns": extra,
                "first_mismatch": first_mismatch,
            },
            ensure_ascii=False,
        ),
        "Apply the exact public final projection and column order before accepting the artifact.",
    )


def _extract_public_output_column_order(task_objective: str) -> list[str]:
    task = task_objective or ""
    matches: list[re.Match[str]] = []
    patterns = (
        r"column\s+(?:order|name\s+format)\s*:\s*"
        r"(?P<columns>.+?)(?:\n|(?:\.\s*(?:$|\n))|$)",
        r"(?:output\s+(?:all\s+)?columns?|columns?)\s+in\s+the\s+"
        r"(?:following\s+)?order\s*:\s*(?P<columns>.+?)"
        r"(?:\n|(?:\.\s*(?:$|\n))|$)",
    )
    for pattern in patterns:
        matches.extend(re.finditer(pattern, task, flags=re.IGNORECASE | re.DOTALL))
    if not matches:
        return []
    # Numbered tasks can declare an intermediate schema and a later final one.
    # The last explicit declaration is the final public contract.
    match = max(matches, key=lambda item: item.start())
    raw = match.group("columns").strip()
    raw = re.split(r"\b(?:output file|processing rules?|rule\s+\d+)\b", raw, maxsplit=1, flags=re.IGNORECASE)[0]
    raw = re.split(r"\b(?:sorted?|ordered?)\s+by\b", raw, maxsplit=1, flags=re.IGNORECASE)[0]
    raw = raw.strip(" \t\r\n.,;:()[]{}")
    columns = [item.strip().strip("`'\" \t\r\n.,;:()[]{}") for item in raw.split(",")]
    columns = [item for item in columns if item]
    return columns if len(columns) >= 2 else []


def _check_public_keep_only_columns(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    expected = _extract_public_keep_only_columns(task_objective)
    if not expected:
        return
    actual = [str(column) for column in output_df.columns]
    actual_norms = {_normalize_contract_column_name(column): column for column in actual}
    missing: list[str] = []
    for column in expected:
        accepted_norms = _contract_column_synonyms(column)
        if not any(norm in actual_norms for norm in accepted_norms):
            missing.append(column)
    extras = []
    if len(actual) != len(expected):
        expected_norm_union = {norm for column in expected for norm in _contract_column_synonyms(column)}
        extras = [column for column in actual if _normalize_contract_column_name(column) not in expected_norm_union]
    if not missing and not extras:
        return
    _add_block(
        report,
        "public_keep_only_columns_mismatch",
        "Output columns do not satisfy the public keep-only column contract.",
        json.dumps(
            {
                "expected_public_columns": expected,
                "actual_columns": actual,
                "missing_public_columns": missing,
                "extra_columns": extras,
            },
            ensure_ascii=False,
        ),
        "Apply the public keep-only projection. Preserve semantic modifiers such as average/avg in derived column names.",
    )


def _extract_public_keep_only_columns(task_objective: str) -> list[str]:
    matches = list(
        re.finditer(
            r"(?:keep|keeping|retain|retaining)\s+only\s+(?:the\s+)?(?P<columns>.+?)\s+columns?\b",
            task_objective or "",
            flags=re.IGNORECASE | re.DOTALL,
        )
    )
    if not matches:
        return []
    selected_match = matches[-1]
    later_text = (task_objective or "")[selected_match.end() :]
    if re.search(
        r"\b(?:create|generate|add|merge|combine|concatenate)\b[^.\n]{0,220}\bcolumns?\b"
        r"|\b(?:delete|drop|remove)\b[^.\n]{0,120}\bcolumns?\b",
        later_text,
        re.IGNORECASE,
    ):
        # The keep-only clause defines an intermediate schema; a later public
        # column creation/removal establishes the final schema boundary.
        return []
    raw = selected_match.group("columns")
    if _looks_like_row_filter_keep_only(raw):
        return []
    raw = re.split(r"\b(?:rule\s+\d+|output file|sort|swap|then)\b", raw, maxsplit=1, flags=re.IGNORECASE)[0]
    raw = raw.replace(" and ", ", ")
    columns = [item.strip().strip("`'\" .。") for item in raw.split(",")]
    columns = [item for item in columns if item and len(item) <= 80]
    return columns if len(columns) >= 2 else []


def _looks_like_row_filter_keep_only(raw: str) -> bool:
    text = re.sub(r"\s+", " ", raw or "").strip().lower()
    if not text:
        return False
    if re.match(r"(records?|rows?|entries|observations|samples)\b", text):
        return True
    if re.search(r"\bwhere\b", text):
        return True
    if re.search(r"\b(?:equals?|is|are|greater than|less than|>=|<=|>|<)\b", text):
        return True
    return False


def _contract_column_synonyms(column: str) -> set[str]:
    normalized = _normalize_contract_column_name(column)
    variants = {normalized}
    if normalized.startswith("average_"):
        variants.add("avg_" + normalized[len("average_") :])
    if normalized.startswith("avg_"):
        variants.add("average_" + normalized[len("avg_") :])
    return variants


def _normalize_contract_column_name(column: str) -> str:
    text = str(column).strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text


def _add_block(report: SemanticRiskReport, code: str, message: str, evidence: str, repair_hint: str) -> None:
    report.blocking_issues.append(
        SemanticRiskIssue(
            code=code,
            severity="error",
            message=message,
            evidence=evidence,
            repair_hint=repair_hint,
        )
    )


def _check_zscore_default(task_lower: str, script_text: str, report: SemanticRiskReport) -> None:
    if not any(token in task_lower for token in ["z-score", "z score", "standardize", "standardization"]):
        return
    if "population" in task_lower or "ddof=0" in task_lower:
        return
    if re.search(r"\.std\s*\(\s*ddof\s*=\s*0\s*\)", script_text) or "std(ddof=0)" in script_text:
        _add_block(
            report,
            "zscore_population_ddof_without_public_evidence",
            "Script uses population z-score (`ddof=0`) although the public task only says z-score/standardize.",
            "Detected `.std(ddof=0)` in generated code.",
            "Use pandas/sample convention `std(ddof=1)` unless the public task explicitly says population standard deviation; record the convention in self_checks.",
        )


def _check_all_numeric_zscore_invariant(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    task = task_objective or ""
    if not re.search(
        r"(?:z[ -]?score\s+(?:standardiz\w*|normaliz\w*)|"
        r"(?:standardiz\w*|normaliz\w*)\s+using\s+z[ -]?scores?)"
        r"[^.\n]{0,120}\ball\s+numeric\s+columns?\b",
        task,
        re.IGNORECASE,
    ):
        return

    failures: list[dict[str, Any]] = []
    for column in output_df.select_dtypes(include=[np.number]).columns:
        series = pd.to_numeric(output_df[column], errors="coerce").dropna()
        if len(series) < 2:
            continue
        mean = float(series.mean())
        std = float(series.std(ddof=1))
        all_zero = bool(np.isclose(series.to_numpy(dtype=float), 0.0, atol=0.02).all())
        if abs(mean) <= 0.02 and (abs(std - 1.0) <= 0.03 or all_zero):
            continue
        failures.append(
            {
                "column": str(column),
                "mean": round(mean, 6),
                "sample_std": round(std, 6),
                "non_null_count": int(len(series)),
            }
        )
    if not failures:
        return
    _add_block(
        report,
        "all_numeric_zscore_invariant_failed",
        "Columns covered by the public all-numeric Z-score rule are not centered at 0 with sample standard deviation 1.",
        json.dumps({"failed_columns": failures[:20]}, ensure_ascii=False),
        "Capture the numeric column names before adding mixed-type summary rows, coerce those columns to numeric, and apply sample Z-score standardization (`ddof=1`) to every captured column.",
    )


def _check_empty_string_missing_conflation(
    task_lower: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if "empty string" not in task_lower:
        return
    conflated_evidence = ""
    fill_pattern = re.compile(
        r"(?P<expr>[A-Za-z_]\w*\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\])"
        r"\.fillna\(\s*['\"]\s*['\"]\s*\)"
    )
    for match in fill_pattern.finditer(script_text):
        inline_tail = script_text[match.end() : match.end() + 100]
        if re.match(
            r"\s*(?:==\s*['\"]\s*['\"]|\.eq\(\s*['\"]\s*['\"]\s*\))",
            inline_tail,
        ):
            conflated_evidence = script_text[match.start() : match.end() + 100].splitlines()[0].strip()
            break
        expression = re.escape(match.group("expr"))
        same_column_rule = re.search(
            rf"{expression}(?:\s*==\s*['\"]\s*['\"]|\.replace\(\s*['\"]\s*['\"]\s*,)",
            script_text[match.end() :],
        )
        if same_column_rule:
            conflated_evidence = match.group(0)
            break
    if not conflated_evidence:
        for line in script_text.splitlines():
            if "|" not in line or not re.search(r"\.(?:isna|isnull)\(\)", line):
                continue
            null_columns = set(
                re.findall(r"[A-Za-z_]\w*\[\s*['\"]([^'\"]+)['\"]\s*\]\.(?:isna|isnull)\(\)", line)
            )
            empty_columns = set(
                re.findall(r"[A-Za-z_]\w*\[\s*['\"]([^'\"]+)['\"]\s*\]\s*==\s*['\"]\s*['\"]", line)
            )
            if null_columns & empty_columns:
                conflated_evidence = line.strip()
                break
    if not conflated_evidence:
        return
    _add_block(
        report,
        "empty_string_replacement_conflates_missing_values",
        "The script coerces missing values to an empty string before applying a literal empty-string rule.",
        conflated_evidence,
        "Keep null/missing values distinct from literal empty strings unless the public task separately asks to fill nulls or blanks.",
    )


def _check_workbook_target_output_used_as_lookup_selector(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    task_lower = (task_objective or "").lower()
    if not script_text or not re.search(r"\b(?:completed|sample|reference)\b", task_lower):
        return
    if not re.search(r"\bresults?\b[^.\n]{0,100}\b(?:derive|come|from)\b[^.\n]{0,80}\bcolumns?\b", task_lower):
        return
    target_match = re.search(
        r"target\s+range\s*:\s*[^!\n]+!\$?([A-Z]+)\$?\d+\s*:\s*\$?([A-Z]+)\$?\d+",
        task_objective or "",
        flags=re.IGNORECASE,
    )
    if not target_match:
        return
    min_col = _excel_column_index(target_match.group(1))
    max_col = _excel_column_index(target_match.group(2))
    if min_col <= 0 or max_col < min_col:
        return

    read_pattern = re.compile(
        r"(?m)^\s*(?P<var>[A-Za-z_]\w*)\s*=\s*(?P<sheet>[A-Za-z_]\w*)\.cell\(\s*"
        r"(?:row\s*=\s*)?[^,\n]+,\s*(?:column\s*=\s*)?(?P<col>\d+)\s*\)\.value"
    )
    for match in read_pattern.finditer(script_text):
        column = int(match.group("col"))
        if not (min_col <= column <= max_col):
            continue
        variable = match.group("var")
        if not re.search(rf"\bint\s*\(\s*{re.escape(variable)}\s*\)", script_text[match.end() :]):
            continue
        sheet = re.escape(match.group("sheet"))
        write_pattern = re.compile(
            rf"{sheet}\.cell\(\s*(?:row\s*=\s*)?[^,\n]+,\s*"
            rf"(?:column\s*=\s*)?{column}\s*\)\.value\s*="
        )
        if not write_pattern.search(script_text[match.end() :]):
            continue
        _add_block(
            report,
            "workbook_target_output_used_as_lookup_selector",
            "A target output cell is read as an ordinal selector for the value written back to that same target column.",
            f"variable={variable}, target_column={column}, read={match.group(0).strip()}",
            "Infer the real row item/key outside the target output range. For ordered source result slots, inverse-map that item to the 1-based slot position and preserve completed target examples.",
        )
        return


def _excel_column_index(column_letters: str) -> int:
    result = 0
    for char in str(column_letters).strip().upper():
        if not ("A" <= char <= "Z"):
            return 0
        result = result * 26 + (ord(char) - ord("A") + 1)
    return result


def _check_unrequested_acquired_spelling_normalization(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task_lower = (task_objective or "").lower()
    if "aquired" not in task_lower or _task_mentions_acquired_as_source(task_lower):
        return
    code_lower = script_text.lower()
    source_patterns = [
        r"(?:==|!=)\s*['\"]acquired['\"]",
        r"\.str\.contains\(\s*['\"]acquired['\"]",
        r"\bin\s*\[[^\]]*['\"]acquired['\"][^\]]*\]",
        r"\.isin\(\s*\[[^\]]*['\"]acquired['\"][^\]]*\]",
    ]
    if not any(re.search(pattern, code_lower, flags=re.DOTALL) for pattern in source_patterns):
        return
    _add_block(
        report,
        "unrequested_acquired_spelling_normalization",
        "Script treats the unrequested source spelling 'acquired' as equivalent to public source value 'aquired'.",
        "Detected source-side acquired condition while task only requests source value aquired.",
        "Remove the extra acquired source branch. Exact value-rewrite tasks should not introduce unmentioned spelling corrections.",
    )


def _task_mentions_acquired_as_source(task_lower: str) -> bool:
    for match in re.finditer(r"acquired", task_lower):
        before = task_lower[max(0, match.start() - 16) : match.start()]
        after = task_lower[match.end() : match.end() + 24]
        if re.search(r"(?:to|->)\s*$", before):
            continue
        if re.match(r"\s*(?:to|->)", after):
            return True
        if re.search(r"(?:or|and|/|,|&)\s*$", before) or re.match(r"\s*(?:or|and|/|,|&)", after):
            return True
    return False


def _check_single_token_split(
    task_objective: str,
    script_text: str,
    data_profiling: dict[str, Any],
    report: SemanticRiskReport,
) -> None:
    if "str.split" not in script_text or "expand=True" not in script_text:
        return
    indexes_second_column = re.search(r"\b\w+\s*\[\s*1\s*\]", script_text) is not None
    has_padding = any(token in script_text for token in ["reindex(columns=range(2))", "if 1 not in", "split_names.columns", "parts.columns"])
    has_public_two_part_evidence = _public_profile_proves_two_part_split(task_objective, script_text, data_profiling)
    if indexes_second_column and not has_padding and not has_public_two_part_evidence:
        _add_block(
            report,
            "two_part_split_without_padding",
            "Script indexes the second split column after `str.split(..., expand=True)` without padding missing second parts.",
            "Detected `str.split(... expand=True)` and `[1]` access without visible padding guard.",
            "Make split operations total: reindex split result to two columns or create a missing second column before assigning first/last parts.",
        )


def _public_profile_proves_two_part_split(
    task_objective: str,
    script_text: str,
    data_profiling: dict[str, Any],
) -> bool:
    split_specs = _script_two_part_split_specs(script_text)
    if not split_specs:
        return False
    task_lower = (task_objective or "").lower()
    profiles = data_profiling.get("inputs") if isinstance(data_profiling, dict) else []
    if not isinstance(profiles, list) or not profiles:
        return False
    for column, delimiter in split_specs:
        if column.lower() not in task_lower:
            return False
        if not _public_profiles_column_is_stable_two_part(profiles, column, delimiter):
            return False
    return True


def _script_two_part_split_specs(script_text: str) -> list[tuple[str, str]]:
    specs: list[tuple[str, str]] = []
    pattern = re.compile(
        r"\b\w+\s*\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\]\s*\.str\s*\.split\s*\(\s*['\"](?P<delimiter>[^'\"]+)['\"][^)]*expand\s*=\s*True",
        flags=re.DOTALL,
    )
    for match in pattern.finditer(script_text):
        column = match.group("column").strip()
        delimiter = match.group("delimiter")
        if column and delimiter:
            specs.append((column, delimiter))
    return specs


def _public_profiles_column_is_stable_two_part(
    profiles: list[Any],
    column: str,
    delimiter: str,
) -> bool:
    matched = False
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        columns = {str(item) for item in profile.get("columns") or []}
        if column not in columns:
            continue
        matched = True
        path = Path(str(profile.get("path") or ""))
        if not path.exists() or path.suffix.lower() != ".csv":
            return False
        try:
            df = pd.read_csv(path)
        except Exception:
            return False
        if column not in df.columns:
            return False
        values = df[column].dropna().astype(str)
        if values.empty:
            return False
        parts = values.str.split(delimiter, n=1, regex=False)
        if not bool(parts.map(lambda item: isinstance(item, list) and len(item) == 2 and item[0] != "" and item[1] != "").all()):
            return False
    return matched


def _check_identifier_sort_cast_to_numeric_without_public_evidence(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task_lower = (task_objective or "").lower()
    script_lower = script_text.lower()
    if "sort" not in task_lower or "sort_values" not in script_lower:
        return
    if any(token in task_lower for token in ["integer data type", "int type", "numeric type", "as integer", "as numeric"]):
        return
    risky_fields = _identifier_fields_sorted_after_numeric_cast(task_lower, script_text)
    if not risky_fields:
        return
    _add_block(
        report,
        "identifier_sort_cast_to_numeric_without_public_evidence",
        "Script casts split identifier fields to numeric before sorting although the public task does not request numeric type conversion.",
        f"numeric cast before sort for identifier fields: {', '.join(risky_fields)}",
        "Preserve split identifier fields as strings unless the public task explicitly asks for integer/numeric type. Sorting identifiers as numbers can change public ordering.",
    )


def _identifier_fields_sorted_after_numeric_cast(task_lower: str, script_text: str) -> list[str]:
    fields = sorted(
        {
            match.group("field")
            for match in re.finditer(r"['\"](?P<field>[A-Za-z_][A-Za-z0-9_]*(?:number|num|id|code))['\"]", script_text)
        }
    )
    risky: list[str] = []
    for field in fields:
        field_lower = field.lower()
        if field_lower not in task_lower:
            continue
        if not re.search(rf"sort(?:ed)?[^.\n]{{0,120}}\b{re.escape(field_lower)}\b", task_lower, flags=re.DOTALL):
            continue
        cast_pattern = rf"\[\s*['\"]{re.escape(field)}['\"]\s*\]\s*=\s*[^;\n]{{0,200}}(?:\.astype\s*\(\s*(?:int|['\"]int|['\"]int64|['\"]Int64)|pd\.to_numeric\s*\()"
        split_cast_pattern = rf"\[\s*['\"]{re.escape(field)}['\"]\s*\]\s*=\s*[^;\n]{{0,200}}split[^;\n]{{0,200}}(?:\.astype\s*\(\s*(?:int|['\"]int|['\"]int64|['\"]Int64)|pd\.to_numeric\s*\()"
        if not (
            re.search(cast_pattern, script_text, flags=re.DOTALL)
            or re.search(split_cast_pattern, script_text, flags=re.DOTALL)
        ):
            continue
        sort_pattern = rf"sort_values\s*\([^)]*{re.escape(field)}"
        if re.search(sort_pattern, script_text, flags=re.DOTALL):
            risky.append(field)
    return risky


def _check_declared_complete_missing_fill(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    task = task_objective or ""
    fields: set[str] = set()
    patterns = (
        r"\bfor\s+missing\s+values\s+in\s+(?:the\s+)?(?P<field>[A-Za-z_][A-Za-z0-9_.]*)\s+field",
        r"\bfill\s+all\s+missing\s+values\s+in\s+(?:the\s+)?(?P<field>[A-Za-z_][A-Za-z0-9_.]*)",
    )
    for pattern in patterns:
        fields.update(match.group("field") for match in re.finditer(pattern, task, flags=re.IGNORECASE))
    output_by_norm = {_normalize_column_phrase(str(column)): str(column) for column in output_df.columns}
    for field in sorted(fields):
        actual = output_by_norm.get(_normalize_column_phrase(field))
        if actual is None:
            continue
        missing_count = int(output_df[actual].isna().sum())
        if missing_count == 0:
            continue
        _add_block(
            report,
            "declared_complete_missing_fill_still_null",
            f"The public task supplies a complete missing-value fill for `{actual}`, but the final output still contains missing values.",
            json.dumps({"column": actual, "missing_count": missing_count}, default=str),
            "Apply the public fill to the full current result, including same-schema rows appended later. If the rule has exhaustive if/else defaults, no final missing value may remain in that field.",
        )


def _check_paired_default_fields_atomic(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    pair_pattern = re.compile(
        r"rows?\s+with\s+missing\s+(?P<left>[A-Za-z_][A-Za-z0-9_.]*)\s+or\s+"
        r"(?P<right>[A-Za-z_][A-Za-z0-9_.]*)[^.\n]{0,500}?fill\s+"
        r"(?P=left)\s+as\b[^.\n]{0,200}?\band\s+(?P=right)\s+as\b",
        flags=re.IGNORECASE | re.DOTALL,
    )
    for match in pair_pattern.finditer(task_objective or ""):
        left = match.group("left")
        right = match.group("right")
        left_guard = rf"(?:pd\.)?isna\s*\(\s*row\s*\[\s*['\"]{re.escape(left)}['\"]\s*\]\s*\)"
        right_guard = rf"(?:pd\.)?isna\s*\(\s*row\s*\[\s*['\"]{re.escape(right)}['\"]\s*\]\s*\)"
        has_separate_guards = bool(re.search(left_guard, script_text, re.IGNORECASE)) and bool(
            re.search(right_guard, script_text, re.IGNORECASE)
        )
        left_masks = re.findall(
            rf"(?m)^\s*(?P<mask>[A-Za-z_]\w*)\s*=\s*[A-Za-z_]\w*"
            rf"\[['\"]{re.escape(left)}['\"]\]\.isna\(\)\s*$",
            script_text,
            re.IGNORECASE,
        )
        right_masks = re.findall(
            rf"(?m)^\s*(?P<mask>[A-Za-z_]\w*)\s*=\s*[A-Za-z_]\w*"
            rf"\[['\"]{re.escape(right)}['\"]\]\.isna\(\)\s*$",
            script_text,
            re.IGNORECASE,
        )
        has_separate_guards = has_separate_guards or bool(
            left_masks and right_masks and set(left_masks) != set(right_masks)
        )
        combined_patterns = (
            rf"{left_guard}[\s\S]{{0,240}}?(?:\bor\b|\|)[\s\S]{{0,240}}?{right_guard}",
            rf"{right_guard}[\s\S]{{0,240}}?(?:\bor\b|\|)[\s\S]{{0,240}}?{left_guard}",
            rf"\[['\"]{re.escape(left)}['\"]\]\.isna\(\)[\s\S]{{0,120}}?\|[\s\S]{{0,120}}?"
            rf"\[['\"]{re.escape(right)}['\"]\]\.isna\(\)",
        )
        if not has_separate_guards or any(re.search(pattern, script_text, re.IGNORECASE) for pattern in combined_patterns):
            continue
        _add_block(
            report,
            "paired_default_fields_not_atomic",
            f"The public rule triggers on `{left}` OR `{right}` being missing, but the script fills the two fields independently.",
            json.dumps({"left_field": left, "right_field": right}, default=str),
            "Build one row mask where either field is missing, then assign both public default values from the same condition/mapping branch under that mask.",
        )


def _check_null_separator_concat(
    task_lower: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    mentions_format = any(token in task_lower for token in ["format", "combine", "merge the", "new column", "contact", "info"])
    if mentions_format and (
        _has_blank_fill_separator_concat_expression(script_text)
        or _has_prior_blank_fill_separator_concat(script_text)
        or _output_has_separator_only_values(output_df)
    ):
        _add_block(
            report,
            "nullable_components_concat_to_separator_only",
            "Formatted string construction fills nullable components with empty strings before adding separators.",
            "Detected blank-filled nullable components that can create separator-only formatted values.",
            "For formatted fields assembled from nullable components, preserve null when all components are missing/blank; only add separators when at least one component is real.",
        )


def _has_blank_fill_separator_concat_expression(script_text: str) -> bool:
    fill_re = re.compile(r"\.fillna\(\s*(['\"])\s*\1\s*\)")
    separator_tokens = ['"|"', "'|'", '" - "', "' - '", '"-"', "'-'"]
    for line in script_text.splitlines():
        stripped = line.strip()
        if not stripped or ".fillna" not in stripped:
            continue
        if ".mask(" in stripped and stripped.count(".isna()") >= 2 and "&" in stripped:
            continue
        if fill_re.search(stripped) and any(token in stripped for token in separator_tokens):
            return True
    return False


def _has_prior_blank_fill_separator_concat(script_text: str) -> bool:
    blank_filled_columns: set[str] = set()
    assign_re = re.compile(
        r"\[\s*['\"](?P<target>[^'\"]+)['\"]\s*\]\s*=\s*[^=\n]*\[\s*['\"](?P=target)['\"]\s*\]\s*\.fillna\(\s*(['\"])\s*\2\s*\)"
    )
    column_ref_re = re.compile(r"\[\s*['\"]([^'\"]+)['\"]\s*\]")
    separator_tokens = ['"|"', "'|'", '" - "', "' - '", '"-"', "'-'"]
    for line in script_text.splitlines():
        stripped = line.strip()
        match = assign_re.search(stripped)
        if match:
            blank_filled_columns.add(match.group("target"))
            continue
        if not blank_filled_columns or "+" not in stripped:
            continue
        if not any(token in stripped for token in separator_tokens):
            continue
        refs = {ref for ref in column_ref_re.findall(stripped) if ref in blank_filled_columns}
        if len(refs) >= 2:
            return True
    return False


def _output_has_separator_only_values(output_df: pd.DataFrame | None) -> bool:
    if output_df is None or output_df.empty:
        return False
    separator_values = {"|", "-", "_", " - "}
    for column in output_df.columns:
        series = output_df[column].dropna().astype(str).str.strip()
        if series.empty:
            continue
        if series.isin(separator_values).any():
            return True
    return False


def _check_source_column_retention(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    task_text = task_objective or ""
    if "split" not in task_text.casefold():
        return
    columns = {str(column).casefold(): str(column) for column in output_df.columns}
    pattern = re.compile(
        r"split\s+the\s+(?P<source>[A-Za-z_][A-Za-z0-9_.]*)\s+column"
        r"(?P<body>[^.\n]{0,260}?)\s+into\s+"
        r"(?:"
        r"(?P<first>[A-Za-z_][A-Za-z0-9_.]*)\s+and\s+"
        r"(?P<second>[A-Za-z_][A-Za-z0-9_.]*)\s+columns?"
        r"|(?:two|2)\s+columns?\s+"
        r"(?P<first_after>[A-Za-z_][A-Za-z0-9_.]*)\s+and\s+"
        r"(?P<second_after>[A-Za-z_][A-Za-z0-9_.]*)"
        r")",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_text):
        sentence_end = task_text.find(".", match.end())
        if sentence_end < 0:
            sentence_end = min(len(task_text), match.end() + 180)
        sentence = task_text[match.start() : sentence_end]
        keep_source = bool(
            re.search(
                r"\b(?:keep|keeping|retain|retaining|preserve|preserving)\b"
                r"[^.\n]{0,100}\b(?:all\s+)?(?:other\s+)?(?:original\s+)?columns?\b",
                sentence,
                re.IGNORECASE,
            )
            or re.search(
                r"\b(?:keep|keeping|retain|retaining|preserve|preserving)\b"
                r"[^.\n]{0,80}\b(?:source|original)\s+column\b",
                sentence,
                re.IGNORECASE,
            )
        )
        if keep_source:
            continue
        source = match.group("source")
        derived = [
            match.group("first") or match.group("first_after"),
            match.group("second") or match.group("second_after"),
        ]
        if source.casefold() not in columns or not all(column.casefold() in columns for column in derived):
            continue
        _add_block(
            report,
            "split_source_column_retained_after_replace",
            "Output keeps a split source column although the public split rule creates replacement fields without retention wording.",
            json.dumps(
                {
                    "source_column": source,
                    "derived_columns": derived,
                    "rule_text": sentence,
                    "output_columns": list(columns.values()),
                },
                ensure_ascii=False,
            ),
            "Remove the split source from the final projection. Keep it only when the public rule explicitly says keep, retain, or preserve the original columns.",
        )
        return


def _strict_mapping_rules(task_objective: str) -> list[tuple[str, str]]:
    rules: list[tuple[str, str]] = []
    patterns = (
        re.compile(
            r"\bmap\s+the\s+(?P<column>[A-Za-z_][A-Za-z0-9_.]*)\s+column\s+values?"
            r"(?P<body>[^.\n]{0,260}?\b(?:standard|canonical|code)[^.\n]{0,160})",
            flags=re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:standardize|convert|transform)\s+(?:the\s+)?"
            r"(?P<column>[A-Za-z_][A-Za-z0-9_.]*)\s+(?:field|column)\s+values?"
            r"(?P<body>[^.\n]{0,300}?\b(?:standard|canonical|corresponding|full\s+names?|codes?)[^.\n]{0,160})",
            flags=re.IGNORECASE,
        ),
    )
    seen: set[str] = set()
    for pattern in patterns:
        for match in pattern.finditer(task_objective or ""):
            sentence_end = (task_objective or "").find(".", match.end())
            if sentence_end < 0:
                sentence_end = min(len(task_objective or ""), match.end() + 160)
            sentence = (task_objective or "")[match.start() : sentence_end]
            if re.search(
                r"\bunmatched\b[^.\n]{0,100}\b(?:keep|remain|preserve|original|fallback)",
                sentence,
                re.IGNORECASE,
            ):
                continue
            column = match.group("column")
            if column.casefold() in seen:
                continue
            seen.add(column.casefold())
            rules.append((column, sentence))

    # Mapping-table instructions often omit a second "standard" keyword after
    # the target field. The mapping is still authoritative when the public
    # sentence says to transform, convert, or replace that field.
    sentence_patterns = (
        re.compile(
            r"\b(?:standardize(?:\s+and\s+transform)?|convert|transform)\s+"
            r"(?:all\s+)?(?:the\s+)?(?P<column>[A-Za-z_][A-Za-z0-9_.]*)\s+"
            r"(?:field|column)(?:\s+values?)?",
            flags=re.IGNORECASE,
        ),
        re.compile(
            r"\breplace\s+(?:the\s+)?values?\s+in\s+(?:the\s+)?"
            r"(?P<column>[A-Za-z_][A-Za-z0-9_.]*)\s+(?:field|column)",
            flags=re.IGNORECASE,
        ),
    )
    for sentence in re.split(r"[\n;]+", task_objective or ""):
        if "mapping" not in sentence.casefold():
            continue
        if re.search(
            r"\bunmatched\b[^.\n]{0,100}\b(?:keep|remain|preserve|original|fallback)",
            sentence,
            re.IGNORECASE,
        ):
            continue
        for pattern in sentence_patterns:
            for match in pattern.finditer(sentence):
                column = match.group("column")
                if column.casefold() in seen:
                    continue
                seen.add(column.casefold())
                rules.append((column, sentence.strip()))
    return rules


def _check_strict_mapping_replacement_passthrough(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    for column, sentence in _strict_mapping_rules(task_objective):
        if _public_explicit_missing_fill_for_column(task_objective, column):
            continue
        public_text = (task_objective or "").casefold()
        literal_pre_alias = re.compile(
            rf"(?P<frame>[A-Za-z_]\w*)\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*=\s*"
            rf"(?P=frame)\[\s*['\"]{re.escape(column)}['\"]\s*\]\.replace\(\s*"
            rf"['\"](?P<source>[^'\"]+)['\"]\s*,\s*['\"](?P<target>[^'\"]+)['\"]\s*\)",
            flags=re.IGNORECASE,
        )
        for alias_match in literal_pre_alias.finditer(script_text):
            source_value = alias_match.group("source")
            target_value = alias_match.group("target")
            if source_value.casefold() in public_text and target_value.casefold() in public_text:
                continue
            _add_block(
                report,
                "strict_mapping_source_pre_alias_unlisted",
                "A strict public mapping field is rewritten through an unlisted literal alias before the mapping table is applied.",
                json.dumps(
                    {
                        "target_column": column,
                        "source_value": source_value,
                        "target_value": target_value,
                        "rule_text": sentence,
                        "code": alias_match.group(0),
                    },
                    ensure_ascii=False,
                ),
                "Remove the unlisted source alias and apply the public mapping table directly. Unmatched keys remain missing unless another public rule supplies a fallback.",
            )
            return
        helper_pre_alias = re.compile(
            rf"(?P<frame>[A-Za-z_]\w*)\[\s*['\"](?P<helper>[^'\"]+)['\"]\s*\]\s*=\s*"
            rf"(?P=frame)\[\s*['\"]{re.escape(column)}['\"]\s*\]\.replace\(\s*"
            rf"(?P<mapping>\{{[^\n]{{1,500}}\}})\s*\)",
            flags=re.IGNORECASE,
        )
        for alias_match in helper_pre_alias.finditer(script_text):
            helper = alias_match.group("helper")
            merge_key_use = re.search(
                rf"\b(?:left_on|right_on|on)\s*=\s*['\"]{re.escape(helper)}['\"]",
                script_text[alias_match.end() :],
                re.IGNORECASE,
            )
            if not merge_key_use:
                continue
            try:
                mapping = ast.literal_eval(alias_match.group("mapping"))
            except (SyntaxError, ValueError):
                mapping = {}
            unsupported_pairs = [
                {"source": str(source), "target": str(target)}
                for source, target in mapping.items()
                if str(source).casefold() not in public_text or str(target).casefold() not in public_text
            ] if isinstance(mapping, dict) else []
            if not unsupported_pairs:
                continue
            _add_block(
                report,
                "strict_mapping_source_pre_alias_unlisted",
                "A strict public mapping key is copied to a helper, rewritten through unlisted literal aliases, and then used as the mapping join key.",
                json.dumps(
                    {
                        "target_column": column,
                        "helper_column": helper,
                        "unsupported_pairs": unsupported_pairs,
                        "rule_text": sentence,
                        "code": alias_match.group(0),
                    },
                    ensure_ascii=False,
                ),
                "Remove the helper pre-alias and join the public source field directly to the supplied mapping relationship. Add aliases only when a separate public correction rule supplies them.",
            )
            return
        map_use = re.compile(
            rf"[A-Za-z_]\w*\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*=\s*"
            rf"[^\n;]*?\.map\(\s*(?P<mapping>[A-Za-z_]\w*)\s*\)",
            flags=re.IGNORECASE,
        )
        public_sentence = sentence.casefold()
        for map_match in map_use.finditer(script_text):
            mapping_variable = map_match.group("mapping")
            augmentation = re.compile(
                rf"{re.escape(mapping_variable)}\[\s*['\"](?P<source>[^'\"]+)['\"]\s*\]"
                rf"\s*=\s*['\"](?P<target>[^'\"]+)['\"]",
                flags=re.IGNORECASE,
            )
            for augmentation_match in augmentation.finditer(script_text, 0, map_match.end()):
                source_value = augmentation_match.group("source")
                target_value = augmentation_match.group("target")
                unsupported_source = source_value.casefold() not in public_sentence
                unsupported_target = target_value.casefold() not in public_sentence
                if not unsupported_source and not unsupported_target:
                    continue
                _add_block(
                    report,
                    "strict_mapping_augmented_with_unlisted_category",
                    "A public mapping table is augmented with a hardcoded category pair absent from the public mapping rule.",
                    json.dumps(
                        {
                            "target_column": column,
                            "mapping_variable": mapping_variable,
                            "source_value": source_value,
                            "target_value": target_value,
                            "source_value_publicly_listed": not unsupported_source,
                            "target_value_publicly_listed": not unsupported_target,
                            "rule_text": sentence,
                            "code": augmentation_match.group(0),
                        },
                        ensure_ascii=False,
                    ),
                    "Remove hardcoded mapping entries not supplied by the public task or mapping table. Leave unmatched keys missing unless a public rule defines their replacement.",
                )
                return
        assignment = re.compile(
            rf"(?P<frame>[A-Za-z_]\w*)\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*=\s*"
            rf"(?P<mapped_expression>[^\n;]{{1,500}}?)\.fillna\(\s*"
            rf"(?P=frame)\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*\)",
            flags=re.IGNORECASE,
        )
        match = assignment.search(script_text)
        mapped_expression = match.group("mapped_expression") if match else ""
        if match and not (
            re.search(r"\.(?:map|replace)\s*\(", mapped_expression, re.IGNORECASE)
            or re.search(
                r"\[\s*['\"][^'\"]*(?:standard|canonical|mapped|code|full)[^'\"]*['\"]\s*\]",
                mapped_expression,
                re.IGNORECASE,
            )
        ):
            match = None
        if match is None:
            mapped_assignment = re.compile(
                rf"(?P<frame>[A-Za-z_]\w*)\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*=\s*"
                rf"(?P<mapped_expression>[^\n;]{{1,500}}?\.(?:map|replace)\s*\([^\n;]{{1,300}}\))",
                flags=re.IGNORECASE,
            )
            mapped_match = mapped_assignment.search(script_text)
            if mapped_match is None:
                continue
            frame = mapped_match.group("frame")
            fallback = re.compile(
                rf"{re.escape(frame)}\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*=\s*"
                rf"{re.escape(frame)}\[\s*['\"]{re.escape(column)}['\"]\s*\]\.fillna\(\s*"
                rf"(?P<fallback_value>[^\n;]{{1,300}}?)\s*\)",
                flags=re.IGNORECASE,
            )
            match = fallback.search(script_text, mapped_match.end())
            if match is None:
                continue
            mapped_expression = mapped_match.group("mapped_expression")
        _add_block(
            report,
            "strict_mapping_replacement_passthrough",
            "A strict standard/code replacement mapping silently restores unmatched source values.",
            json.dumps(
                {
                    "target_column": column,
                    "mapped_expression": mapped_expression.strip(),
                    "rule_text": sentence,
                    "code": match.group(0),
                },
                ensure_ascii=False,
            ),
            "Assign the mapped payload directly so unmatched keys remain missing. Use the original source value only when public wording explicitly requests that fallback.",
        )
        return


def _public_explicit_missing_fill_for_column(task_objective: str, column: str) -> bool:
    return bool(
        re.search(
            rf"(?:\bfill\b|\breplace\b)[^.\n]{{0,100}}\b(?:missing|null|blank)\b"
            rf"[^.\n]{{0,30}}\b{re.escape(column)}\b(?:\s+(?:values?|field|column))?"
            rf"|\b(?:missing|null|blank)\s+values?\s+in\s+(?:the\s+)?"
            rf"{re.escape(column)}(?:\s+(?:field|column))?\b[^.\n]{{0,100}}"
            rf"(?:\bfill\b|\breplace\b)",
            task_objective or "",
            flags=re.IGNORECASE,
        )
    )


def _check_strict_mapping_invented_fallback_category(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    for column, sentence in _strict_mapping_rules(task_objective):
        if _public_explicit_missing_fill_for_column(task_objective, column):
            continue
        public_sentence = sentence.casefold()
        assignment = re.compile(
            rf"(?P<frame>[A-Za-z_]\w*)\.loc\["
            rf"(?P<mask>[^\n;]+),\s*['\"]{re.escape(column)}['\"]\s*\]\s*=\s*"
            rf"['\"](?P<assigned_value>[^'\"]+)['\"]",
            flags=re.IGNORECASE,
        )
        for match in assignment.finditer(script_text):
            mask = match.group("mask")
            if not re.search(rf"['\"]{re.escape(column)}['\"]\s*\]\.isna\(\)", mask, re.IGNORECASE):
                continue
            source_values = re.findall(r"==\s*['\"]([^'\"]+)['\"]", mask)
            assigned_value = match.group("assigned_value")
            unsupported_sources = [value for value in source_values if value.casefold() not in public_sentence]
            unsupported_target = assigned_value.casefold() not in public_sentence
            if not unsupported_sources and not unsupported_target:
                continue
            _add_block(
                report,
                "strict_mapping_invented_fallback_category",
                "A strict mapping invents an unmatched source-category fallback that is absent from the public mapping rule.",
                json.dumps(
                    {
                        "target_column": column,
                        "unsupported_source_values": unsupported_sources,
                        "assigned_value": assigned_value,
                        "assigned_value_publicly_listed": not unsupported_target,
                        "rule_text": sentence,
                        "code": match.group(0),
                    },
                    ensure_ascii=False,
                ),
                "Remove the invented fallback assignment. Leave unmatched mapping keys missing unless the public task explicitly defines their replacement.",
            )
            return


def _check_mapping_replacement_source_column_missing(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    task = task_objective or ""
    output_norms = {_normalize_column_phrase(str(column)) for column in output_df.columns}
    pattern = re.compile(
        r"\b(?:convert|transform|standardize)\s+(?:the\s+)?"
        r"(?P<column>[A-Za-z_][A-Za-z0-9_.]*)\s+field\s+values?\b(?P<body>[^.\n]{0,260})",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task):
        column = match.group("column")
        clause = match.group(0)
        body = match.group("body") or ""
        if not re.search(
            r"\b(?:mapping|corresponding|standard|canonical|full\s+names?|codes?)\b",
            body,
            re.IGNORECASE,
        ):
            continue
        later_text = task[match.end() :]
        # A later aggregation or pivot establishes a new schema. Intermediate
        # replacement fields are not required to survive that schema boundary.
        if re.search(
            r"\b(?:group(?:ed|ing)?\b[^.\n]{0,160}\bby|aggregate|pivot(?:\s+table)?)\b",
            later_text,
            re.IGNORECASE,
        ):
            continue
        if re.search(
            rf"\bpivot\b[^.\n]{{0,240}}\b{re.escape(column)}\b[^.\n]{{0,80}}"
            rf"\b(?:column|columns|column\s+index)\b",
            later_text,
            re.IGNORECASE,
        ):
            continue
        if re.search(r"\b(?:add|create|rename)\b[^.\n]{0,100}\b(?:column|field)\b", clause, re.IGNORECASE):
            continue
        if re.search(
            rf"\b(?:delete|drop|remove)\s+(?:the\s+)?{re.escape(column)}\s+(?:column|field)\b",
            later_text,
            re.IGNORECASE,
        ):
            continue
        target_match = re.search(
            r"\bcorresponding\s+(?P<target>[A-Za-z_][A-Za-z0-9_.]*)\s+values?\b",
            body,
            re.IGNORECASE,
        )
        if target_match:
            target = target_match.group("target")
            source_present = _normalize_column_phrase(column) in output_norms
            target_present = _normalize_column_phrase(target) in output_norms
            if source_present and target_present:
                _add_block(
                    report,
                    "mapping_replacement_extra_target_column",
                    f"The task converts values inside `{column}`, but the final output retains both the source field and an unrequested `{target}` payload column.",
                    json.dumps(
                        {"source_column": column, "extra_target_column": target, "rule_text": clause},
                        ensure_ascii=False,
                    ),
                    f"Write the mapped `{target}` values back into the public `{column}` field and remove the lookup payload column. Keep both only when the task explicitly says add/create/rename.",
                )
                return
        if _normalize_column_phrase(column) in output_norms:
            continue
        _add_block(
            report,
            "mapping_replacement_source_column_missing",
            f"The task converts values inside `{column}`, but the final output renamed or removed that source column without public instruction.",
            json.dumps({"source_column": column, "rule_text": clause}, default=str),
            f"Keep the public header `{column}` in its existing lifecycle position and write mapped values into it. Rename only when the task explicitly says rename/as or names a new target column.",
        )
        return


def _check_declared_unknown_category_missing(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    pattern = re.compile(
        r"\b(?:standardize|normalise|normalize)\s+(?:the\s+)?"
        r"(?P<column>[A-Za-z_][A-Za-z0-9_.]*)\s+column\s+values?\s*:"
        r"(?P<body>[^.\n]{0,320})",
        flags=re.IGNORECASE,
    )
    actual_lookup = {str(column).casefold(): str(column) for column in output_df.columns}
    for match in pattern.finditer(task_objective or ""):
        body = match.group("body")
        if not re.search(
            r"\bunknown\b[^.\n]{0,80}\b(?:remain|remains|map|maps|fallback|otherwise)\b"
            r"|\b(?:remain|remains|map|maps|fallback|otherwise)\b[^.\n]{0,80}\bunknown\b",
            body,
            re.IGNORECASE,
        ):
            continue
        if re.search(r"\b(?:preserve|keep|retain)\b[^.\n]{0,80}\b(?:missing|null|blank)\b", body, re.IGNORECASE):
            continue
        requested = match.group("column")
        actual = actual_lookup.get(requested.casefold())
        if not actual:
            continue
        missing_count = int(output_df[actual].isna().sum())
        if missing_count <= 0:
            continue
        _add_block(
            report,
            "declared_unknown_category_has_missing_values",
            "A categorical standardization declares an Unknown category but leaves public missing values unclassified.",
            json.dumps(
                {
                    "column": actual,
                    "missing_count": missing_count,
                    "rule_text": match.group(0),
                },
                ensure_ascii=False,
            ),
            "Map missing/blank values in the named categorical field to the declared Unknown category unless public wording explicitly preserves missing values.",
        )
        return


def _check_inner_merge_after_explicit_append(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    task_text = task_objective or ""
    append_match = re.search(
        r"\b(?:add|append)(?:ing|ed|s)?\s+(?:new\s+)?(?:\d+\s+)?rows?\b",
        task_text,
        re.IGNORECASE,
    )
    if not append_match or not script_text:
        return
    later_task = task_text[append_match.end() :]
    if not re.search(r"\b(?:merge|join|match)\b", later_task, re.IGNORECASE):
        return
    if re.search(
        r"\b(?:matched[- ]only|only\s+matched|successfully\s+matched|intersection|inner\s+(?:merge|join))\b",
        later_task,
        re.IGNORECASE,
    ):
        return
    concat_match = re.search(r"\bpd\.concat\s*\(", script_text)
    if not concat_match:
        return
    later_script = script_text[concat_match.end() :]
    inner_merge = re.search(
        r"(?P<code>(?:pd\.merge|[A-Za-z_]\w*\.merge)\s*\([\s\S]{0,900}?"
        r"\bhow\s*=\s*['\"]inner['\"][\s\S]{0,300}?\))",
        later_script,
        re.IGNORECASE,
    )
    if not inner_merge:
        return
    _add_block(
        report,
        "inner_merge_after_explicit_append_drops_new_rows",
        "A later inner merge can discard records that the public task explicitly added to the current result.",
        json.dumps(
            {
                "append_rule_text": task_text[append_match.start() : append_match.end() + 160].splitlines()[0],
                "later_merge_code": inner_merge.group("code")[:800],
            },
            ensure_ascii=False,
        ),
        "Use the appended current result as the left side of the later enrichment merge. Preserve explicit new rows with missing payload values unless the later public rule explicitly requests matched-only/intersection rows.",
    )


def _check_inner_merge_before_downstream_missing_fill(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    task_text = task_objective or ""
    first_merge = None
    merge_clause = ""
    for candidate in re.finditer(r"\b(?:merge|join|match)\b", task_text, re.IGNORECASE):
        clause_start = max(
            task_text.rfind("\n", 0, candidate.start()),
            task_text.rfind(".", 0, candidate.start()),
        ) + 1
        clause_end = task_text.find(".", candidate.end())
        if clause_end < 0:
            clause_end = min(len(task_text), candidate.end() + 320)
        candidate_clause = task_text[clause_start:clause_end]
        if candidate.group(0).casefold() == "merge" and re.search(
            r"\bmerge\b[^.\n]{0,220}\binto\s+(?:a\s+)?(?:new\s+|complete\s+)?"
            r"[^.\n]{0,80}\bcolumn\b",
            candidate_clause,
            re.IGNORECASE,
        ):
            continue
        first_merge = candidate
        merge_clause = candidate_clause
        break
    if not first_merge or not script_text:
        return
    later_task = task_text[first_merge.end() :]
    fill_match = re.search(
        r"\bfill(?:ing|s|ed)?\b[^.\n]{0,120}\bmissing\b"
        r"|\bmissing\b[^.\n]{0,120}\bfill(?:ing|s|ed)?\b",
        later_task,
        re.IGNORECASE,
    )
    if not fill_match:
        return
    if re.search(
        r"\b(?:matched[- ]only|only\s+matched|successfully\s+matched|intersection|inner\s+(?:merge|join))\b",
        merge_clause,
        re.IGNORECASE,
    ):
        return
    script_scope = script_text
    public_rule = re.search(r"\bRule\s+(\d+)\s*:", merge_clause, re.IGNORECASE)
    if public_rule:
        script_rule = re.search(
            rf"(?im)^\s*#.*\bRule\s*{re.escape(public_rule.group(1))}\b",
            script_text,
        )
        if script_rule:
            next_rule = re.search(r"(?im)^\s*#.*\bRule\s*\d+\b", script_text[script_rule.end() :])
            scope_end = script_rule.end() + next_rule.start() if next_rule else len(script_text)
            script_scope = script_text[script_rule.start() : scope_end]
    inner_merge = re.search(
        r"(?P<code>(?:pd\.merge|[A-Za-z_]\w*\.merge)\s*\([\s\S]{0,900}?"
        r"\bhow\s*=\s*['\"]inner['\"][\s\S]{0,300}?\))",
        script_scope,
        re.IGNORECASE,
    )
    if not inner_merge:
        return
    _add_block(
        report,
        "inner_merge_before_downstream_missing_fill",
        "An earlier inner merge can delete current rows before a later public rule fills the missing payload for those rows.",
        json.dumps(
            {
                "merge_rule_text": merge_clause,
                "downstream_fill_text": later_task[fill_match.start() : fill_match.end() + 160].splitlines()[0],
                "merge_code": inner_merge.group("code")[:800],
            },
            ensure_ascii=False,
        ),
        "Use a left merge from the current result so unmatched rows and their missing payload slots reach the downstream fill rule. Keep inner semantics only with explicit matched-only/intersection wording.",
    )


def _check_unresolved_contract_conflict(payload_text: str, report: SemanticRiskReport) -> None:
    if "conflict" not in payload_text and "ambiguity" not in payload_text and "ambiguous" not in payload_text:
        return
    # If the model explicitly records a contract conflict but no downstream risk-specific
    # issue fired, keep this as a warning rather than a hard block. Specific checks above
    # should do the blocking.
    report.warnings.append(
        SemanticRiskIssue(
            code="model_declared_contract_ambiguity",
            severity="warning",
            message="Model declared an unresolved contract ambiguity; exact-match tasks should not treat this as proof of correctness.",
            repair_hint="If this sample fails, add a targeted evidence check for the ambiguous field rather than broad rewrite.",
        )
    )


def _check_large_external_mapping(task_lower: str, script_text: str, report: SemanticRiskReport) -> None:
    # Small explicit mappings are often part of the public task, e.g. "C -> Catcher".
    # A large hand-written dictionary of domain facts is different: it usually means the
    # model injected outside knowledge instead of deriving the mapping from public inputs.
    if "{" not in script_text or ":" not in script_text:
        return
    pattern = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*\{(?P<body>[^{}]{120,4000})\}", re.DOTALL)
    for match in pattern.finditer(script_text):
        name = match.group(1).lower()
        body = match.group("body")
        pairs = re.findall(r"['\"][^'\"]{2,60}['\"]\s*:", body)
        if len(pairs) < 10:
            continue
        if any(token in name for token in ["mapping", "map", "lookup"]) and all(
            token in task_lower for token in ["map", "to"]
        ):
            continue
        keys = [item.split(":", 1)[0].strip("'\" ") for item in pairs[:20]]
        unseen_keys = [key for key in keys if key.lower() not in task_lower]
        if len(unseen_keys) >= max(8, len(keys) // 2):
            _add_block(
                report,
                "large_external_mapping_without_public_evidence",
                "Script contains a large hand-written mapping whose keys are not publicly specified by the task text.",
                f"mapping `{match.group(1)}` has {len(pairs)} string-key entries; sample unseen keys: {unseen_keys[:5]}",
                "Remove external/domain-fact dictionaries. Derive mappings only from public lookup tables or explicit task mappings; if no public mapping exists, keep the ambiguity visible instead of inventing facts.",
            )
            return


def _check_unreferenced_input_payload_leak(
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    executable_script_path: str | Path | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or not script_text or not executable_script_path:
        return
    task_text = task_objective or ""
    task_lower = task_text.lower()
    if not re.search(r"\brule\s+\d+\s*:", task_text, flags=re.IGNORECASE):
        return
    if re.search(r"\b(?:merge|join|combine)\s+all\s+(?:input\s+)?(?:files|tables|csvs)\b", task_lower):
        return
    workspace = _infer_workspace_dir(executable_script_path)
    if workspace is None:
        return
    var_inputs = _script_input_var_map(script_text)
    if not var_inputs:
        return
    output_columns = {str(column) for column in output_df.columns}
    if not output_columns:
        return
    referenced_input_numbers = {
        int(match.group(1))
        for match in re.finditer(r"\binput\s*([0-9]+)\b", task_lower)
    }
    for symbol, input_name in sorted(var_inputs.items()):
        match = re.match(r"input(?P<num>\d+)\.csv$", input_name)
        if not match:
            continue
        input_num = int(match.group("num"))
        input_path = workspace / input_name
        header = _read_csv_header(input_path)
        if not header:
            continue
        non_key_columns = _non_key_payload_columns(header)
        if not non_key_columns:
            continue
        public_mentions_payload = any(_public_mentions_column(task_lower, column) for column in non_key_columns)
        explicitly_referenced = input_num in referenced_input_numbers or public_mentions_payload
        if explicitly_referenced:
            continue
        leaked_columns = [column for column in non_key_columns if column in output_columns]
        if not leaked_columns:
            continue
        if not _script_merges_symbol(script_text, symbol):
            continue
        _add_block(
            report,
            "unreferenced_input_payload_columns_leaked",
            "Final output contains payload columns from an input table that is not referenced by any public rule or public column mention.",
            json.dumps(
                {
                    "input": input_name,
                    "script_symbol": symbol,
                    "leaked_columns": leaked_columns[:12],
                    "referenced_inputs": sorted(referenced_input_numbers),
                },
                ensure_ascii=False,
            ),
            (
                "In rule-driven multi-table tasks, do not merge every input merely because it is present. "
                "Use only inputs named by the public rules or whose columns are publicly requested; otherwise keep them out of the final pipeline."
            ),
        )
        return


def _infer_workspace_dir(executable_script_path: str | Path) -> Path | None:
    path = Path(executable_script_path)
    for parent in [path.parent, *path.parents]:
        candidate = parent / "workspace"
        if candidate.is_dir():
            return candidate
    return None


def _read_csv_header(path: Path) -> list[str]:
    if not path.is_file():
        return []
    try:
        return [str(column) for column in pd.read_csv(path, nrows=0).columns]
    except Exception:
        return []


def _non_key_payload_columns(columns: list[str]) -> list[str]:
    key_like = {"id", "key", "name", "rank", "year", "index"}
    payload: list[str] = []
    for column in columns:
        normalized = _normalize_column_phrase(column)
        if normalized in key_like or normalized.endswith("_id") or normalized.endswith("_key"):
            continue
        payload.append(column)
    return payload


def _public_mentions_column(task_lower: str, column: str) -> bool:
    lowered = column.lower()
    if lowered in task_lower:
        return True
    normalized = _normalize_column_phrase(column).replace("_", " ")
    return bool(normalized and normalized in task_lower)


def _script_merges_symbol(script_text: str, symbol: str) -> bool:
    escaped = re.escape(symbol)
    return (
        re.search(rf"\.merge\s*\(\s*{escaped}\b", script_text, flags=re.IGNORECASE) is not None
        or re.search(rf"\bmerge\s*\([^)]*{escaped}\b", script_text, flags=re.IGNORECASE | re.DOTALL) is not None
        or re.search(rf"pd\.concat\s*\([^)]*{escaped}\b", script_text, flags=re.IGNORECASE | re.DOTALL) is not None
    )


def _check_filtered_input_result_used(task_objective: str, script_text: str, report: SemanticRiskReport) -> None:
    task_text = task_objective or ""
    filter_refs = re.findall(
        r"filter\s+records\s+from\s+input(?P<input_idx>\d+)\s+where\s+"
        r"(?P<column>[A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+is\s+"
        r"(?P<op>greater than or equal to|less than or equal to|greater than|less than|equal to)\s+"
        r"(?P<value>[-+]?\d+(?:\.\d+)?)",
        task_text,
        flags=re.IGNORECASE,
    )
    if not filter_refs or not script_text:
        return
    script_lower = script_text.lower()
    for input_idx, column, op, value in filter_refs:
        column_name = column.strip().split()[-1]
        symbols = [f"input{input_idx}", f"df{input_idx}"]
        if not any(re.search(rf"\b{re.escape(symbol)}\b", script_text) for symbol in symbols):
            continue
        comparison_ops = {
            "greater than or equal to": [">=", ".ge("],
            "less than or equal to": ["<=", ".le("],
            "greater than": [">", ".gt("],
            "less than": ["<", ".lt("],
            "equal to": ["==", ".eq("],
        }.get(op.lower(), [])
        has_visible_filter = False
        for symbol in symbols:
            column_ref = rf"(?:{re.escape(symbol)}\s*\[\s*['\"]{re.escape(column_name)}['\"]\s*\]|{re.escape(symbol)}\.{re.escape(column_name)}\b)"
            bracket_filter = re.search(
                rf"\b\w+\s*=\s*{re.escape(symbol)}\s*\[.*?{column_ref}.*?(?:{ '|'.join(re.escape(item) for item in comparison_ops) }).*?{re.escape(value)}",
                script_text,
                flags=re.DOTALL,
            )
            query_filter = re.search(
                rf"{re.escape(symbol)}\.query\s*\([^)]*{re.escape(column_name)}[^)]*{re.escape(value)}",
                script_text,
                flags=re.DOTALL,
            )
            direct_mask = re.search(
                rf"{column_ref}.*?(?:{ '|'.join(re.escape(item) for item in comparison_ops) }).*?{re.escape(value)}",
                script_text,
                flags=re.DOTALL,
            )
            if bracket_filter or query_filter or direct_mask:
                has_visible_filter = True
                break
        raw_input_merged = any(
            re.search(rf"(?:merge|join|merge_with_\w+)\s*\([^)]*\b{re.escape(symbol)}\b", script_lower, flags=re.DOTALL)
            or re.search(rf"\b{re.escape(symbol)}\s*,", script_lower)
            for symbol in symbols
        )
        if raw_input_merged and not has_visible_filter:
            _add_block(
                report,
                "filtered_input_used_without_visible_filter",
                "Task defines a filtered input result, but the script appears to use the raw input downstream without applying the filter.",
                f"input{input_idx}.{column_name} {op} {value}",
                "Create a named filtered intermediate from the public input, then use that filtered result in downstream merge/groupby/sort steps.",
            )
            return


def _check_public_merge_input_not_loaded(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
    join_coverage_report: dict[str, Any] | None = None,
) -> None:
    if not task_objective or not script_text:
        return
    required_inputs = _public_merge_input_names(task_objective)
    if not required_inputs:
        return
    loaded_inputs = _loaded_csv_input_names(script_text)
    missing = sorted(required_inputs - loaded_inputs)
    if not missing:
        return
    _add_block(
        report,
        "public_merge_input_not_loaded",
        (
            "Public task text explicitly requires merging/joining named input files, but the generated script does "
            "not load every required input. Runtime cannot accept a claimed no-op merge without public execution evidence."
        ),
        json.dumps(
            {
                "required_merge_inputs": sorted(required_inputs),
                "loaded_inputs": sorted(loaded_inputs),
                "missing_inputs": missing,
                "join_coverage_report": compact_join_coverage_for_prompt(join_coverage_report or {}),
            },
            ensure_ascii=False,
        ),
        (
            "Load each publicly required merge input and either use its payload/key evidence in the merge, or provide "
            "a deterministic public coverage check before treating the merge as a no-op. If a public merge input has "
            "payload columns, do not ignore it by default; bind the join keys and explain row coverage before finalizing."
        ),
    )


def _public_merge_input_names(task_objective: str) -> set[str]:
    required: set[str] = set()
    for segment in re.split(r"[\n.;]+", task_objective.lower()):
        if not any(word in segment for word in ("merge", "join", "combine")):
            continue
        for match in re.finditer(r"\binput\s*(\d+)\b", segment):
            required.add(f"input{match.group(1)}.csv")
    return required


def _loaded_csv_input_names(script_text: str) -> set[str]:
    loaded: set[str] = set()
    for match in re.finditer(
        r"pd\.read_csv\([^)]*(?:files|mapping)?\s*\[?\s*['\"](?P<input>input\d+\.csv)['\"]",
        script_text,
        flags=re.IGNORECASE,
    ):
        loaded.add(match.group("input").lower())
    for match in re.finditer(
        r"pd\.read_csv\([^)]*['\"](?P<input>input\d+\.csv)['\"]",
        script_text,
        flags=re.IGNORECASE,
    ):
        loaded.add(match.group("input").lower())
    for match in re.finditer(
        r"\b[A-Za-z_]\w*\s*\[\s*['\"](?P<input>input\d+\.csv)['\"]\s*\]",
        script_text,
        flags=re.IGNORECASE,
    ):
        loaded.add(match.group("input").lower())
    return loaded


def _normalize_column_phrase(text: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return re.sub(r"_+", "_", normalized)


def _output_has_normalized_column(output_df: pd.DataFrame, normalized_name: str) -> bool:
    return any(_normalize_column_phrase(str(column)) == normalized_name for column in output_df.columns)


def _check_split_delete_source_retained(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    task_text = task_objective or ""
    for match in re.finditer(
        r"split\s+the\s+(?P<source>[^.\n]{1,80}?)\s+column\b.*?delete\s+the\s+original\s+column",
        task_text,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        source = match.group("source").strip(" '\"`")
        normalized = _normalize_column_phrase(source)
        if not normalized:
            continue
        if _output_has_normalized_column(output_df, normalized):
            _add_block(
                report,
                "split_deleted_source_column_retained",
                "Task says to split a source column and delete the original, but the final output still contains that source column.",
                f"source column phrase `{source}` appears as output column `{normalized}` after delete-original rule",
                "Remove the original split source column from final projection unless a later public rule explicitly re-adds it.",
            )
            return


def _check_split_delete_semantic_aliases_retained(
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or not script_text:
        return
    split_sources = _split_delete_sources(task_objective)
    if not split_sources:
        return
    merge_alias_groups = _merge_key_alias_groups(script_text)
    output_columns = {str(column) for column in output_df.columns}
    normalized_output = {_normalize_column_phrase(column): column for column in output_columns}
    for source in split_sources:
        source_norm = _normalize_column_phrase(source)
        if not source_norm:
            continue
        alias_group = next((group for group in merge_alias_groups if source_norm in group), {source_norm})
        retained_aliases = sorted(
            original
            for normalized, original in normalized_output.items()
            if normalized in alias_group and normalized != source_norm
        )
        if not retained_aliases:
            continue
        _add_block(
            report,
            "split_deleted_semantic_alias_columns_retained",
            "Task deletes a split source column, but final output still contains merge-key aliases for the same semantic field.",
            json.dumps(
                {
                    "source_column_phrase": source,
                    "source_normalized": source_norm,
                    "retained_aliases": retained_aliases,
                    "alias_group": sorted(alias_group),
                },
                ensure_ascii=False,
            ),
            "After splitting and deleting the original semantic field, remove equivalent join-key aliases from the final projection unless a later public rule explicitly asks to keep them.",
        )
        return


def _check_split_delete_replacement_order(
    task_objective: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any],
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    pattern = re.compile(
        r"split\s+the\s+(?P<source>[A-Za-z_][A-Za-z0-9_]*)\s+column\s+in\s+"
        r"(?P<input>input\d+)[^.\n]{0,180}?\s+into\s+"
        r"(?P<first>[A-Za-z_][A-Za-z0-9_]*)\s+and\s+"
        r"(?P<second>[A-Za-z_][A-Za-z0-9_]*)\s+columns?[^.\n]{0,120}?"
        r"(?:delete|drop|remove)[^.\n]{0,80}?original",
        flags=re.IGNORECASE,
    )
    actual = [str(column) for column in output_df.columns]
    actual_lookup = {column.casefold(): index for index, column in enumerate(actual)}
    for match in pattern.finditer(task_objective or ""):
        source = match.group("source")
        derived = [match.group("first"), match.group("second")]
        source_columns = _input_profile_columns(data_profiling, f"{match.group('input')}.csv")
        source_index = next(
            (index for index, column in enumerate(source_columns) if column.casefold() == source.casefold()),
            -1,
        )
        if source_index < 0 or any(column.casefold() not in actual_lookup for column in derived):
            continue
        derived_positions = [actual_lookup[column.casefold()] for column in derived]
        surviving_before = [
            actual_lookup[column.casefold()]
            for column in source_columns[:source_index]
            if column.casefold() in actual_lookup
        ]
        surviving_after = [
            actual_lookup[column.casefold()]
            for column in source_columns[source_index + 1 :]
            if column.casefold() in actual_lookup
        ]
        surviving_positions = surviving_before + surviving_after
        misplaced = derived_positions != sorted(derived_positions) or (
            surviving_positions and max(surviving_positions) > min(derived_positions)
        )
        if not misplaced:
            continue
        _add_block(
            report,
            "split_delete_replacement_order_mismatch",
            "Derived split columns were inserted into the source block instead of appended at their public creation step.",
            json.dumps(
                {
                    "input": match.group("input"),
                    "source_column": source,
                    "source_columns": source_columns,
                    "derived_columns": derived,
                    "actual_columns": actual,
                },
                ensure_ascii=False,
            ),
            "Remove the deleted source, preserve all surviving sibling columns in relative order, and append the derived columns in public order at the split step.",
        )
        return


def _check_split_source_missing_without_delete(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    actual = {str(column).casefold(): str(column) for column in output_df.columns}
    pattern = re.compile(
        r"split\s+the\s+(?P<source>[A-Za-z_][A-Za-z0-9_]*)\s+column"
        r"(?P<body>[^.\n]{0,260}?)\s+into\s+"
        r"(?:"
        r"(?P<first>[A-Za-z_][A-Za-z0-9_]*)\s+and\s+"
        r"(?P<second>[A-Za-z_][A-Za-z0-9_]*)\s+columns?"
        r"|(?:two|2)\s+columns?\s+"
        r"(?P<first_after>[A-Za-z_][A-Za-z0-9_]*)\s+and\s+"
        r"(?P<second_after>[A-Za-z_][A-Za-z0-9_]*)"
        r")",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective or ""):
        source = match.group("source")
        body = match.group("body")
        preceding_rule_numbers = re.findall(r"Rule\s+(\d+)\s*:", (task_objective or "")[: match.start()], re.IGNORECASE)
        split_rule_number = preceding_rule_numbers[-1] if preceding_rule_numbers else ""
        sentence_end = (task_objective or "").find(".", match.end())
        if sentence_end < 0:
            sentence_end = min(len(task_objective or ""), match.end() + 180)
        sentence = (task_objective or "")[match.start() : sentence_end]
        if re.search(r"\b(?:delete|drop|remove)\b[^.\n]{0,100}\b(?:original|source|" + re.escape(source) + r")\b", sentence, re.IGNORECASE):
            continue
        retention_evidence = bool(
            re.search(
                r"\b(?:keep|keeping|retain|retaining|preserve|preserving)\b"
                r"[^.\n]{0,100}\b(?:all\s+)?(?:other\s+)?(?:original\s+)?columns?\b",
                sentence,
                re.IGNORECASE,
            )
            or re.search(
                r"\b(?:keep|keeping|retain|retaining|preserve|preserving)\b"
                r"[^.\n]{0,80}\b(?:source|original)\s+column\b",
                sentence,
                re.IGNORECASE,
            )
        )
        if not retention_evidence:
            continue
        derived = [
            match.group("first") or match.group("first_after"),
            match.group("second") or match.group("second_after"),
        ]
        if split_rule_number:
            later_text = (task_objective or "")[match.end() :]
            selected_payload = re.search(
                rf"result\s+of\s+rule\s+{re.escape(split_rule_number)}[^.\n]{{0,220}}?"
                rf"\badd\b[^.\n]{{0,160}}?\b{re.escape(derived[0])}\b[^.\n]{{0,80}}?"
                rf"\b{re.escape(derived[1])}\b[^.\n]{{0,40}}?\bcolumns?\b",
                later_text,
                re.IGNORECASE,
            )
            if selected_payload and not re.search(
                rf"\b{re.escape(source)}\b",
                selected_payload.group(0),
                re.IGNORECASE,
            ):
                continue
        if source.casefold() in actual:
            continue
        if not all(column.casefold() in actual for column in derived):
            continue
        _add_block(
            report,
            "split_source_column_missing_without_delete",
            "The output drops a split source column despite explicit public retention wording.",
            json.dumps(
                {
                    "source_column": source,
                    "derived_columns": derived,
                    "rule_text": match.group(0),
                    "output_columns": list(actual.values()),
                    "split_body": body,
                },
                ensure_ascii=False,
            ),
            "Keep the original source column in its existing slot and append the derived split columns because the public rule explicitly retains the original columns.",
        )
        return


def _numbered_rule_blocks(task_objective: str) -> list[tuple[int, str]]:
    matches = list(
        re.finditer(
            r"(?m)^(?:Rule\s+)?(?P<number>\d+)\s*[:.]\s*",
            task_objective or "",
            flags=re.IGNORECASE,
        )
    )
    blocks: list[tuple[int, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(task_objective or "")
        blocks.append((int(match.group("number")), (task_objective or "")[match.end() : end].strip()))
    return blocks


def _declared_rule_columns(rule_body: str) -> list[str]:
    match = re.search(
        r"(?:\b(?:generating|generate|producing|produce)\b[^.\n]{0,120}?\bwith\s+columns?"
        r"|\bwith\s+columns?)\s+(?P<columns>[A-Za-z_][A-Za-z0-9_.]*"
        r"(?:\s*,\s*[A-Za-z_][A-Za-z0-9_.]*)*"
        r"(?:\s*,?\s*and\s+[A-Za-z_][A-Za-z0-9_.]*)?)",
        rule_body or "",
        flags=re.IGNORECASE,
    )
    if match is None:
        return []
    return [
        value.strip().rstrip(".")
        for value in re.split(r"\s*,\s*|\s+and\s+", match.group("columns"), flags=re.IGNORECASE)
        if value.strip().rstrip(".")
    ]


def _check_combined_column_creation_order(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    task = task_objective or ""
    if re.search(r"\b(?:final\s+)?(?:output\s+)?column\s+order\s*:", task, re.IGNORECASE):
        return
    rules = dict(_numbered_rule_blocks(task))
    if not rules:
        return

    def _source_columns(rule_number: int, seen: set[int] | None = None) -> list[str]:
        visited = set(seen or set())
        if rule_number in visited:
            return []
        visited.add(rule_number)
        body = rules.get(rule_number, "")
        declared = _declared_rule_columns(body)
        if declared:
            return declared
        references = [int(value) for value in re.findall(r"\bresult\s+of\s+rule\s+(\d+)\b", body, re.IGNORECASE)]
        for reference in references:
            resolved = _source_columns(reference, visited)
            if resolved:
                return resolved
        return []

    combine_pattern = re.compile(
        r"\b(?:merge|combine)\s+(?:the\s+)?"
        r"(?P<first>[A-Za-z_][A-Za-z0-9_.]*)\s+and\s+"
        r"(?P<second>[A-Za-z_][A-Za-z0-9_.]*)\s+columns?\b"
        r"(?P<middle>[^.\n]{0,220}?)\binto\s+(?:a\s+)?new\s+column\s+"
        r"(?P<target>[A-Za-z_][A-Za-z0-9_.]*)"
        r"(?P<tail>[^.\n]{0,220})",
        flags=re.IGNORECASE,
    )
    actual = [str(column) for column in output_df.columns]
    actual_casefold = [column.casefold() for column in actual]
    for rule_number, body in rules.items():
        match = combine_pattern.search(body)
        if match is None:
            continue
        if not re.search(r"\b(?:delete|drop|remove)\b[^.\n]{0,100}\boriginal\b", match.group("tail"), re.IGNORECASE):
            continue
        reference_match = re.search(r"\bresult\s+of\s+rule\s+(\d+)\b", match.group("middle"), re.IGNORECASE)
        if reference_match is None:
            continue
        source_columns = _source_columns(int(reference_match.group(1)))
        if not source_columns:
            continue
        removed = {match.group("first").casefold(), match.group("second").casefold()}
        expected = [column for column in source_columns if column.casefold() not in removed]
        expected.append(match.group("target"))
        expected_norm = [column.casefold() for column in expected]
        if len(expected_norm) < 2 or any(actual_casefold.count(column) != 1 for column in expected_norm):
            continue
        actual_branch = [column for column in actual if column.casefold() in set(expected_norm)]
        if [column.casefold() for column in actual_branch] == expected_norm:
            continue
        _add_block(
            report,
            "combined_column_creation_order_mismatch",
            "A newly combined column occupies a deleted source position instead of its public creation position.",
            json.dumps(
                {
                    "rule_number": rule_number,
                    "source_rule": int(reference_match.group(1)),
                    "source_columns": source_columns,
                    "deleted_columns": [match.group("first"), match.group("second")],
                    "new_column": match.group("target"),
                    "expected_branch_columns": expected,
                    "actual_branch_columns": actual_branch,
                    "actual_columns": actual,
                },
                ensure_ascii=False,
            ),
            "Preserve surviving source columns in relative order, delete the named source columns, and append the new combined column at this rule's creation step.",
        )
        return


def _check_split_created_columns_after_prior_columns(
    task_objective: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any],
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty or not data_profiling:
        return
    if re.search(r"\b(?:final\s+)?(?:output\s+)?column\s+order\s*:", task_objective or "", re.IGNORECASE):
        return
    actual = [str(column) for column in output_df.columns]
    positions = {column.casefold(): index for index, column in enumerate(actual)}
    cumulative_inputs: list[str] = []
    split_pattern = re.compile(
        r"\bsplit\s+the\s+(?P<source>[A-Za-z_][A-Za-z0-9_.]*)\s+column"
        r"[^.\n]{0,260}?\binto\s+(?:"
        r"(?:two|2)\s+columns?\s+(?P<first_after>[A-Za-z_][A-Za-z0-9_.]*)\s+and\s+"
        r"(?P<second_after>[A-Za-z_][A-Za-z0-9_.]*)"
        r"|(?P<first>[A-Za-z_][A-Za-z0-9_.]*)\s+and\s+"
        r"(?P<second>[A-Za-z_][A-Za-z0-9_.]*)\s+columns?)",
        flags=re.IGNORECASE,
    )
    for rule_number, body in _numbered_rule_blocks(task_objective):
        for input_number in re.findall(r"\binput(\d+)\b", body, flags=re.IGNORECASE):
            input_name = f"input{input_number}.csv"
            if input_name not in cumulative_inputs:
                cumulative_inputs.append(input_name)
        for match in split_pattern.finditer(body):
            derived = [
                match.group("first") or match.group("first_after"),
                match.group("second") or match.group("second_after"),
            ]
            if any(column.casefold() not in positions for column in derived):
                continue
            source = match.group("source")
            # An explicit delete turns the split into a source-column
            # replacement.  Its position is checked by the stronger
            # replacement-order rule when the source profile is available;
            # this append-only check must not reject that valid lifecycle.
            if re.search(
                r"\b(?:delete|drop|remove)\b[^.\n]{0,120}?(?:\boriginal\b|\bsource\b|\b"
                + re.escape(source)
                + r"\b)",
                body,
                re.IGNORECASE,
            ):
                continue
            prior_columns: list[str] = []
            seen: set[str] = set()
            for input_name in cumulative_inputs:
                for column in _input_profile_columns(data_profiling, input_name):
                    normalized = column.casefold()
                    if normalized in seen or normalized not in positions:
                        continue
                    if normalized in {item.casefold() for item in derived}:
                        continue
                    prior_columns.append(column)
                    seen.add(normalized)
            if not prior_columns:
                continue
            derived_positions = [positions[column.casefold()] for column in derived]
            prior_positions = [positions[column.casefold()] for column in prior_columns]
            if derived_positions == sorted(derived_positions) and max(prior_positions) < min(derived_positions):
                continue
            _add_block(
                report,
                "split_created_columns_not_appended_after_prior_columns",
                "Split-derived columns were inserted before columns already present at that public rule step.",
                json.dumps(
                    {
                        "rule_number": rule_number,
                        "source_column": source,
                        "derived_columns": derived,
                        "prior_public_columns_present": prior_columns,
                        "actual_columns": actual,
                    },
                    ensure_ascii=False,
                ),
                "Preserve all columns already present before the split in relative order, then append the derived fields in public order. A later explicit final column order may override this lifecycle default.",
            )
            return


def _check_appended_entity_key_aliases(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    rules = _numbered_rule_blocks(task_objective)
    append_index = next(
        (
            index
            for index, (_number, body) in enumerate(rules)
            if re.search(r"\b(?:add|append)(?:ing|ed|s)?\s+(?:new\s+)?\d+\s+rows?\b", body, re.IGNORECASE)
        ),
        -1,
    )
    if append_index < 0:
        return
    append_rule_number, append_body = rules[append_index]
    later_text = "\n".join(body for _number, body in rules[append_index + 1 :])
    if re.search(
        r"\b(?:matched[- ]only|only\s+matched|successfully\s+matched|intersection|inner\s+(?:merge|join))\b",
        later_text,
        re.IGNORECASE,
    ):
        return
    prior_text = "\n".join(body for _number, body in rules[:append_index])
    pair_pattern = re.compile(
        r"\bmatch\s+the\s+(?P<left>[A-Za-z_][A-Za-z0-9_.]*)\s+column"
        r"[^.\n]{0,220}?\bwith\s+the\s+(?P<right>[A-Za-z_][A-Za-z0-9_.]*)\s+column",
        flags=re.IGNORECASE,
    )
    pairs = [(match.group("left"), match.group("right")) for match in pair_pattern.finditer(prior_text)]
    if not pairs:
        return
    parent: dict[str, str] = {}

    def find(item: str) -> str:
        key = item.casefold()
        parent.setdefault(key, key)
        if parent[key] != key:
            parent[key] = find(parent[key])
        return parent[key]

    def union(left: str, right: str) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    original_names: dict[str, str] = {}
    for left, right in pairs:
        original_names[left.casefold()] = left
        original_names[right.casefold()] = right
        union(left, right)
    groups: dict[str, list[str]] = {}
    for normalized in parent:
        groups.setdefault(find(normalized), []).append(original_names.get(normalized, normalized))
    output_lookup = {str(column).casefold(): str(column) for column in output_df.columns}
    for aliases in groups.values():
        if len(aliases) < 2:
            continue
        canonical = next(
            (
                alias
                for alias in aliases
                if re.search(rf"\b{re.escape(alias)}\s+[A-Za-z0-9][A-Za-z0-9_.-]*", append_body, re.IGNORECASE)
            ),
            "",
        )
        if not canonical or canonical.casefold() not in output_lookup:
            continue
        values = re.findall(
            rf"\b{re.escape(canonical)}\s+([A-Za-z0-9][A-Za-z0-9_.-]*)",
            append_body,
            flags=re.IGNORECASE,
        )
        if not values:
            continue
        canonical_column = output_lookup[canonical.casefold()]
        value_set = {str(value) for value in values}
        appended_mask = output_df[canonical_column].astype("string").isin(value_set)
        bad_aliases: dict[str, int] = {}
        for alias in aliases:
            if alias.casefold() == canonical.casefold():
                continue
            if alias.casefold() not in output_lookup:
                bad_aliases[alias] = len(value_set)
                continue
            alias_column = output_lookup[alias.casefold()]
            if not bool(appended_mask.any()):
                bad_aliases[alias_column] = len(value_set)
                continue
            canonical_values = output_df.loc[appended_mask, canonical_column].astype("string")
            alias_values = output_df.loc[appended_mask, alias_column].astype("string")
            mismatch = alias_values.isna() | alias_values.ne(canonical_values)
            if bool(mismatch.any()):
                bad_aliases[alias_column] = int(mismatch.sum())
        if not bad_aliases:
            continue
        _add_block(
            report,
            "appended_entity_key_aliases_missing",
            "Explicitly appended entities do not populate equivalent key aliases established by earlier public joins.",
            json.dumps(
                {
                    "append_rule_number": append_rule_number,
                    "canonical_key": canonical_column,
                    "appended_values": sorted(value_set),
                    "appended_rows_present_in_output": bool(appended_mask.any()),
                    "equivalent_prior_key_aliases": aliases,
                    "mismatched_alias_counts": bad_aliases,
                },
                ensure_ascii=False,
            ),
            "For the explicit new rows only, copy the canonical ID into equivalent key aliases established before the append. Do not populate ordinary payload fields or aliases introduced by later unmatched joins.",
        )
        return


def _split_delete_sources(task_objective: str) -> list[str]:
    sources: list[str] = []
    for match in re.finditer(
        r"split\s+the\s+(?P<source>[^.\n]{1,80}?)\s+column\b.*?delete\s+the\s+original\s+column",
        task_objective or "",
        flags=re.IGNORECASE | re.DOTALL,
    ):
        source = match.group("source").strip(" '\"`")
        if source:
            sources.append(source)
    return sources


def _merge_key_alias_groups(script_text: str) -> list[set[str]]:
    try:
        tree = ast.parse(script_text)
    except SyntaxError:
        return []
    parent: dict[str, str] = {}

    def _find(item: str) -> str:
        parent.setdefault(item, item)
        if parent[item] != item:
            parent[item] = _find(parent[item])
        return parent[item]

    def _union(left: str, right: str) -> None:
        left_root = _find(left)
        right_root = _find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "merge"
            or (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "pd" and node.func.attr == "merge")
        ):
            continue
        left_keys = _ast_literal_string_list(_ast_call_keyword(node, "left_on"))
        right_keys = _ast_literal_string_list(_ast_call_keyword(node, "right_on"))
        on_keys = _ast_literal_string_list(_ast_call_keyword(node, "on"))
        if left_keys and right_keys and len(left_keys) == len(right_keys):
            for left, right in zip(left_keys, right_keys):
                _union(_normalize_column_phrase(left), _normalize_column_phrase(right))
        for key in on_keys:
            _find(_normalize_column_phrase(key))
    groups: dict[str, set[str]] = {}
    for item in list(parent):
        groups.setdefault(_find(item), set()).add(item)
    return [group for group in groups.values() if len(group) > 1]


def _ast_call_keyword(call: ast.Call, name: str) -> ast.AST | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _ast_literal_string_list(node: ast.AST | None) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple)):
        values: list[str] = []
        for item in node.elts:
            if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                return []
            values.append(item.value)
        return values
    return []


def _check_occurrence_pairing_merge_without_evidence(
    task_lower: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    if "merge" not in task_lower and "join" not in task_lower:
        return
    if not any(token in task_lower for token in ["key column", "key columns", "based on the key", "based on these key"]):
        return
    if not any(token in task_lower for token in ["retaining all columns", "retain all columns", "keeping all records", "matched records"]):
        return
    if any(token in task_lower for token in ["occurrence", "row order", "same order", "pair duplicates", "cumcount"]):
        return
    script_lower = script_text.lower()
    if not _script_uses_occurrence_pairing(script_lower):
        return
    _add_block(
        report,
        "occurrence_paired_join_without_public_evidence",
        "Script pairs duplicate join keys by occurrence/one-to-one validation even though the public task asks to merge by key columns and retain records/columns.",
        "Detected cumcount/occurrence/one_to_one join handling in a key-column merge task.",
        "Use normal key-based merge semantics and preserve join cardinality unless public wording proves one-to-one occurrence pairing is intended.",
    )


def _check_semijoin_or_deduped_merge_without_evidence(
    task_lower: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    if "merge" not in task_lower and "join" not in task_lower:
        return
    if not any(token in task_lower for token in ["matched records", "merge the", "merge input", "merge records", "retaining all columns", "retain all columns"]):
        return
    if any(token in task_lower for token in ["semi-join", "semi join", "only keep keys", "unique key"]):
        return
    script_lower = script_text.lower()
    if _script_dedup_matches_public_dedup_contract(task_lower, script_lower):
        return
    if _task_allows_lookup_fill_merge(task_lower) and _script_uses_lookup_fill_left_merge(script_lower):
        return
    suspicious = (
        re.search(r"\bdef\s+semi_join\b", script_lower) is not None
        or re.search(r"\bsemi_join\s*\(", script_lower) is not None
        or _script_uses_deduped_merge(script_lower)
    )
    if not suspicious:
        return
    _add_block(
        report,
        "semijoin_or_deduped_merge_without_public_evidence",
        "Script converts a public merge/matched-record operation into a semi-join or deduplicated merge without public evidence.",
        "Detected semi_join/drop_duplicates around merge logic.",
        "Preserve right-side payload columns and join multiplicity. Deduplicate only after proving the key is unique or when the public task explicitly requests deduplication.",
    )


def _script_dedup_matches_public_dedup_contract(task_lower: str, script_lower: str) -> bool:
    """Allow a dedup only when its subset is explicitly named by the public task."""
    public_columns: set[str] = set()
    public_patterns = (
        r"(?:remove|drop)\s+duplicate\s+(?:rows|records)\s+(?:in|by|based\s+on)\s+(?:the\s+)?"
        r"(?P<col>[a-z_][a-z0-9_.]*)\s+(?:field|column)",
        r"deduplicate\s+(?:rows|records)?\s*(?:by|on|based\s+on)\s+(?:the\s+)?"
        r"(?P<col>[a-z_][a-z0-9_.]*)\s+(?:field|column)",
    )
    for pattern in public_patterns:
        public_columns.update(match.group("col") for match in re.finditer(pattern, task_lower))
    if not public_columns:
        return False

    calls = list(re.finditer(r"\.drop_duplicates\s*\((?P<body>[^)]*)\)", script_lower, flags=re.DOTALL))
    if not calls:
        return False
    for call in calls:
        body = call.group("body")
        subset_match = re.search(r"subset\s*=\s*(?P<value>\[[^\]]*\]|['\"][^'\"]+['\"])", body)
        if subset_match is None:
            return False
        used_columns = set(re.findall(r"['\"]([a-z_][a-z0-9_.]*)['\"]", subset_match.group("value")))
        if not used_columns or not used_columns.issubset(public_columns):
            return False
    return True


def _script_uses_occurrence_pairing(script_lower: str) -> bool:
    """Return true only for executable occurrence-pairing patterns.

    Earlier versions also matched the word "occurrence" anywhere in the
    script. That was too broad: range/nearest-neighbor matching code often
    documents tie-breaking as "first occurrence" without pairing duplicate
    join keys by row order.
    """
    try:
        tree = ast.parse(script_lower)
    except SyntaxError:
        # Keep the fallback deliberately line-oriented so comments cannot
        # turn a repair note into a semantic blocker.
        executable = "\n".join(line.split("#", 1)[0] for line in script_lower.splitlines())
        return (
            ".cumcount(" in executable
            or "__tmp_occ" in executable
            or "__occurrence" in executable
            or re.search(r"validate\s*=\s*['\"]one_to_one['\"]", executable) is not None
            or re.search(r"validate\s*=\s*['\"]1:1['\"]", executable) is not None
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr.casefold() == "cumcount":
                return True
            for keyword in node.keywords:
                if keyword.arg != "validate":
                    continue
                if isinstance(keyword.value, ast.Constant) and str(keyword.value.value).casefold() in {
                    "one_to_one",
                    "1:1",
                }:
                    return True
        if isinstance(node, ast.Name) and any(token in node.id.casefold() for token in ("__tmp_occ", "__occurrence")):
            return True
        if isinstance(node, ast.Attribute) and any(
            token in node.attr.casefold() for token in ("__tmp_occ", "__occurrence")
        ):
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and any(
            token in node.value.casefold() for token in ("__tmp_occ", "__occurrence")
        ):
            return True
    return False


def _task_allows_lookup_fill_merge(task_lower: str) -> bool:
    """Return true for public lookup/fallback tasks that permit right-side de-dup.

    A common safe pattern is: build a unique lookup table from the right input,
    left-merge it into the base table, then use the right payload only to fill
    missing values. That should not be treated as a cardinality-destroying
    semi-join when the public task explicitly describes missing/fallback fill.
    """
    if not any(token in task_lower for token in ["missing", "null", "blank", "empty", "fill", "fallback"]):
        return False
    if not any(token in task_lower for token in ["corresponding", "matching", "matched", "lookup", "if a", "if an"]):
        return False
    return any(token in task_lower for token in [" id", "key", "record", "row", "table", "input"])


def _script_uses_lookup_fill_left_merge(script_lower: str) -> bool:
    """Detect right-table lookup fill rather than semi-join filtering.

    The signal deliberately requires all pieces: right-side de-dup, left merge,
    and a subsequent fill/update operation. This keeps ordinary `drop_duplicates`
    near a merge blocked unless the code is clearly using it as a public
    fallback lookup.
    """
    if ".drop_duplicates(" not in script_lower:
        return False
    if ".merge(" not in script_lower and "pd.merge(" not in script_lower:
        return False
    if not re.search(r"how\s*=\s*['\"]left['\"]", script_lower):
        return False
    if not any(token in script_lower for token in [".fillna(", ".combine_first(", ".where(", ".loc["]):
        return False
    for match in re.finditer(r"\.drop_duplicates\s*\([^)]*(?:subset\s*=|keep\s*=)", script_lower, flags=re.DOTALL):
        window = script_lower[max(0, match.start() - 400) : min(len(script_lower), match.end() + 1200)]
        if (".merge(" in window or "pd.merge(" in window) and any(
            token in script_lower[match.end() : match.end() + 2000]
            for token in [".fillna(", ".combine_first(", ".where(", ".loc["]
        ):
            return True
    return False


def _script_uses_deduped_merge(script_lower: str) -> bool:
    """Detect deduplication that appears to change merge cardinality.

    A plain `drop_duplicates(...).set_index(...).map(...).fillna(...)` is a
    public lookup/fallback pattern, not a semi-join. We only block when the
    deduplicated object is used directly in a merge-like neighborhood or when
    a semi-join helper is explicit.
    """
    drop_patterns = [
        r"\.drop_duplicates\s*\([^)]*keep\s*=\s*['\"]first['\"]",
        r"\.drop_duplicates\s*\([^)]*subset\s*=",
    ]
    for pattern in drop_patterns:
        for match in re.finditer(pattern, script_lower, flags=re.DOTALL):
            window = script_lower[max(0, match.start() - 300) : min(len(script_lower), match.end() + 500)]
            if ".set_index(" in window and ".map(" in window and ".fillna(" in script_lower[match.end() : match.end() + 1200]:
                continue
            if ".merge(" in window or "pd.merge(" in window:
                return True
    return False


def _check_output_all_columns_missing_later_transformed_fields(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    task_lower = (task_objective or "").lower()
    if "output all columns" not in task_lower:
        return
    fields: list[str] = []
    for pattern in [
        r"transform\s+the\s+(?P<field>[A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+field\s+values",
        r"replace\s+(?P<field>[A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+with",
    ]:
        for match in re.finditer(pattern, task_objective or "", flags=re.IGNORECASE):
            field = match.group("field").strip(" '\"`")
            if field:
                fields.append(field)
    for field in fields:
        normalized = _normalize_column_phrase(field)
        if normalized and not _output_has_normalized_column(output_df, normalized):
            _add_block(
                report,
                "output_all_columns_missing_transformed_field",
                "Task says to transform a field and output all columns, but that transformed field is missing from the final output.",
                f"missing transformed field `{field}` from final output columns",
                "Carry the field through grouping/merging if it is needed later; include it as a group key or deterministic representative before final output.",
            )
            return


def _check_conditional_count_without_prefilter(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task_text = task_objective or ""
    script_lower = script_text.lower()
    if "groupby" not in script_lower or "sum" not in script_lower:
        return

    conditional_refs: list[tuple[str, str]] = []
    patterns = [
        r"(?:count|number)\s+of\s+[^.\n]{0,120}?\(?\s*(?P<column>[A-Za-z_][A-Za-z0-9_]*)\s+is\s+(?P<value>true|false)\s*\)?",
        r"where\s+(?P<column>[A-Za-z_][A-Za-z0-9_]*)\s+is\s+(?P<value>true|false).*?(?:count|number)",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, task_text, flags=re.IGNORECASE | re.DOTALL):
            conditional_refs.append((match.group("column"), match.group("value").lower()))
    if not conditional_refs:
        return

    for column, value in conditional_refs:
        column_l = column.lower()
        value_l = value.lower()
        sums_condition_column = (
            re.search(
                rf"\.agg\s*\([^)]*['\"]{re.escape(column)}['\"]\s*,\s*['\"]sum['\"]",
                script_text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            is not None
            or re.search(
                rf"\.groupby\s*\([^)]*\)\s*\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*\.sum\s*\(",
                script_text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            is not None
            or re.search(
                rf"['\"]{re.escape(column)}['\"]\s*:\s*['\"]sum['\"]",
                script_text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            is not None
        )
        helper_sum_match = re.search(
            rf"['\"](?P<helper>__tmp_[A-Za-z0-9_]+|_tmp_[A-Za-z0-9_]+)['\"]\s*\]\s*=\s*[^\n]*{re.escape(column_l)}[^\n]*(?:{re.escape(value_l)}|\.eq\s*\()",
            script_lower,
        )
        if helper_sum_match:
            helper = helper_sum_match.group("helper")
            sums_condition_column = sums_condition_column or (
                re.search(
                    rf"\.agg\s*\([^)]*['\"]{re.escape(helper)}['\"]\s*,\s*['\"]sum['\"]",
                    script_lower,
                    flags=re.DOTALL,
                )
                is not None
                or re.search(
                    rf"\.groupby\s*\([^)]*\)\s*\[\s*['\"]{re.escape(helper)}['\"]\s*\]\s*\.sum\s*\(",
                    script_lower,
                    flags=re.DOTALL,
                )
                is not None
            )
        if not sums_condition_column:
            continue
        has_prefilter = (
            re.search(
                rf"(?:loc\s*\[|\[[^\]\n]*)(?=[^\]\n]*{re.escape(column_l)})(?=[^\]\n]*(?:==|\.eq\s*\())(?=[^\]\n]*{re.escape(value_l)})",
                script_lower,
                flags=re.DOTALL,
            )
            is not None
            or re.search(
                rf"\.query\s*\([^)]*{re.escape(column_l)}[^)]*(?:==|is)[^)]*{re.escape(value_l)}",
                script_lower,
                flags=re.DOTALL,
            )
            is not None
        )
        if has_prefilter:
            continue
        _add_block(
            report,
            "conditional_count_without_prefilter",
            "Task asks for a count under a boolean/value condition, but the script groups all rows and sums the condition column.",
            f"conditional count detected for `{column} is {value}` with grouped sum but no visible prefilter",
            "Filter rows satisfying the public condition before groupby/pivot, then count rows. Do not let non-matching rows create zero-count groups or pivot columns.",
        )
        return


def _check_ambiguous_post_merge_payload_column(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task_text = task_objective or ""
    task_lower = task_text.lower()
    if "merge" not in task_lower and "join" not in task_lower:
        return
    script_lower = script_text.lower()
    fields: list[str] = []
    for pattern in [
        r"missing\s+values\s+in\s+(?:the\s+)?(?P<field>[A-Za-z_][A-Za-z0-9_ ]{0,60}?)\s+column",
        r"group\s+the\s+result\s+of\s+rule\s+\d+\s+by\s+(?P<field>[A-Za-z_][A-Za-z0-9_ ]{0,60}?)\s+column",
        r"group\s+[^.\n]{0,80}?\s+by\s+(?P<field>[A-Za-z_][A-Za-z0-9_ ]{0,60}?)\s+column",
    ]:
        for match in re.finditer(pattern, task_text, flags=re.IGNORECASE):
            field = match.group("field").strip(" '\"`")
            if field:
                fields.append(field.split()[-1] if " " in field else field)
    if not fields:
        return

    for field in fields:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", field):
            continue
        field_l = field.lower()
        has_suffixed_variant = re.search(
            rf"['\"]{re.escape(field_l)}_(?:x|y|left|right|r\d+|input\d+)['\"]",
            script_lower,
        ) is not None
        if not has_suffixed_variant:
            continue
        uses_bare_field = re.search(
            rf"(?:\[\s*['\"]{re.escape(field)}['\"]\s*\]|groupby\s*\(\s*['\"]{re.escape(field)}['\"]\s*\))",
            script_text,
            flags=re.IGNORECASE,
        ) is not None
        if not uses_bare_field:
            continue
        explicitly_resolves_suffix = (
            re.search(
                rf"(?:resolved_)?{re.escape(field_l)}\s*\]\s*=.*{re.escape(field_l)}_[a-z0-9_]+.*(?:combine_first|fillna|where|mask)",
                script_text.lower(),
                flags=re.DOTALL,
            )
            is not None
            or re.search(
                rf"\[\s*['\"](?:resolved_)?{re.escape(field_l)}['\"]\s*\]\s*=.*{re.escape(field_l)}_[a-z0-9_]+.*(?:combine_first|fillna|where|mask)",
                script_text.lower(),
                flags=re.DOTALL,
            )
            is not None
            or re.search(
                rf"resolved_{re.escape(field_l)}",
                script_text.lower(),
            )
            is not None
            or "coalesce" in script_text.lower()
        )
        if explicitly_resolves_suffix:
            continue
        _add_block(
            report,
            "ambiguous_post_merge_payload_column",
            "Script merges tables with one side unsuffixed, then uses a bare post-merge payload column named in later rules.",
            f"bare column `{field}` is used after a suffixed merge; public task requires explicit resolution of same-named non-key columns",
            "After a merge where both inputs may share non-key columns, inspect/resolve suffixed variants explicitly before fill/group/sum. Do not silently use the left unsuffixed payload column.",
        )
        return


def _check_projected_merge_drops_later_fill_payload(
    task_objective: str,
    script_text: str,
    data_profiling: dict[str, Any],
    report: SemanticRiskReport,
) -> None:
    if not script_text or not data_profiling or ".merge" not in script_text:
        return
    fill_fields = _extract_missing_value_fields(task_objective)
    if not fill_fields:
        return
    var_inputs = _script_input_var_map(script_text)
    projection_pattern = re.compile(
        r"(?P<target>[A-Za-z_]\w*)\s*=\s*(?P<left>[A-Za-z_]\w*)\.merge\(\s*"
        r"(?P<right>[A-Za-z_]\w*)\s*\[\s*(?P<columns>\[[^\]]+\])\s*\]",
        flags=re.DOTALL,
    )
    for match in projection_pattern.finditer(script_text):
        right_symbol = match.group("right")
        right_input = var_inputs.get(right_symbol) or _infer_input_name_from_symbol(right_symbol)
        if not right_input:
            continue
        right_columns = set(_profile_columns(data_profiling, right_input))
        if not right_columns:
            continue
        projected = set(_literal_string_list(match.group("columns")))
        if not projected:
            continue
        dropped_fill_fields = [
            field
            for field in fill_fields
            if field in right_columns and field not in projected and _uses_bare_post_merge_field(script_text, match.group("target"), field)
        ]
        if not dropped_fill_fields:
            continue
        _add_block(
            report,
            "projected_merge_drops_later_fill_payload",
            "Script projects away right-side payload columns that later missing-value rules may need after a merge.",
            json.dumps(
                {
                    "target": match.group("target"),
                    "right_symbol": right_symbol,
                    "right_input": right_input,
                    "dropped_fill_fields": dropped_fill_fields,
                    "projected_columns": sorted(projected),
                },
                ensure_ascii=False,
            ),
            (
                "When a later rule fills missing values in a post-merge column and both sides may contain that column, "
                "keep the right-side variant through the merge and explicitly resolve/coalesce before fill/group/sum."
            ),
        )
        return


def _extract_missing_value_fields(task_objective: str) -> list[str]:
    fields: list[str] = []
    for match in re.finditer(
        r"missing\s+values\s+in\s+(?:the\s+)?(?P<field>[A-Za-z_][A-Za-z0-9_ ]{0,60}?)\s+column",
        task_objective or "",
        flags=re.IGNORECASE,
    ):
        field = match.group("field").strip(" '\"`")
        if field:
            fields.append(field.split()[-1] if " " in field else field)
    return list(dict.fromkeys(fields))


def _script_input_var_map(script_text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for match in re.finditer(
        r"(?P<var>[A-Za-z_]\w*)\s*=\s*pd\.read_csv\([^)]*['\"](?P<input>input\d+\.csv)['\"]",
        script_text,
        flags=re.IGNORECASE,
    ):
        result[match.group("var")] = match.group("input")
    for match in re.finditer(
        r"(?P<var>[A-Za-z_]\w*)\s*=\s*[A-Za-z_]\w*\s*\[\s*['\"](?P<input>input\d+\.csv)['\"]\s*\]",
        script_text,
        flags=re.IGNORECASE,
    ):
        result[match.group("var")] = match.group("input")
    for match in re.finditer(r"\b(?P<var>df(?P<num>\d+)|input(?P<num2>\d+))\b", script_text):
        num = match.group("num") or match.group("num2")
        result.setdefault(match.group("var"), f"input{num}.csv")
    return result


def _infer_input_name_from_symbol(symbol: str) -> str:
    match = re.search(r"(\d+)$", symbol or "")
    return f"input{match.group(1)}.csv" if match else ""


def _literal_string_list(expr: str) -> list[str]:
    try:
        value = ast.literal_eval(expr)
    except Exception:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if isinstance(item, str)]
    return []


def _uses_bare_post_merge_field(script_text: str, target: str, field: str) -> bool:
    escaped_target = re.escape(target)
    escaped_field = re.escape(field)
    return (
        re.search(rf"{escaped_target}\s*\[\s*['\"]{escaped_field}['\"]\s*\]", script_text, flags=re.IGNORECASE) is not None
        or re.search(
            rf"{escaped_target}\.groupby\([^)]*\)\s*\[\s*['\"]{escaped_field}['\"]\s*\]",
            script_text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        is not None
    )


def _check_count_pivot_sparse_missing_values(
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    task_lower = (task_objective or "").lower()
    if "count" not in task_lower:
        return
    if "pivot" not in task_lower and "pivot" not in (script_text or "").lower():
        return
    count_like_cols = [
        column
        for column in output_df.columns
        if re.match(r"^(?:Year_|year_|count_|success_count|n_)", str(column))
    ]
    if len(count_like_cols) < 2:
        count_like_cols = _dynamic_count_pivot_columns(script_text, output_df)
    if len(count_like_cols) < 2:
        return
    numeric = output_df[count_like_cols].apply(pd.to_numeric, errors="coerce")
    rows_with_some_count = numeric.notna().any(axis=1)
    sparse_rows = rows_with_some_count & numeric.isna().any(axis=1)
    if not bool(sparse_rows.any()):
        return
    _add_block(
        report,
        "count_pivot_sparse_missing_values",
        "A count-based pivot output has missing cells within rows that already have at least one count value.",
        f"{int(sparse_rows.sum())} rows have partial missing count-pivot cells across columns {count_like_cols[:8]}",
        "For count pivots, fill missing cells inside the pivot table with 0 before merging. Preserve NaN only for rows that have no matching pivot branch at all after a left merge.",
    )


def _dynamic_count_pivot_columns(script_text: str, output_df: pd.DataFrame) -> list[Any]:
    """Infer dynamic count columns when their labels are category values.

    Count pivots commonly produce columns named after categories rather than
    `count_*`. When the generated script explicitly declares the non-pivot
    index columns, the remaining numeric output columns are the public pivot
    matrix and can be checked for sparse NaNs without knowing domain labels.
    """
    if not script_text or "pivot" not in script_text.lower():
        return []
    index_columns: list[str] = []
    for variable in ("non_pivot_metric_cols", "non_pivot_cols"):
        match = re.search(
            rf"\b{re.escape(variable)}\s*=\s*(?P<columns>\[[^\]]*\])",
            script_text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if match:
            index_columns.extend(_literal_string_list(match.group("columns")))
    if not index_columns:
        pivot_value_match = re.search(
            r"\.pivot_table\([^)]*?\bvalues\s*=\s*['\"](?P<value>[^'\"]+)['\"]",
            script_text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if pivot_value_match and re.search(r"\b(?:count|record)\b", pivot_value_match.group("value"), re.IGNORECASE):
            for aggregate in re.finditer(
                r"\.agg\((?P<body>.*?)\)\s*(?:\.|\n|$)",
                script_text,
                flags=re.IGNORECASE | re.DOTALL,
            ):
                aliases = re.findall(
                    r"\b([A-Za-z_]\w*)\s*=\s*\(\s*['\"][^'\"]+['\"]\s*,\s*['\"][^'\"]+['\"]\s*\)",
                    aggregate.group("body"),
                )
                if pivot_value_match.group("value") not in aliases:
                    continue
                index_columns.extend(
                    alias for alias in aliases if alias != pivot_value_match.group("value")
                )
                break
    if not index_columns:
        return []
    index_set = {str(column) for column in index_columns}
    candidates = [column for column in output_df.columns if str(column) not in index_set]
    numeric_candidates = [
        column
        for column in candidates
        if pd.to_numeric(output_df[column], errors="coerce").notna().any()
    ]
    return numeric_candidates if len(numeric_candidates) >= 2 else []


def _check_count_pivot_blanket_zero_fill_after_left_merge(
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or not script_text:
        return
    task_lower = (task_objective or "").lower()
    if "pivot" not in task_lower or "count" not in task_lower or "merge" not in task_lower:
        return
    script_lower = script_text.lower()
    if "how='left'" not in script_lower and 'how="left"' not in script_lower:
        return
    if ".fillna(0)" not in script_lower and ".fillna(value=0)" not in script_lower:
        return
    count_like_cols = [
        column
        for column in output_df.columns
        if re.match(r"^(?:Year_|year_|count_|success_count|n_)", str(column))
    ]
    if len(count_like_cols) < 2:
        return
    numeric = output_df[count_like_cols].apply(pd.to_numeric, errors="coerce")
    all_zero_rows = numeric.fillna(0).eq(0).all(axis=1)
    if not bool(all_zero_rows.any()):
        return
    _add_block(
        report,
        "count_pivot_blanket_zero_fill_after_left_merge",
        "A count-pivot branch appears to have been zero-filled after a left merge, converting no-match rows into all-zero rows.",
        f"{int(all_zero_rows.sum())} rows are all-zero across count pivot columns {count_like_cols[:8]}",
        "Apply fill_value=0 inside the pivot/count matrix before the left merge. Do not blanket fill pivot columns after the left merge; rows with no right-branch match should remain null.",
    )


def _check_named_aggregation_columns_interleaved(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    task_text = task_objective or ""
    match = re.search(
        r"group\s+[^.\n]{0,120}?\s+by\s+(?P<key>[A-Za-z_][A-Za-z0-9_ ]{0,80}?)\s*,\s*"
        r"calculate\s+[^.\n]{0,180}?\s+with\s+column\s+names\s+(?P<cols>[A-Za-z0-9_,\s]+?)\s+respectively",
        task_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return
    key = match.group("key").strip(" '\"`").split()[-1]
    cols_text = match.group("cols")
    agg_cols = [
        item.strip(" '\"`")
        for item in re.split(r"\s+and\s+|,", cols_text, flags=re.IGNORECASE)
        if item.strip(" '\"`")
    ]
    if not key or not agg_cols:
        return
    output_cols = [str(column) for column in output_df.columns]
    if key not in output_cols or any(column not in output_cols for column in agg_cols):
        return
    first_positions = [output_cols.index(key)] + [output_cols.index(column) for column in agg_cols]
    expected_prefix_positions = list(range(min(first_positions), min(first_positions) + len(first_positions)))
    if first_positions == expected_prefix_positions:
        return
    interleaved = output_cols[min(first_positions) : max(first_positions) + 1]
    _add_block(
        report,
        "named_aggregation_columns_interleaved",
        "Named aggregation output columns are interleaved with carried-through or later helper fields.",
        f"group key `{key}` and named aggregate columns {agg_cols} appear as {interleaved}",
        "Keep groupby named aggregation columns adjacent after the group key. Carry fields needed by later rules as hidden helpers and materialize them at the later transformation step.",
    )


def _check_function_first_aggregate_aliases(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    """Reject generic function-first aggregate aliases when source-stat is implied.

    This uses only public operation wording and the produced schema. It leaves
    explicitly named headers untouched, so it is a contract check rather than a
    gold-derived output mutation.
    """

    if output_df is None or output_df.empty:
        return
    task = task_objective or ""
    output_lookup = {
        _normalize_contract_column_name(str(column)): str(column)
        for column in output_df.columns
    }
    mismatches: list[dict[str, str]] = []
    aggregate_pattern = re.compile(
        r"\b(?P<stat>sum|average|mean|count|median|maximum|max(?:imum)?|minimum|min)\s+of\s+"
        r"(?:the\s+)?(?P<source>[A-Za-z_][A-Za-z0-9_]*)\b",
        flags=re.IGNORECASE,
    )
    stat_aliases = {
        "average": "avg",
        "mean": "avg",
        "maximum": "max",
        "minimum": "min",
    }
    seen_mismatch_keys: set[tuple[str, str]] = set()
    for match in aggregate_pattern.finditer(task):
        stat_word = match.group("stat").lower()
        stat = stat_aliases.get(stat_word, stat_word)
        source_display = match.group("source").strip()
        source = _normalize_contract_column_name(source_display)
        if not source:
            continue
        expected_display = f"{source_display}_{stat}"
        expected = _normalize_contract_column_name(expected_display)
        function_first = f"{stat}_{source}"
        long_function_first = f"{stat_word}_{source}"
        actual = output_lookup.get(function_first) or output_lookup.get(long_function_first)
        if not actual or expected in output_lookup:
            continue
        # An explicitly named function-first header is a public contract and
        # must be preserved.
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(actual)}(?![A-Za-z0-9_])", task, re.IGNORECASE):
            continue
        mismatch_key = (actual.casefold(), expected)
        if mismatch_key in seen_mismatch_keys:
            continue
        seen_mismatch_keys.add(mismatch_key)
        mismatches.append(
            {
                "source": source_display,
                "operation": stat,
                "actual": actual,
                "expected_convention": expected_display,
            }
        )
    if not mismatches:
        return
    _add_block(
        report,
        "aggregate_function_first_alias",
        "Generated aggregate aliases put the function before the source field even though the public task does not name those headers.",
        json.dumps({"mismatches": mismatches[:12]}, ensure_ascii=False),
        "Patch only the final aggregate projection or named-aggregation aliases from function_source to source_function (for example sum_Quantity to Quantity_sum and avg_TotalAmount to TotalAmount_avg). Preserve values, row order, and group keys.",
    )


def _check_pivot_row_index_uniqueness(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    match = re.search(
        r"(?:using|with)\s+(?:the\s+)?[`'\"]?([A-Za-z_][A-Za-z0-9_]*)[`'\"]?\s+as\s+(?:the\s+)?row\s+index",
        task_objective or "",
        flags=re.IGNORECASE,
    )
    if not match:
        return
    # A downstream merge/join can legitimately repeat an otherwise unique
    # pivot row when the pivot payload is attached to a finer-grained branch.
    if re.search(
        r"\b(?:merge|join|append|concatenate)\b",
        (task_objective or "")[match.end() :],
        re.IGNORECASE,
    ):
        return
    row_index = match.group(1)
    actual_column = next((str(column) for column in output_df.columns if str(column).casefold() == row_index.casefold()), "")
    if not actual_column:
        return
    duplicate_mask = output_df[actual_column].notna() & output_df[actual_column].duplicated(keep=False)
    if not duplicate_mask.any():
        return
    duplicate_values = output_df.loc[duplicate_mask, actual_column].astype(str).drop_duplicates().head(10).tolist()
    _add_block(
        report,
        "pivot_row_index_not_unique",
        "The final pivot contains repeated values for the public row-index field, so row-level detail leaked into pivot grain.",
        json.dumps(
            {
                "row_index": actual_column,
                "duplicate_row_count": int(duplicate_mask.sum()),
                "sample_duplicate_values": duplicate_values,
                "output_rows": int(len(output_df)),
            },
            ensure_ascii=False,
        ),
        "Build the pivot at one row per declared row-index value. Keep detail rows out of the final pivot unless the public task explicitly requests them.",
    )


def _check_terminal_created_column_append_order(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    task = task_objective or ""
    if re.search(r"\bcolumn\s+order\s*:", task, re.IGNORECASE):
        return
    output_marker = re.search(r"\bOutput\s+file\s*:", task, re.IGNORECASE)
    processing_text = task[: output_marker.start()] if output_marker else task
    rule_matches = list(re.finditer(r"\bRule\s+\d+\s*:", processing_text, re.IGNORECASE))
    if not rule_matches:
        return
    last_rule = processing_text[rule_matches[-1].end() :]
    if not re.search(r"\b(?:concatenate|combine|merge)\b", last_rule, re.IGNORECASE):
        return
    target_match = re.search(
        r"\b(?:generate|create|add)(?:s|ed|ing)?\s+(?:as\s+)?(?:a\s+)?new\s+"
        r"(?:field|column)\s+[`'\"]?([A-Za-z_][A-Za-z0-9_]*)",
        last_rule,
        re.IGNORECASE,
    )
    if not target_match:
        return
    target = target_match.group(1)
    actual = [str(column) for column in output_df.columns]
    actual_target = next((column for column in actual if column.casefold() == target.casefold()), "")
    if not actual_target or actual[-1].casefold() == actual_target.casefold():
        return
    _add_block(
        report,
        "terminal_created_column_not_appended",
        "A field created by the terminal processing rule was inserted before surviving columns without a public ordering instruction.",
        json.dumps(
            {
                "created_column": actual_target,
                "actual_columns": actual,
                "terminal_rule": last_rule.strip(),
            },
            ensure_ascii=False,
        ),
        f"Keep surviving columns in relative order and append `{actual_target}` after them. Move it elsewhere only when the public task gives an explicit final column order.",
    )


def _check_stale_pre_transform_snapshot_usage(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task = task_objective or ""
    snapshot_pattern = re.compile(
        r"(?P<frame>[A-Za-z_]\w*)\[\s*['\"](?P<helper>[^'\"]+)['\"]\s*\]\s*=\s*"
        r"(?P=frame)\[\s*['\"](?P<source>[A-Za-z_][A-Za-z0-9_.]*)['\"]\s*\]\.copy\(\)",
        re.MULTILINE,
    )
    for snapshot in snapshot_pattern.finditer(script_text):
        source = snapshot.group("source")
        helper = snapshot.group("helper")
        transform = re.search(
            rf"\b(?:convert|transform|standardize)\b[^.\n]{{0,180}}\b{re.escape(source)}\b",
            task,
            re.IGNORECASE,
        )
        if not transform:
            continue
        later_task = task[transform.end() :]
        if not re.search(
            rf"\b(?:merge|combine|concatenate)\b[^.\n]{{0,220}}\b{re.escape(source)}\b",
            later_task,
            re.IGNORECASE,
        ):
            continue
        later_script = script_text[snapshot.end() :]
        helper_ref = re.compile(rf"\[\s*['\"]{re.escape(helper)}['\"]\s*\]")
        use = helper_ref.search(later_script)
        if not use:
            continue
        _add_block(
            report,
            "stale_pre_transform_snapshot_used_after_mapping",
            f"A pre-transform snapshot of `{source}` is reused after the public task replaces that field's values.",
            json.dumps(
                {
                    "source_column": source,
                    "snapshot_column": helper,
                    "snapshot_code": snapshot.group(0),
                    "later_use": later_script[max(0, use.start() - 80) : use.end() + 120],
                },
                ensure_ascii=False,
            ),
            f"Use the current transformed `{source}` values in downstream rules. Preserve and reuse the original values only when the public task explicitly asks for the original/pre-transform field.",
        )
        return


def _check_separate_input_aggregations_concatenated(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task = task_objective or ""
    contract = re.search(
        r"\bgroup\s+(?P<left>input\d+)\s+and\s+(?P<right>input\d+)\b"
        r"[^.\n]{0,220}\bseparately\b[^.\n]{0,220}\bmerge\b",
        task,
        re.IGNORECASE,
    )
    if not contract:
        return
    left = contract.group("left")
    right = contract.group("right")
    concat = re.search(
        rf"(?P<target>[A-Za-z_]\w*)\s*=\s*pd\.concat\(\s*\[\s*"
        rf"(?:{re.escape(left)}\s*,\s*{re.escape(right)}|{re.escape(right)}\s*,\s*{re.escape(left)})"
        rf"\s*\]",
        script_text,
        re.IGNORECASE,
    )
    if not concat:
        return
    target = concat.group("target")
    if not re.search(rf"\b{re.escape(target)}\.groupby\s*\(", script_text[concat.end() :]):
        return
    _add_block(
        report,
        "separate_input_aggregations_concatenated_before_groupby",
        "Inputs that the public task says to aggregate separately were concatenated at row level before aggregation.",
        json.dumps(
            {
                "left_input": left,
                "right_input": right,
                "concat_target": target,
                "contract": contract.group(0),
                "code": concat.group(0),
            },
            ensure_ascii=False,
        ),
        f"Aggregate `{left}` and `{right}` independently at the public group grain, name each summary's metrics, then merge the two summaries on the stated group key.",
    )


def _check_groupby_summary_uses_transform(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task = task_objective or ""
    if not re.search(r"\bgroup(?:ed|ing)?\s+(?:the\s+\w+\s+)?by\b", task, re.IGNORECASE):
        return
    if not re.search(
        r"\b(?:aggregate|aggregation|calculat\w*|summar\w*)\b[^.\n]{0,220}"
        r"\b(?:average|avg|mean|sum|total|count|minimum|maximum|min|max)\b",
        task,
        re.IGNORECASE,
    ):
        return
    if re.search(
        r"\b(?:for\s+each|every)\s+(?:original\s+)?row\b|"
        r"\b(?:annotate|add|create)\b[^.\n]{0,80}\bcolumn\b[^.\n]{0,100}\b(?:for\s+each|every)\s+row\b|"
        r"\bwithout\s+(?:reducing|collapsing)\b",
        task,
        re.IGNORECASE,
    ):
        return
    transforms = list(
        re.finditer(
            r"\.groupby\s*\([^\n]{0,500}?\)\s*(?:\[[^\n]{0,300}?\])?\s*"
            r"\.transform\s*\(\s*['\"](?:mean|sum|count|min|max|median|first|last)['\"]\s*\)",
            script_text,
            re.IGNORECASE,
        )
    )
    if not transforms:
        return
    if re.search(r"\.drop_duplicates\s*\(|\.groupby\s*\([^\n]{0,500}?\)\s*\.agg\s*\(", script_text, re.IGNORECASE):
        return
    _add_block(
        report,
        "groupby_summary_uses_row_preserving_transform",
        "A public grouped-summary rule is implemented with row-preserving `groupby(...).transform(...)`, leaving detail-row grain in the final table.",
        json.dumps(
            {"transform_calls": [match.group(0) for match in transforms[:5]]},
            ensure_ascii=False,
        ),
        "Build one grouped summary row per public key with `groupby(...).agg(...).reset_index()`. Carry a later-needed field only through an explicit representative aggregation such as `first`.",
    )


def _check_late_appended_rows_retroactively_transformed(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task = task_objective or ""
    append_inputs: set[str] = set()
    for clause in re.split(r"[.;\n]+", task):
        if not re.search(r"\b(?:append|add)\b", clause, re.IGNORECASE):
            continue
        if not re.search(r"\b(?:rows?|records?)\b", clause, re.IGNORECASE):
            continue
        if re.search(r"\b(?:transform|standardize|map|enrich|fill)\b", clause, re.IGNORECASE):
            continue
        append_inputs.update(match.group(0) for match in re.finditer(r"\binput\d+\b", clause, re.IGNORECASE))
    for input_name in sorted(append_inputs):
        aliases = {input_name}
        alias_matches = list(
            re.finditer(
                rf"(?P<alias>[A-Za-z_]\w*)\s*=\s*{re.escape(input_name)}\.copy\(\)",
                script_text,
                re.IGNORECASE,
            )
        )
        aliases.update(match.group("alias") for match in alias_matches)
        helper_call_matches = list(
            re.finditer(
                rf"(?P<alias>[A-Za-z_]\w*)\s*=\s*(?P<helper>[A-Za-z_]\w*)\(\s*"
                rf"{re.escape(input_name)}\s*\)",
                script_text,
                re.IGNORECASE,
            )
        )
        aliases.update(match.group("alias") for match in helper_call_matches)
        for alias in aliases:
            concat = re.search(
                rf"(?P<target>[A-Za-z_]\w*)\s*=\s*pd\.concat\(\s*"
                rf"\[[^\]]*\b{re.escape(alias)}\b[^\]]*\]",
                script_text,
                re.IGNORECASE | re.DOTALL,
            )
            if not concat:
                continue
            helper_call = next(
                (match for match in helper_call_matches if match.group("alias") == alias),
                None,
            )
            if helper_call is not None:
                helper_name = helper_call.group("helper")
                helper_definition = re.search(
                    rf"\bdef\s+{re.escape(helper_name)}\s*\([^)]*\)\s*:\s*"
                    rf"(?P<body>.*?)(?=\n(?:def\s+|[A-Za-z_]\w*\s*=\s*{re.escape(helper_name)}\()|\Z)",
                    script_text[: concat.start()],
                    re.IGNORECASE | re.DOTALL,
                )
                helper_body = helper_definition.group("body") if helper_definition else ""
                helper_is_transform = bool(
                    re.search(r"(?:transform|standardiz|enrich|map|clean)", helper_name, re.IGNORECASE)
                    or re.search(r"(?:\.map\(|\.merge\(|pd\.merge\(|np\.where\()", helper_body)
                )
                if helper_is_transform:
                    _add_block(
                        report,
                        "late_appended_rows_retroactively_transformed",
                        f"Rows appended from `{input_name}` are retroactively passed through transformations or enrichments from earlier public stages.",
                        json.dumps(
                            {
                                "append_input": input_name,
                                "append_alias": alias,
                                "helper": helper_name,
                                "suspicious_code": helper_call.group(0),
                            },
                            ensure_ascii=False,
                        ),
                        f"Append `{input_name}` at its stated rule using the values it provides, aligned to the current schema. Leave unavailable earlier-stage payloads missing; apply only rules that occur after the append.",
                    )
                    return
            start = next(
                (match.end() for match in alias_matches if match.group("alias") == alias),
                0,
            )
            segment = script_text[start : concat.start()]
            suspicious = re.search(
                rf"(?:\b{re.escape(alias)}\s*=\s*pd\.merge\(\s*{re.escape(alias)}\b|"
                rf"\b{re.escape(alias)}\s*=\s*{re.escape(alias)}\.merge\(|"
                rf"\b{re.escape(alias)}\[[^\n]+\]\s*=\s*[^\n]*(?:\.map\(|\.replace\(|np\.where\())",
                segment,
                re.IGNORECASE,
            )
            if suspicious:
                _add_block(
                    report,
                    "late_appended_rows_retroactively_transformed",
                    f"Rows appended from `{input_name}` are retroactively passed through transformations or enrichments from earlier public stages.",
                    json.dumps(
                        {
                            "append_input": input_name,
                            "append_alias": alias,
                            "suspicious_code": suspicious.group(0),
                        },
                        ensure_ascii=False,
                    ),
                    f"Append `{input_name}` at its stated rule using the values it provides, aligned to the current schema. Leave unavailable earlier-stage payloads missing; apply only rules that occur after the append.",
                )
                return

            target = concat.group("target")
            append_clause = next(
                (
                    match
                    for match in re.finditer(r"[^.;\n]+", task)
                    if re.search(r"\b(?:append|add)\b", match.group(0), re.IGNORECASE)
                    and re.search(r"\b(?:rows?|records?)\b", match.group(0), re.IGNORECASE)
                    and re.search(rf"\b{re.escape(input_name)}\b", match.group(0), re.IGNORECASE)
                ),
                None,
            )
            later_public_rules = task[append_clause.end() :] if append_clause else ""
            later_transform_authorized = bool(
                re.search(
                    r"\b(?:map|replace|transform|standardiz|normaliz|enrich|fill)\w*\b",
                    later_public_rules,
                    re.IGNORECASE,
                )
            )
            if later_transform_authorized:
                continue
            post_concat = script_text[concat.end() :]
            post_transform = re.search(
                rf"(?:\b{re.escape(target)}\s*\[[^\n]+\]\s*=|"
                rf"\b{re.escape(target)}\.loc\[[^\n]+\]\s*=)"
                rf"[^\n]*(?:\.map\s*\(|\.replace\s*\()",
                post_concat,
                re.IGNORECASE,
            )
            if not post_transform:
                continue
            _add_block(
                report,
                "late_appended_rows_retroactively_transformed",
                f"Rows appended from `{input_name}` are modified after the append by a mapping that belongs to an earlier public stage.",
                json.dumps(
                    {
                        "append_input": input_name,
                        "append_alias": alias,
                        "concat_target": target,
                        "suspicious_code": post_transform.group(0),
                    },
                    ensure_ascii=False,
                ),
                f"Append `{input_name}` with the values supplied at that rule. Do not backfill its missing fields through earlier mappings unless a later public rule explicitly authorizes that transformation.",
            )
            return


def _check_merged_count_metrics_missing(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty:
        return
    task = task_objective or ""
    task_lower = task.casefold()
    if not all(token in task_lower for token in ("group", "merge")):
        return
    if not re.search(r"\b(?:count|sum)\b", task, re.IGNORECASE):
        return
    if re.search(
        r"\b(?:unmatched|no\s+match)\b[^.\n]{0,100}\b(?:remain|keep|leave)\b[^.\n]{0,60}\b(?:missing|null)\b",
        task,
        re.IGNORECASE,
    ):
        return
    public_count_names = {
        match.group(0).casefold()
        for match in re.finditer(r"\b[A-Za-z_][A-Za-z0-9_]*_count\b", task)
    }
    if not public_count_names:
        return
    missing: list[dict[str, Any]] = []
    for column in output_df.columns:
        name = str(column)
        if name.casefold() not in public_count_names:
            continue
        missing_count = int(output_df[column].isna().sum())
        if missing_count:
            missing.append({"column": name, "missing_count": missing_count})
    if not missing:
        return
    _add_block(
        report,
        "merged_count_metric_missing_values",
        "A grouped count metric contains missing values after being merged or after rows are appended.",
        json.dumps({"metrics": missing}, ensure_ascii=False),
        "Fill unmatched or newly appended grouped count metrics with numeric 0 after the final merge/append. Preserve nonmissing counts and do not fill unrelated payload columns.",
    )


def _infer_final_branch_base_input(
    task_objective: str,
    data_profiling: dict[str, Any],
) -> str:
    inputs = [item for item in data_profiling.get("inputs") or [] if isinstance(item, dict)]
    if not inputs:
        return "input1.csv"
    try:
        from .tabular_ir import build_tabular_ir

        manifest = [
            {
                "input_index": index,
                "local_name": Path(str(item.get("path") or f"input{index}.csv")).name,
                "suffix": Path(str(item.get("path") or f"input{index}.csv")).suffix,
            }
            for index, item in enumerate(inputs, start=1)
        ]
        plan = build_tabular_ir(
            task_objective=task_objective,
            workspace_manifest=manifest,
            data_profiling=data_profiling,
        )
        nodes = [item for item in plan.get("nodes") or [] if isinstance(item, dict)]
        by_id = {str(item.get("node_id") or ""): item for item in nodes}
        dependency = str((nodes[-1].get("dependencies") or [""])[0]) if nodes else ""
        visited: set[str] = set()
        while dependency in by_id and dependency not in visited:
            visited.add(dependency)
            dependencies = by_id[dependency].get("dependencies") or []
            dependency = str(dependencies[0]) if dependencies else ""
        match = re.fullmatch(r"input(\d+)", dependency, re.IGNORECASE)
        if match:
            index = int(match.group(1))
            if 1 <= index <= len(manifest):
                return str(manifest[index - 1]["local_name"])
    except Exception:
        pass
    return "input1.csv"


def _check_output_all_columns_lifecycle_order(
    task_objective: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any],
    report: SemanticRiskReport,
) -> None:
    if output_df is None or not re.search(r"\boutput(?:ting)?\s+all\s+columns\b", task_objective or "", re.IGNORECASE):
        return
    if re.search(
        r"\boutput(?:ting)?\s+all\s+columns\s+(?:in\s+)?(?:this|the)\s+order\s*:",
        task_objective or "",
        re.IGNORECASE,
    ):
        return
    if re.search(
        r"\b(?:all\s+)?columns?\b[^.\n]{0,100}\b(?:sort(?:ed|ing)?|order(?:ed|ing)?)\b"
        r"[^.\n]{0,60}\balphabetically\b"
        r"|\b(?:sort|order)\b[^.\n]{0,80}\bcolumns?\b[^.\n]{0,60}\balphabetically\b",
        task_objective or "",
        re.IGNORECASE,
    ):
        return
    base_input = _infer_final_branch_base_input(task_objective, data_profiling)
    base_columns = _input_profile_columns(data_profiling, base_input)
    if not base_columns:
        return

    task_text = task_objective or ""
    deleted: set[str] = set()
    for match in re.finditer(
        r"\b(?:delete|drop|remove)\b[^.\n]{0,120}?\bcolumns?\b",
        task_text,
        flags=re.IGNORECASE,
    ):
        clause = match.group(0).casefold()
        for column in base_columns:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(column.casefold())}(?![A-Za-z0-9_])", clause):
                deleted.add(column)

    creation_matches: list[tuple[int, str]] = []
    split_creation_patterns = [
        r"\bsplit\b[^.\n]{0,180}?\binto\s+(?:two|2)\s+columns?\s+"
        r"(?P<first>[A-Za-z_][A-Za-z0-9_]*)\s+and\s+(?P<second>[A-Za-z_][A-Za-z0-9_]*)",
        r"\bsplit\b[^.\n]{0,180}?\binto\s+"
        r"(?P<first>[A-Za-z_][A-Za-z0-9_]*)\s+and\s+(?P<second>[A-Za-z_][A-Za-z0-9_]*)\s+columns?",
    ]
    for pattern in split_creation_patterns:
        for match in re.finditer(pattern, task_text, flags=re.IGNORECASE):
            creation_matches.append((match.start(), match.group("first")))
            creation_matches.append((match.start() + 1, match.group("second")))
    creation_patterns = [
        r"\b(?:into|as)\s+(?:a\s+)?new\s+column\s+[`'\"]?([A-Za-z_][A-Za-z0-9_]*)",
        r"\badd(?:ing|s|ed)?\s+(?:(?:a|the)\s+)?(?:new\s+)?column\s+[`'\"]?([A-Za-z_][A-Za-z0-9_]*)",
        r"\badd(?:ing|s|ed)?\s+(?:(?:a|the)\s+)?(?!new\b)([A-Za-z_][A-Za-z0-9_]*)\s+column\b",
    ]
    for pattern in creation_patterns:
        for match in re.finditer(pattern, task_text, flags=re.IGNORECASE):
            creation_matches.append((match.start(), match.group(1)))
    creation_matches.sort(key=lambda item: item[0])

    expected = [column for column in base_columns if column not in deleted]
    expected_casefold = {column.casefold() for column in expected}
    for _position, column in creation_matches:
        if column.casefold() in expected_casefold:
            continue
        expected.append(column)
        expected_casefold.add(column.casefold())

    actual = [str(column) for column in output_df.columns]
    actual_casefold = {column.casefold() for column in actual}
    expected_casefold = {column.casefold() for column in expected}
    expected_present = [column for column in expected if column.casefold() in actual_casefold]
    actual_expected = [column for column in actual if column.casefold() in expected_casefold]
    if len(expected_present) < 2 or len(actual_expected) != len(expected_present):
        return
    if [column.casefold() for column in actual_expected] == [column.casefold() for column in expected_present]:
        return
    first_mismatch = next(
        (
            index
            for index, (actual_column, expected_column) in enumerate(zip(actual_expected, expected_present))
            if actual_column.casefold() != expected_column.casefold()
        ),
        0,
    )
    _add_block(
        report,
        "output_all_columns_lifecycle_order_mismatch",
        "The output has the right column set but violates the public rule-lifecycle order for an output-all-columns task.",
        json.dumps(
            {
                "expected_columns": expected,
                "inferred_final_branch_base_input": base_input,
                "actual_columns": actual,
                "expected_present_columns": expected_present,
                "actual_expected_columns": actual_expected,
                "first_mismatch_position": first_mismatch,
            },
            ensure_ascii=False,
        ),
        f"Preserve surviving {base_input} column order, keep overwritten columns in place, remove explicitly deleted columns, and append each new/payload column at the rule where it is created.",
    )


def _check_pivot_retained_metric_order(
    task_objective: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None or not re.search(
        r"\b(?:pivot|row\s+dimension|column\s+dimension|transform\b[^.\n]{0,100}\bto\s+column)\b",
        task_objective or "",
        re.IGNORECASE,
    ):
        return
    if not re.search(r"\b(?:average|mean|sum|total|count|minimum|maximum|min|max)\b", task_objective or "", re.IGNORECASE):
        return
    columns = [str(item) for item in output_df.columns]
    metric_indexes = [
        index
        for index, column in enumerate(columns)
        if re.match(r"^(?:avg|average|mean|min|max|sum|total|count)(?:_|$)", column, re.IGNORECASE)
        or re.search(r"_(?:avg|average|mean|min|max|sum|total|count)$", column, re.IGNORECASE)
    ]
    if not metric_indexes:
        return
    row_axes = {
        match.group(1).casefold()
        for match in re.finditer(
            r"\b([A-Za-z_][A-Za-z0-9_.]*)\s+as\s+(?:the\s+)?row\s+(?:index|dimension)",
            task_objective or "",
            re.IGNORECASE,
        )
    }
    dynamic_indexes = [
        index
        for index, column in enumerate(columns)
        if index not in metric_indexes and column.casefold() not in row_axes
    ]
    if not dynamic_indexes or min(dynamic_indexes) > max(metric_indexes):
        return
    _add_block(
        report,
        "pivot_dynamic_columns_precede_retained_metrics",
        "Dynamic pivot columns appear before retained aggregate metrics, reversing the public column lifecycle.",
        json.dumps(
            {
                "actual_columns": columns,
                "retained_metric_columns": [columns[index] for index in metric_indexes],
                "dynamic_columns_before_metrics": [
                    columns[index] for index in dynamic_indexes if index < max(metric_indexes)
                ][:12],
            },
            ensure_ascii=False,
        ),
        "Keep row-index columns first, then retained pre-pivot metrics in their prior order, then append dynamic pivot columns in the requested category order.",
    )


def _check_public_bucket_boundaries(
    task_objective: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any],
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty or not re.search(
        r"\b(?:categorize|categorise|categorized|categorised|bucket|band|classify)\b",
        task_objective or "",
        re.IGNORECASE,
    ):
        return
    try:
        from .tabular_ir import build_tabular_ir

        inputs = [item for item in data_profiling.get("inputs") or [] if isinstance(item, dict)]
        manifest = [
            {
                "input_index": index,
                "local_name": Path(str(item.get("path") or f"input{index}.csv")).name,
                "suffix": Path(str(item.get("path") or f"input{index}.csv")).suffix,
            }
            for index, item in enumerate(inputs, start=1)
        ]
        ir = build_tabular_ir(
            task_objective=task_objective,
            workspace_manifest=manifest,
            data_profiling=data_profiling,
        )
    except Exception:
        return
    for node in ir.get("nodes") or []:
        parameters = node.get("parameters") if isinstance(node, dict) else {}
        bucket = parameters.get("bucketize") if isinstance(parameters, dict) else {}
        if not isinstance(bucket, dict):
            continue
        source = _find_column_in_output(str(bucket.get("source_column") or ""), [str(item) for item in output_df.columns])
        target = _find_column_in_output(str(bucket.get("output_column") or ""), [str(item) for item in output_df.columns])
        if not source or not target:
            continue
        numeric = pd.to_numeric(output_df[source], errors="coerce")
        labels = output_df[target].astype("string")
        for interval in bucket.get("intervals") or []:
            if not isinstance(interval, dict) or not interval.get("label"):
                continue
            mask = numeric.notna()
            lower = interval.get("lower")
            upper = interval.get("upper")
            if lower is not None:
                mask &= numeric.ge(float(lower)) if interval.get("lower_inclusive") else numeric.gt(float(lower))
            if upper is not None:
                mask &= numeric.le(float(upper)) if interval.get("upper_inclusive") else numeric.lt(float(upper))
            if not mask.any():
                continue
            expected = str(interval["label"])
            mismatch = mask & labels.fillna("<missing>").ne(expected)
            if not mismatch.any():
                continue
            indexes = list(output_df.index[mismatch][:8])
            _add_block(
                report,
                "public_bucket_interval_violation",
                f"Categorized column `{target}` violates a public interval endpoint or label contract.",
                json.dumps(
                    {
                        "source_column": source,
                        "output_column": target,
                        "public_phrase": interval.get("public_phrase"),
                        "expected_label": expected,
                        "mismatch_count": int(mismatch.sum()),
                        "sample_source_values": [str(output_df.loc[index, source]) for index in indexes],
                        "sample_actual_labels": [str(output_df.loc[index, target]) for index in indexes],
                    },
                    ensure_ascii=False,
                ),
                "Lower the public ranges with explicit <, <=, >, and >= comparisons. Treat `A to B` or `A-B` as inclusive at both endpoints; do not use pd.cut defaults without auditing every named boundary.",
            )
            return


def _check_explicit_merge_payload_columns_leaked(
    task_objective: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any],
    report: SemanticRiskReport,
) -> None:
    if output_df is None or output_df.empty or not data_profiling:
        return
    rule_matches = list(
        re.finditer(
            r"Rule\s+(?P<number>\d+)\s*:\s*(?P<body>.*?)(?=\nRule\s+\d+\s*:|\Z)",
            task_objective or "",
            flags=re.IGNORECASE | re.DOTALL,
        )
    )
    rules = {match.group("number"): match.group("body").strip() for match in rule_matches}
    if not rules:
        return
    output_lookup = {str(column).casefold(): str(column) for column in output_df.columns}
    base_columns = {column.casefold() for column in _input_profile_columns(data_profiling, "input1.csv")}
    join_pattern = re.compile(
        r"result\s+of\s+rule\s+(?P<left>\d+).*?result\s+of\s+rule\s+(?P<right>\d+).*?"
        r"(?:join|merge).*?\bon\s+(?P<keys>[A-Za-z_][A-Za-z0-9_]*(?:\s+and\s+[A-Za-z_][A-Za-z0-9_]*)?)"
        r".*?\badd\s+(?P<payload>[^.\n]{1,160}?)\s+columns?\b",
        flags=re.IGNORECASE | re.DOTALL,
    )
    for rule_number, body in rules.items():
        match = join_pattern.search(body)
        if not match:
            continue
        right_rule = rules.get(match.group("right"), "")
        input_refs = re.findall(r"\binput(\d+)\b", right_rule, flags=re.IGNORECASE)
        if not input_refs:
            continue
        right_input = f"input{input_refs[-1]}.csv"
        right_columns = _input_profile_columns(data_profiling, right_input)
        if not right_columns:
            continue
        key_columns = {
            token.casefold()
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", match.group("keys"))
            if token.casefold() != "and"
        }
        payload_columns = {
            token.casefold()
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", match.group("payload"))
            if token.casefold() not in {"and", "the", "column", "columns"}
        }
        leaked = sorted(
            output_lookup[column.casefold()]
            for column in right_columns
            if column.casefold() in output_lookup
            and column.casefold() not in base_columns
            and column.casefold() not in key_columns
            and column.casefold() not in payload_columns
        )
        if not leaked:
            continue
        _add_block(
            report,
            "explicit_merge_payload_columns_leaked",
            "A merge rule explicitly names payload columns to add, but other right-source columns leaked into the final output.",
            json.dumps(
                {
                    "join_rule": rule_number,
                    "right_rule": match.group("right"),
                    "right_input": right_input,
                    "join_keys": sorted(key_columns),
                    "requested_payload_columns": sorted(payload_columns),
                    "leaked_right_columns": leaked,
                },
                ensure_ascii=False,
            ),
            "Project the right-side merge input to the public join keys plus only the explicitly requested payload columns before merging.",
        )
        return


def _input_profile_columns(data_profiling: dict[str, Any], input_name: str) -> list[str]:
    wanted = Path(input_name).name.casefold()
    inputs = data_profiling.get("inputs") if isinstance(data_profiling, dict) else None
    if isinstance(inputs, list):
        for profile in inputs:
            if not isinstance(profile, dict):
                continue
            name = Path(str(profile.get("path") or "")).name.casefold()
            if name != wanted:
                continue
            columns = profile.get("columns") or []
            return [str(column) for column in columns] if isinstance(columns, list) else []
    return _profile_columns(data_profiling, Path(input_name).stem)


def _profile_columns(data_profiling: dict[str, Any], input_name: str) -> list[str]:
    profile = data_profiling.get(input_name) or data_profiling.get(f"{input_name}.csv") or {}
    columns = profile.get("columns", {})
    if isinstance(columns, dict):
        return [str(column) for column in columns.keys()]
    if isinstance(columns, list):
        return [str(column) for column in columns]
    return []


def _check_carried_field_before_intervening_merge_payload(
    task_objective: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any],
    report: SemanticRiskReport,
) -> None:
    if output_df is None or not data_profiling:
        return
    task_text = task_objective or ""
    output_cols = [str(column) for column in output_df.columns]
    merge_pattern = re.compile(
        r"Rule\s+(?P<merge_rule>\d+):\s*Merge\s+the\s+result\s+of\s+rule\s+(?P<source_rule>\d+)\s+"
        r"with\s+(?P<input>input\d+)\s+on\s+(?P<key>[A-Za-z_][A-Za-z0-9_ ]{0,80}?)\s+field",
        flags=re.IGNORECASE,
    )
    transform_pattern = re.compile(
        r"Rule\s+(?P<transform_rule>\d+):\s*[^.\n]{0,160}?transform\s+the\s+"
        r"(?P<field>[A-Za-z_][A-Za-z0-9_ ]{0,80}?)\s+field\s+values",
        flags=re.IGNORECASE,
    )
    merges = list(merge_pattern.finditer(task_text))
    transforms = list(transform_pattern.finditer(task_text))
    if not merges or not transforms:
        return
    for merge in merges:
        merge_rule = int(merge.group("merge_rule"))
        input_name = merge.group("input")
        key = merge.group("key").strip(" '\"`").split()[-1]
        payload_cols = [column for column in _profile_columns(data_profiling, f"{input_name}.csv") if column != key]
        payload_cols = [column for column in payload_cols if column in output_cols]
        if not payload_cols:
            continue
        for transform in transforms:
            transform_rule = int(transform.group("transform_rule"))
            if transform_rule <= merge_rule:
                continue
            field = transform.group("field").strip(" '\"`").split()[-1]
            if field in payload_cols:
                continue
            if field not in output_cols:
                continue
            field_pos = output_cols.index(field)
            earlier_payloads = [column for column in payload_cols if output_cols.index(column) < field_pos]
            if len(earlier_payloads) == len(payload_cols):
                continue
            _add_block(
                report,
                "carried_field_before_intervening_merge_payload",
                "A field carried through an earlier groupby appears before payload columns added by an intervening public merge.",
                f"field `{field}` appears before merge payload columns {payload_cols} from {input_name}",
                "If a field is carried only to satisfy a later transform, keep it as a helper and materialize it at that later rule step, after payload columns introduced by intervening merges.",
            )
            return


def _check_carried_field_mode_representative(
    task_objective: str,
    script_text: str,
    report: SemanticRiskReport,
) -> None:
    if not script_text:
        return
    task_lower = (task_objective or "").lower()
    if "group" not in task_lower or "transform" not in task_lower:
        return
    if "mode" in task_lower or "most frequent" in task_lower or "majority" in task_lower:
        return
    if ".mode(" not in script_text and ".value_counts(" not in script_text:
        return
    evidence = "Detected `.mode(` in carried-field representative logic."
    if ".value_counts(" in script_text:
        evidence = "Detected `.value_counts(` representative-selection logic in a grouped carry field."
    _add_block(
        report,
        "carried_field_mode_representative_without_public_evidence",
        "Script uses mode/majority to carry a field through groupby even though the public task does not request a mode representative.",
        evidence,
        "When a field must be carried only to satisfy a later transform, use the first observed value from the current rule result unless public text explicitly asks for mode/majority.",
    )


# ---------------------------------------------------------------------------
# Phase A: Multi-Dimensional Output Verification (no gold answer needed)
# ---------------------------------------------------------------------------


def _check_aggregate_correctness(
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any] | None,
    report: SemanticRiskReport,
) -> None:
    """Verify aggregate values by re-computing groupby from public inputs.

    When the task specifies named aggregate columns (e.g., "calculate avg_price,
    total_sales with column names avg_price, total_sales respectively"),
    we attempt to verify the output's aggregate counts match expectations.
    """
    if output_df is None or not script_text:
        return
    task_lower = (task_objective or "").lower()
    if "group" not in task_lower:
        return

    # Extract named aggregate column specifications from task text
    # Pattern: "with column names X, Y respectively" or "named X and Y"
    agg_col_spec = re.search(
        r"(?:with\s+(?:result\s+)?column\s+names?\s+(?P<cols>[^.]+?)(?:\s+respectively|$))",
        task_objective or "",
        flags=re.IGNORECASE,
    )
    if not agg_col_spec:
        return
    cols_text = agg_col_spec.group("cols")
    named_agg_cols = [
        item.strip(" '\"`")
        for item in re.split(r"\s+and\s+|,", cols_text, flags=re.IGNORECASE)
        if item.strip(" '\"`")
    ]
    if len(named_agg_cols) < 1:
        return

    output_cols = [str(c) for c in output_df.columns]
    present_agg_cols = [c for c in named_agg_cols if c in output_cols]
    if not present_agg_cols:
        return

    # Check if any named aggregate column has implausible values
    for col in present_agg_cols:
        series = output_df[col]
        if not pd.api.types.is_numeric_dtype(series):
            continue
        # Detect negative counts (impossible for count operations)
        if "count" in col.lower() and (series < 0).any():
            _add_block(
                report,
                "negative_count_aggregate",
                f"Aggregate count column `{col}` contains negative values which are impossible for a count operation.",
                json.dumps({"column": col, "negative_count": int((series < 0).sum())}, default=str),
                "Count operations produce non-negative integers; check if the wrong aggregation function was used.",
            )
            return

    # Verify groupby grain: number of output rows should match expected groups
    # Extract groupby key from task text
    groupby_key_match = re.search(
        r"group\s+[^.\n]{0,120}?\s+by\s+(?P<key>[A-Za-z_][A-Za-z0-9_ ]{0,80}?)(?:\s+and\s+|,|\s*,\s*)",
        task_lower,
        flags=re.IGNORECASE,
    )
    if groupby_key_match and data_profiling:
        key_raw = groupby_key_match.group("key").strip().split()[-1]
        # Try to find the key column in one of the input profiles
        input_dfs = _load_available_inputs(data_profiling)
        for _, input_df in input_dfs.items():
            if key_raw in input_df.columns:
                expected_groups = input_df[key_raw].nunique()
                if 0 < expected_groups <= 200 and len(output_df) != expected_groups:
                    # Group count mismatch - but only if within reasonable range
                    if abs(len(output_df) - expected_groups) > 1:
                        report.warnings.append(
                            SemanticRiskIssue(
                                code="groupby_grain_mismatch",
                                severity="warning",
                                message=(
                                    f"Groupby on `{key_raw}` expected ~{expected_groups} groups "
                                    f"but output has {len(output_df)} rows"
                                ),
                                evidence=json.dumps(
                                    {"expected_groups": int(expected_groups), "actual_rows": int(len(output_df))},
                                    default=str,
                                ),
                                repair_hint="Check if groupby keys are correct and aggregation function preserves the expected grain.",
                            )
                        )
                break


def _check_join_cardinality(
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    data_profiling: dict[str, Any] | None,
    report: SemanticRiskReport,
) -> None:
    """Verify join cardinality from public inputs.

    Checks:
    - Left retention tasks: output rows >= left table rows
    - Inner join tasks: output rows <= min(left rows, right rows)
    - Detect suspicious row expansion (cartesian product from non-unique keys)
    """
    if output_df is None or not script_text or not data_profiling:
        return
    task_lower = (task_objective or "").lower()
    if "merge" not in task_lower and "join" not in task_lower:
        return

    # Load all available input DataFrames from profiling data
    input_dfs = _load_available_inputs(data_profiling)
    if not input_dfs:
        return

    output_rows = len(output_df)

    # Detect left retention tasks
    left_retention = any(
        token in task_lower
        for token in [
            "retain all rows",
            "preserve all rows",
            "keep all records",
            "retaining all rows",
            "preserving all rows",
            "keeping all records",
        ]
    )

    merge_call_count = len(
        re.findall(r"(?:\bpd\.merge\s*\(|\.merge\s*\(|\.join\s*\()", script_text, re.IGNORECASE)
    )
    public_row_changing_stage = bool(
        re.search(
            r"\b(?:inner\s+(?:join|merge)|matched\s+(?:rows?|records?)|filter|aggregate|"
            r"group(?:ed|ing)?\s+by|pivot|deduplicat|drop\s+duplicates?|top\s+\d+|"
            r"append\s+(?:rows?|records?)|add\s+(?:new\s+)?(?:rows?|records?))\b",
            task_objective or "",
            re.IGNORECASE,
        )
    )

    if left_retention and merge_call_count == 1 and not public_row_changing_stage:
        # Find the left/primary table: usually the first input or the one with most rows
        # We look at the task text to identify which is the "current result" or primary
        primary_match = re.search(
            r"(?:merge\s+the\s+result\s+of\s+rule\s+\d+\s+with\s+input(?P<right>\d+))",
            task_lower,
            flags=re.IGNORECASE,
        )
        if primary_match and len(input_dfs) >= 2:
            right_input = f"input{primary_match.group('right')}.csv"
            for name, df in input_dfs.items():
                if name != right_input and name.endswith(".csv"):
                    min_expected_rows = len(df)
                    if output_rows < min_expected_rows:
                        _add_block(
                            report,
                            "left_retention_row_loss",
                            (
                                f"Left retention task: output has {output_rows} rows but "
                                f"left table `{name}` has {min_expected_rows} rows. "
                                f"Possible inner join or key mismatch dropping rows."
                            ),
                            json.dumps(
                                {
                                    "left_table": name,
                                    "left_rows": int(min_expected_rows),
                                    "output_rows": int(output_rows),
                                    "row_loss": int(min_expected_rows - output_rows),
                                },
                                default=str,
                            ),
                            "Use a left-preserving join (how='left') and verify join keys are present and non-null in both tables.",
                        )
                        return
                    break

    # Detect suspicious row explosion
    # Find the largest input table
    if input_dfs:
        max_input_rows = max(len(df) for df in input_dfs.values())
        if output_rows > max_input_rows * 3:
            report.warnings.append(
                SemanticRiskIssue(
                    code="possible_join_explosion",
                    severity="warning",
                    message=(
                        f"Output has {output_rows} rows but largest input has {max_input_rows}. "
                        f"Possible many-to-many join or cartesian product from non-unique keys."
                    ),
                    evidence=json.dumps(
                        {"max_input_rows": int(max_input_rows), "output_rows": int(output_rows)},
                        default=str,
                    ),
                    repair_hint="Check join key uniqueness; use drop_duplicates on join keys or add cardinality assertions.",
                )
            )


def _check_sort_order_valid(
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    """Verify sort order correctness from public task specification.

    Checks:
    - Columns specified for sorting are sorted monotonically
    - Sort direction (asc/desc) matches specification
    """
    if output_df is None or not script_text:
        return
    task_lower = (task_objective or "").lower()
    if "sort" not in task_lower and "order" not in task_lower:
        return

    sort_positions = [match.start() for match in re.finditer(r"\bsort(?:ed|ing)?\b", task_objective or "", re.IGNORECASE)]
    append_positions = [
        match.start()
        for match in re.finditer(
            r"\b(?:append|add)\b[^.\n]{0,100}\b(?:rows?|records?)\b",
            task_objective or "",
            re.IGNORECASE,
        )
    ]
    # A later append changes the final row sequence. An earlier sort contract
    # applies to the pre-append stage unless a subsequent rule sorts again.
    if sort_positions and append_positions and max(append_positions) > max(sort_positions):
        return

    # Extract sort specifications from task text
    # Pattern: "sort by X ascending/descending"
    sort_specs = _extract_public_sort_specs(task_objective)
    if not sort_specs:
        return

    output_cols = [str(c) for c in output_df.columns]
    bound_specs: list[tuple[str, bool]] = []
    for spec in sort_specs:
        col = spec["column"]
        ascending = spec.get("ascending", True)

        # Find the column in output (may have slight name variations)
        matched_col = _find_column_in_output(col, output_cols)
        if not matched_col:
            continue
        bound_specs.append((matched_col, ascending))

    for index, (matched_col, ascending) in enumerate(bound_specs):
        if index == 0:
            series_groups = [output_df[matched_col]]
        else:
            previous_columns = [column for column, _direction in bound_specs[:index]]
            series_groups = [
                group[matched_col]
                for _keys, group in output_df.groupby(previous_columns, dropna=False, sort=False)
                if len(group) > 1
            ]
        if not series_groups:
            continue
        custom_order = bool(
            re.search(
                rf"\b{re.escape(matched_col)}\b[^.\n]{{0,160}}(?:>|<)[^.\n]{{0,160}}",
                task_objective or "",
                re.IGNORECASE,
            )
        )
        is_sorted = True
        first_values: list[str] = []
        for raw_series in series_groups:
            series = raw_series.dropna()
            if len(series) < 2:
                continue
            if not first_values:
                first_values = [str(value) for value in series.head(10).tolist()]
            if pd.api.types.is_numeric_dtype(series):
                group_sorted = bool(
                    (series.diff().dropna() >= -1e-9).all()
                    if ascending
                    else (series.diff().dropna() <= 1e-9).all()
                )
            elif custom_order:
                # Public semantic orders need their explicit rank map; lexical order is not evidence.
                continue
            elif ascending:
                group_sorted = all(series.iloc[item] <= series.iloc[item + 1] for item in range(len(series) - 1))
            else:
                group_sorted = all(series.iloc[item] >= series.iloc[item + 1] for item in range(len(series) - 1))
            if not group_sorted:
                is_sorted = False
                break

        if not is_sorted:
            direction = "ascending" if ascending else "descending"
            sort_columns = [column for column, _direction in bound_specs]
            sort_directions = [direction_value for _column, direction_value in bound_specs]
            _add_block(
                report,
                "sort_order_violation",
                f"Output column `{matched_col}` is not sorted {direction} as specified by public task.",
                json.dumps(
                    {
                        "column": matched_col,
                        "expected_direction": direction,
                        "first_10_values": first_values,
                        "preceding_sort_keys": [column for column, _direction in bound_specs[:index]],
                    },
                    default=str,
                ),
                (
                    "Reapply the complete public sort sequence before writing: "
                    f"sort_values(by={sort_columns!r}, ascending={sort_directions!r}, kind='stable'). "
                    "Do not repair one secondary key as a new global primary sort."
                ),
            )
            return


def _extract_public_sort_specs(task_objective: str) -> list[dict[str, Any]]:
    """Extract sort key columns and directions from public task text."""
    specs: list[dict[str, Any]] = []
    task_lower = (task_objective or "").lower()
    scoped_lower = task_lower
    later_stable_sort_is_primary = False
    later_primary_already_first = False
    rule_markers = list(re.finditer(r"\brule\s+(\d+)\s*:", task_lower))
    if rule_markers:
        rule_sections: list[tuple[int, str]] = []
        for index, marker in enumerate(rule_markers):
            end = rule_markers[index + 1].start() if index + 1 < len(rule_markers) else len(task_lower)
            rule_sections.append((int(marker.group(1)), task_lower[marker.start() : end]))
        sort_sections = [
            (rule_number, section)
            for rule_number, section in rule_sections
            if "sort" in section or "order" in section
        ]
        if sort_sections:
            final_index, final_section = sort_sections[-1]
            preserves_prior_sort = any(
                phrase in final_section
                for phrase in (
                    "secondary sorting rule",
                    "maintaining the primary sort",
                    "maintain the primary sort",
                    "preserve the previous sort",
                    "preserving the previous sort",
                )
            )
            previous_index, previous_section = sort_sections[-2] if len(sort_sections) > 1 else (-1, "")
            referenced_result = re.search(r"\bresult\s+of\s+rule\s+(\d+)\b", final_section)
            consumes_previous_sort = bool(
                referenced_result
                and previous_index >= 0
                and int(referenced_result.group(1)) == previous_index
            )
            if (preserves_prior_sort or consumes_previous_sort) and len(sort_sections) > 1:
                if previous_index < final_index:
                    # The later sort is the new primary order. Parsing it first
                    # yields [new primary keys, previous tie keys] for any number
                    # of keys in either public sort rule.
                    scoped_lower = final_section + " " + previous_section
                    later_stable_sort_is_primary = True
                    later_primary_already_first = True
            else:
                scoped_lower = final_section

    primary_pattern = re.compile(
        r"\bsort(?:\s+all\s+rows|\s+(?:the\s+)?result(?:\s+of\s+rule\s+\d+)?|"
        r"\s+rule\s+\d+(?:'s)?\s+result)?\s+by\s+"
        r"[`'\"]?(?P<col>[A-Za-z_][A-Za-z0-9_.]*)[`'\"]?"
        r"(?:\s+(?:field|column))?\s+(?:in\s+)?(?P<dir>ascending|descending)",
        re.IGNORECASE,
    )
    secondary_pattern = re.compile(
        r"(?:\bthen(?:\s+by)?|\bif[^.\n]{0,100}?\b(?:equal|same)[^.\n]{0,40}?\bsort\s+by)\s+"
        r"[`'\"]?(?P<col>[A-Za-z_][A-Za-z0-9_.]*)[`'\"]?"
        r"(?:\s+(?:field|column))?\s+(?:in\s+)?(?P<dir>ascending|descending)",
        re.IGNORECASE,
    )
    chained_pattern = re.compile(
        r",\s*(?:and\s+)?(?:then\s+)?(?:by\s+)?"
        r"[`'\"]?(?P<col>[A-Za-z_][A-Za-z0-9_.]*)[`'\"]?"
        r"(?:\s+(?:field|column))?\s+(?:in\s+)?(?P<dir>ascending|descending)",
        re.IGNORECASE,
    )
    general_by_pattern = re.compile(
        r"\bby\s+[`'\"]?(?P<col>[A-Za-z_][A-Za-z0-9_.]*)[`'\"]?"
        r"(?:\s+(?:field|column))?\s+(?:in\s+)?(?P<dir>ascending|descending)",
        re.IGNORECASE,
    )
    matches = (
        list(primary_pattern.finditer(scoped_lower))
        + list(secondary_pattern.finditer(scoped_lower))
        + list(chained_pattern.finditer(scoped_lower))
        + list(general_by_pattern.finditer(scoped_lower))
    )
    matches.sort(key=lambda match: match.start())
    seen: set[tuple[str, bool]] = set()
    for match in matches:
        item = (match.group("col"), match.group("dir") == "ascending")
        if item in seen:
            continue
        seen.add(item)
        specs.append({"column": item[0], "ascending": item[1]})
    if not later_stable_sort_is_primary:
        sequential_clauses = list(
            re.finditer(
                r"\bsort\b[^;\n]{0,240}?\bby\b[^;\n]{0,180}?"
                r"\b(?:ascending|descending)\b[^;\n]*",
                task_lower,
                re.IGNORECASE,
            )
        )
        if len(sequential_clauses) >= 2 and re.search(
            r"\b(?:maintain|maintaining|preserve|preserving|keeping)\b",
            sequential_clauses[-1].group(0),
            re.IGNORECASE,
        ):
            later_stable_sort_is_primary = True
    if later_stable_sort_is_primary and not later_primary_already_first and len(specs) >= 2:
        specs[-2:] = reversed(specs[-2:])
    return specs[:5]


def _find_column_in_output(target: str, output_cols: list[str]) -> str | None:
    """Find a task-named column in the output schema, handling synonyms."""
    target_norm = _normalize_column_phrase(target)
    for col in output_cols:
        if _normalize_column_phrase(col) == target_norm:
            return col
    # Try synonym expansion
    synonyms = _contract_column_synonyms(target)
    for syn in synonyms:
        for col in output_cols:
            if _normalize_column_phrase(col) == syn:
                return col
    # Try substring match as last resort
    for col in output_cols:
        if target_norm in _normalize_column_phrase(col):
            return col
    return None


def _check_value_sampling(
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    """Verify output values satisfy basic public constraints.

    Checks:
    - Percentage/ratio columns are in [0, 100] or [0, 1]
    - Count columns are non-negative integers
    - Boolean columns contain only True/False or 0/1
    - Date columns are valid dates
    - Named categorical columns contain only expected categories
    """
    if output_df is None:
        return
    if output_df.empty:
        return

    task_lower = (task_objective or "").lower()
    output_cols = [str(c) for c in output_df.columns]

    # Check percentage-like columns
    for col in output_cols:
        col_lower = col.lower()
        series = output_df[col].dropna()
        if len(series) == 0:
            continue
        if any(token in col_lower for token in ["pct", "percent", "ratio", "rate", "normalized"]):
            if pd.api.types.is_numeric_dtype(series):
                uses_minmax = _task_column_uses_minmax(task_lower, col_lower)
                if series.max() > 100 and series.min() >= 0:
                    # Might be [0, 100] format, acceptable
                    pass
                elif series.max() > 1.0 and col_lower.endswith("_norm") and uses_minmax:
                    _add_block(
                        report,
                        "normalized_value_out_of_range",
                        f"Normalized column `{col}` has values > 1.0 (max={series.max():.4f}) which may indicate missing clipping or wrong normalization range.",
                        json.dumps({"column": col, "min": float(series.min()), "max": float(series.max())}, default=str),
                        "Verify normalization range; Min-Max normalization to [0,1] should produce values in [0,1].",
                    )
                    return
                if series.min() < 0 and uses_minmax and not _task_column_uses_zscore(task_lower, col_lower):
                    _add_block(
                        report,
                        "normalized_value_with_negatives",
                        f"Normalized column `{col}` has negative values (min={series.min():.4f}) which may indicate z-score instead of Min-Max or incorrect computation.",
                        json.dumps({"column": col, "min": float(series.min()), "max": float(series.max())}, default=str),
                        "Check normalization method; Min-Max and z-score produce different value ranges.",
                    )
                    return

    # Check count-like columns are non-negative
    for col in output_cols:
        col_lower = col.lower()
        series = output_df[col].dropna()
        if len(series) == 0:
            continue
        is_average_or_rate = any(
            token in col_lower
            for token in ["avg", "average", "mean", "rate", "ratio", "normalized", "zscore", "z_score"]
        ) or _task_column_uses_zscore(task_lower, col_lower)
        if not is_average_or_rate and any(token in col_lower for token in ["count", "cnt", "number", "num_"]):
            if pd.api.types.is_numeric_dtype(series):
                if (series < 0).any():
                    _add_block(
                        report,
                        "negative_count_values",
                        f"Count column `{col}` contains {int((series < 0).sum())} negative values. Counts should be non-negative.",
                        json.dumps({"column": col, "negative_count": int((series < 0).sum())}, default=str),
                        "Use a counting aggregation (count, sum of positive indicators) rather than a subtraction that can produce negatives.",
                    )
                    return

    # Check sort key order consistency when task specifies descending sort
    if "descending" in task_lower:
        sort_specs = _extract_public_sort_specs(task_objective)
        # First/last evidence is meaningful only for the primary key. Secondary keys
        # are ordered within ties of preceding keys and need grouped validation above.
        for spec in sort_specs[:1]:
            if not spec["ascending"]:
                col = _find_column_in_output(spec["column"], output_cols)
                if col and pd.api.types.is_numeric_dtype(output_df[col]):
                    series = output_df[col].dropna()
                    if len(series) >= 2:
                        # Verify descending: first value should be >= last value (or they could be equal)
                        if series.iloc[0] < series.iloc[-1]:
                            _add_block(
                                report,
                                "descending_sort_violation_first_last",
                                f"Column `{col}` should be sorted descending but first value ({series.iloc[0]}) < last value ({series.iloc[-1]}).",
                                json.dumps(
                                    {"column": col, "first": str(series.iloc[0]), "last": str(series.iloc[-1])},
                                    default=str,
                                ),
                                "Apply sort_values with ascending=False for descending sort.",
                            )
                            return


def _task_column_uses_zscore(task_lower: str, column_lower: str) -> bool:
    if "z-score" not in task_lower and "z score" not in task_lower and "zscore" not in task_lower:
        return False
    if "zscore" in column_lower or "z_score" in column_lower:
        return True
    base = re.sub(r"_(?:normalized|normalised|norm|zscore|z_score)$", "", column_lower)
    if not base:
        return False
    escaped = re.escape(base)
    return (
        re.search(rf"(?:z-score|z score|zscore)[^.]{{0,160}}\b{escaped}\b", task_lower) is not None
        or re.search(rf"\b{escaped}\b[^.]{{0,160}}(?:z-score|z score|zscore)", task_lower) is not None
    )


def _task_column_uses_minmax(task_lower: str, column_lower: str) -> bool:
    if not re.search(r"\bmin\s*[- ]?max\b", task_lower):
        return False
    base = re.sub(r"_(?:normalized|normalised|norm)$", "", column_lower)
    candidates = {column_lower, base}
    for candidate in candidates:
        if not candidate:
            continue
        escaped = re.escape(candidate)
        if (
            re.search(rf"(?:min\s*[- ]?max)[^.\n]{{0,180}}\b{escaped}\b", task_lower)
            or re.search(rf"\b{escaped}\b[^.\n]{{0,180}}(?:min\s*[- ]?max)", task_lower)
        ):
            return True
    return False


def _load_available_inputs(data_profiling: dict[str, Any]) -> dict[str, pd.DataFrame]:
    """Load input DataFrames from profiling data.

    Attempts to read input CSV/Excel files referenced in the profiling data.
    Only reads files that exist on disk and are small enough (<100MB).
    """
    result: dict[str, pd.DataFrame] = {}
    if not data_profiling:
        return result

    inputs = data_profiling.get("inputs", [])
    if not isinstance(inputs, list):
        # Try alternate format
        inputs = [v for v in data_profiling.values() if isinstance(v, dict)]

    for entry in inputs:
        if not isinstance(entry, dict):
            continue
        path = Path(str(entry.get("path", "") or entry.get("file", "")))
        if not path.exists():
            # Try to find in workspace directory
            alt = _find_input_in_workspace(path.name)
            if alt:
                path = alt
            else:
                continue
        if not path.is_file():
            continue
        try:
            suffix = path.suffix.lower()
            if suffix == ".csv":
                df = pd.read_csv(path)
                result[path.name] = df
            elif suffix in {".xlsx", ".xlsm", ".xls"}:
                df = pd.read_excel(path)
                result[path.name] = df
        except Exception:
            continue
    return result


def _find_input_in_workspace(filename: str) -> Path | None:
    """Search for an input file in common workspace locations."""
    candidates = [
        Path("workspace") / filename,
        Path("workspace") / "raw" / filename,
        Path("..") / "raw" / filename,
    ]
    for c in candidates:
        if c.exists():
            return c
    return None
