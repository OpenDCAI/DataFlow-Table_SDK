from __future__ import annotations

import ast
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from .models import SDKProcessingPayload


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


@dataclass
class SemanticRiskIssue:
    code: str
    severity: str
    message: str
    evidence: str = ""
    repair_hint: str = ""


@dataclass
class SemanticRiskReport:
    schema_version: str = "tableflow.sdk_semantic_risk.v1"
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

    output_df = _read_first_csv(processed_files)
    if output_df is not None:
        report.output_evidence = {
            "rows": int(len(output_df)),
            "columns": [str(column) for column in output_df.columns],
            "duplicate_columns": [str(column) for column in output_df.columns[output_df.columns.duplicated()].tolist()],
        }

    _check_zscore_default(task_lower, script_text, report)
    _check_single_token_split(script_text, report)
    _check_null_separator_concat(task_lower, script_text, report)
    _check_source_column_retention(task_lower, script_text, output_df, report)
    _check_large_external_mapping(task_lower, script_text, report)
    _check_filtered_input_result_used(task_objective, script_text, report)
    _check_split_delete_source_retained(task_objective, output_df, report)
    _check_split_delete_semantic_aliases_retained(task_objective, script_text, output_df, report)
    _check_occurrence_pairing_merge_without_evidence(task_lower, script_text, report)
    _check_semijoin_or_deduped_merge_without_evidence(task_lower, script_text, report)
    _check_output_all_columns_missing_later_transformed_fields(task_objective, output_df, report)
    _check_conditional_count_without_prefilter(task_objective, script_text, report)
    _check_count_pivot_sparse_missing_values(task_objective, output_df, report)
    _check_count_pivot_blanket_zero_fill_after_left_merge(task_objective, script_text, output_df, report)
    _check_named_aggregation_columns_interleaved(task_objective, output_df, report)
    _check_carried_field_before_intervening_merge_payload(task_objective, output_df, data_profiling or {}, report)
    _check_carried_field_mode_representative(task_objective, script_text, report)
    _check_ambiguous_post_merge_payload_column(task_objective, script_text, report)
    _check_projected_merge_drops_later_fill_payload(task_objective, script_text, data_profiling or {}, report)
    _check_unresolved_contract_conflict(payload_text, report)

    report.valid = not report.blocking_issues
    return report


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


def _check_single_token_split(script_text: str, report: SemanticRiskReport) -> None:
    if "str.split" not in script_text or "expand=True" not in script_text:
        return
    indexes_second_column = re.search(r"\b\w+\s*\[\s*1\s*\]", script_text) is not None
    has_padding = any(token in script_text for token in ["reindex(columns=range(2))", "if 1 not in", "split_names.columns", "parts.columns"])
    if indexes_second_column and not has_padding:
        _add_block(
            report,
            "two_part_split_without_padding",
            "Script indexes the second split column after `str.split(..., expand=True)` without padding missing second parts.",
            "Detected `str.split(... expand=True)` and `[1]` access without visible padding guard.",
            "Make split operations total: reindex split result to two columns or create a missing second column before assigning first/last parts.",
        )


def _check_null_separator_concat(task_lower: str, script_text: str, report: SemanticRiskReport) -> None:
    mentions_format = any(token in task_lower for token in ["format", "combine", "merge the", "new column", "contact", "info"])
    has_separator_concat = any(sep in script_text for sep in ['"|"', "'|'", '" - "', "' - '", '"-"', "'-'"])
    fills_blank = ".fillna(\"\")" in script_text or ".fillna('')" in script_text
    if mentions_format and has_separator_concat and fills_blank:
        _add_block(
            report,
            "nullable_components_concat_to_separator_only",
            "Formatted string construction fills nullable components with empty strings before adding separators.",
            "Detected fillna(\"\") with separator concatenation.",
            "For formatted fields assembled from nullable components, preserve null when all components are missing/blank; only add separators when at least one component is real.",
        )


def _check_source_column_retention(
    task_lower: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    if not any(token in task_lower for token in ["delete", "remove", "drop", "split"]):
        return
    columns = {str(column) for column in output_df.columns}
    risky_pairs = [
        ("Neighborhood", ["District", "SubArea"]),
        ("Bldg.Type", ["BuildingCategory", "BuildingSubtype"]),
        ("player_full_name", ["first_name", "last_name"]),
    ]
    for source, derived in risky_pairs:
        if source in columns and all(column in columns for column in derived):
            _add_block(
                report,
                "split_source_column_retained_after_replace",
                "Output keeps a source column alongside derived split columns in a task that mentions deleting/removing/dropping split sources.",
                f"{source} retained with derived columns {derived}",
                "If the public rule says split and delete/remove the source column, remove the source from the final projection. If it says keep all columns, document that evidence.",
            )
    if "final_cols" in script_text and any(source in script_text for source, _ in risky_pairs):
        report.warnings.append(
            SemanticRiskIssue(
                code="final_projection_contains_split_source_check",
                severity="warning",
                message="Script final projection mentions a known split source; verify against public wording.",
            )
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
    occurrence_pairing = (
        ".cumcount(" in script_lower
        or "__tmp_occ" in script_lower
        or "occurrence" in script_lower
    )
    if not occurrence_pairing:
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
    if any(token in task_lower for token in ["semi-join", "semi join", "only keep keys", "deduplicate", "unique key"]):
        return
    script_lower = script_text.lower()
    suspicious = (
        re.search(r"\bdef\s+semi_join\b", script_lower) is not None
        or re.search(r"\bsemi_join\s*\(", script_lower) is not None
        or re.search(r"\.drop_duplicates\s*\([^)]*keep\s*=\s*['\"]first['\"]", script_lower, flags=re.DOTALL) is not None
        or re.search(r"\.drop_duplicates\s*\([^)]*subset\s*=", script_lower, flags=re.DOTALL) is not None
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
    leaves_one_side_unsuffixed = re.search(
        r"suffixes\s*=\s*\(\s*['\"]\s*['\"]\s*,",
        script_text,
        flags=re.IGNORECASE | re.DOTALL,
    ) is not None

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
        has_suffixed_variant = re.search(rf"{re.escape(field_l)}_[a-z0-9_]+", script_lower) is not None
        if not leaves_one_side_unsuffixed and not has_suffixed_variant:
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
    output_df: pd.DataFrame | None,
    report: SemanticRiskReport,
) -> None:
    if output_df is None:
        return
    task_lower = (task_objective or "").lower()
    if "pivot" not in task_lower or "count" not in task_lower:
        return
    count_like_cols = [
        column
        for column in output_df.columns
        if re.match(r"^(?:Year_|year_|count_|success_count|n_)", str(column))
    ]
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
