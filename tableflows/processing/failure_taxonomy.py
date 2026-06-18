from __future__ import annotations

from collections import Counter
from typing import Any


FAILURE_TAXONOMY: dict[str, dict[str, str]] = {
    "NO_OUTPUT_FILES": {
        "category": "artifact_generation",
        "capability": "write_output",
        "remediation": "Ensure the executor writes at least one output artifact under the output directory.",
    },
    "MISSING_OUTPUT_FILE": {
        "category": "artifact_generation",
        "capability": "write_output",
        "remediation": "Check final output path construction and file creation.",
    },
    "OUTPUT_SUFFIX_MISMATCH": {
        "category": "artifact_contract",
        "capability": "format_conversion",
        "remediation": "Use the output suffix requested by the public task contract.",
    },
    "OUTPUT_FILENAME_MISMATCH": {
        "category": "artifact_contract",
        "capability": "write_output",
        "remediation": "Write the output artifact using the filename explicitly requested by the public task contract.",
    },
    "OUTPUT_FILE_COUNT_MISMATCH": {
        "category": "artifact_contract",
        "capability": "write_output",
        "remediation": "Produce exactly the number of output artifacts requested by the public task contract.",
    },
    "OUTPUT_OUTSIDE_DIR": {
        "category": "artifact_safety",
        "capability": "write_output",
        "remediation": "Write outputs under the run output directory only.",
    },
    "OUTPUT_UNREADABLE": {
        "category": "artifact_generation",
        "capability": "write_output",
        "remediation": "Validate output files with pandas/openpyxl before finalizing.",
    },
    "WORKBOOK_SHEETS_MISSING": {
        "category": "workbook_structure",
        "capability": "excel_workbook_grounding",
        "remediation": "Preserve input workbook sheets unless the public instruction explicitly asks to remove them.",
    },
    "WORKBOOK_TARGET_SHEET_MISSING": {
        "category": "workbook_structure",
        "capability": "excel_range_inspection",
        "remediation": "Inspect and write the workbook sheet named by the public task contract.",
    },
    "WORKBOOK_FORMULA_CHANGED": {
        "category": "workbook_formula",
        "capability": "excel_formula_preservation",
        "remediation": "Use workbook-aware editing and preserve formulas that the public task contract says should remain unchanged.",
    },
    "INPUT_MUTATED": {
        "category": "artifact_safety",
        "capability": "input_immutability",
        "remediation": "Treat raw inputs as read-only and write transformed data to a new output file.",
    },
    "INPUT_MISSING_AFTER_EXECUTION": {
        "category": "artifact_safety",
        "capability": "input_immutability",
        "remediation": "Do not delete or move input files during processing.",
    },
    "MENTIONED_COLUMNS_MISSING": {
        "category": "schema_grounding",
        "capability": "column_resolution",
        "remediation": "Inspect workbook columns and map requested names before coding.",
    },
    "EXACT_SCHEMA_MISMATCH": {
        "category": "schema_projection",
        "capability": "exact_projection",
        "remediation": "Finalize output with exactly the requested columns in order.",
    },
    "OUTPUT_HELPER_COLUMNS_PRESENT": {
        "category": "schema_projection",
        "capability": "helper_column_cleanup",
        "remediation": "Drop accidental index, merge indicator, or scratch helper columns before writing output.",
    },
    "ROW_COUNT_MISMATCH": {
        "category": "row_count_contract",
        "capability": "row_preservation",
        "remediation": "Check whether the task requests row preservation or row reduction.",
    },
    "TOP_K_ROW_COUNT_EXCEEDED": {
        "category": "ranking",
        "capability": "top_k",
        "remediation": "Apply top-k truncation after sorting and before writing output.",
    },
    "DUPLICATE_ROWS_REMAIN": {
        "category": "deduplication",
        "capability": "deduplicate_rows",
        "remediation": "Drop duplicate rows using the key columns from the public task contract before writing output.",
    },
    "DEDUP_ROW_COUNT_MISMATCH": {
        "category": "deduplication",
        "capability": "deduplicate_rows",
        "remediation": "Verify deduplicated output row count against the input key unique count from the public workbook profile.",
    },
    "GROUPBY_KEY_DUPLICATES_REMAIN": {
        "category": "aggregation",
        "capability": "groupby_aggregation",
        "remediation": "Aggregate to one output row per public group key instead of keeping row-level records.",
    },
    "GROUPBY_ROW_COUNT_MISMATCH": {
        "category": "aggregation",
        "capability": "groupby_aggregation",
        "remediation": "Verify grouped output row count against the group key unique count from the public workbook profile.",
    },
    "SORT_ORDER_VIOLATION": {
        "category": "ranking",
        "capability": "sort",
        "remediation": "Use stable sorting with the requested direction and tie-breaking.",
    },
    "JOIN_CARTESIAN_BOUND_EXCEEDED": {
        "category": "join_cardinality",
        "capability": "join",
        "remediation": "Check join keys and avoid unintended many-to-many expansion.",
    },
    "LEFT_JOIN_ROW_COUNT_TOO_LOW": {
        "category": "join_cardinality",
        "capability": "left_join_preservation",
        "remediation": "Use a left join and avoid dropping unmatched left rows unless a later row-reduction step is requested.",
    },
    "LEFT_JOIN_UNIQUE_RIGHT_ROW_COUNT_MISMATCH": {
        "category": "join_cardinality",
        "capability": "left_join_preservation",
        "remediation": "When the right key is unique, verify the left join preserves left row count.",
    },
    "INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED": {
        "category": "join_cardinality",
        "capability": "inner_join",
        "remediation": "Check duplicate keys and avoid accidental many-to-many inner joins.",
    },
    "AUDIT_LOAD_ERROR": {
        "category": "audit_integrity",
        "capability": "reproducibility",
        "remediation": "Ensure run_summary.json is valid JSON and accessible.",
    },
    "MISSING_REQUIRED_FIELD": {
        "category": "audit_integrity",
        "capability": "reproducibility",
        "remediation": "Export required run summary fields before reporting results.",
    },
    "HIDDEN_FALLBACK_USED": {
        "category": "trust_violation",
        "capability": "trusted_execution",
        "remediation": "Remove hidden fallback from the execution path and rerun clean baseline.",
    },
    "TASK_SPECIFIC_PATCH_USED": {
        "category": "trust_violation",
        "capability": "generalization",
        "remediation": "Replace task-specific patch with a tested general rule or operator.",
    },
    "FORBIDDEN_ARTIFACT_USED": {
        "category": "trust_violation",
        "capability": "artifact_guard",
        "remediation": "Block access to hidden/gold/answer artifacts and rerun.",
    },
    "OFFICIAL_SCORE_DRIVEN_REPAIR": {
        "category": "trust_violation",
        "capability": "repair_governance",
        "remediation": "Keep official benchmark scores out of the repair loop.",
    },
    "OFFICIAL_SCORE_VISIBLE": {
        "category": "trust_violation",
        "capability": "repair_governance",
        "remediation": "Keep official benchmark scores out of agent-visible state.",
    },
    "BENCHMARK_VISIBLE_TO_AGENT": {
        "category": "trust_violation",
        "capability": "benchmark_isolation",
        "remediation": "Mark benchmark reports visible_to_agent=false.",
    },
    "BENCHMARK_USED_FOR_REPAIR": {
        "category": "trust_violation",
        "capability": "benchmark_isolation",
        "remediation": "Mark benchmark reports used_for_repair=false and rerun.",
    },
    "NO_SDK_NODE": {
        "category": "agent_attribution",
        "capability": "sdk_runtime",
        "remediation": "Do not count this run as Agent-only unless at least one SDK node executed.",
    },
    "STRICT_SDK_NODE_FAILED": {
        "category": "agent_attribution",
        "capability": "sdk_runtime",
        "remediation": "Inspect the SDK node trajectory and fix prompt/tool/runtime issues without falling back to legacy execution.",
    },
    "SDK_RECOVERED_AFTER_ERROR": {
        "category": "agent_attribution",
        "capability": "sdk_runtime_contract",
        "remediation": "Make the SDK node satisfy its final-answer contract; report recovered workspace scripts separately.",
    },
    "MISSING_ARTIFACT_HASHES": {
        "category": "audit_integrity",
        "capability": "artifact_hashing",
        "remediation": "Hash all output artifacts in run_summary.json.",
    },
    "OUTPUT_WITHOUT_HASH": {
        "category": "audit_integrity",
        "capability": "artifact_hashing",
        "remediation": "Add missing output artifact hashes before reporting.",
    },
    "TRAJECTORY_PATH_MISSING_ON_DISK": {
        "category": "audit_integrity",
        "capability": "trajectory_audit",
        "remediation": "Preserve trajectory JSON alongside run artifacts.",
    },
}


UNKNOWN_FAILURE = {
    "category": "unknown",
    "capability": "unknown",
    "remediation": "Inspect the raw failure code and add a general taxonomy mapping if recurring.",
}


def classify_failure_code(code: str) -> dict[str, str]:
    item = FAILURE_TAXONOMY.get(str(code), UNKNOWN_FAILURE)
    return {"code": str(code), **item}


def categorize_failure_counts(counts: dict[str, Any]) -> dict[str, int]:
    category_counts: Counter[str] = Counter()
    for code, count in (counts or {}).items():
        category = classify_failure_code(str(code))["category"]
        try:
            category_counts[category] += int(count)
        except (TypeError, ValueError):
            category_counts[category] += 0
    return dict(sorted(category_counts.items()))


def explain_failure_distribution(counts: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for code, count in sorted((counts or {}).items()):
        classified = classify_failure_code(str(code))
        rows.append({**classified, "count": int(count or 0)})
    return rows
