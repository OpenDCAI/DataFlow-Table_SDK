from __future__ import annotations

import csv

import hashlib

import json

import re

import ast

from dataclasses import asdict, dataclass, field

from pathlib import Path

from typing import Any

from .hygiene_memory import enabled_hygiene_memory_manifest, is_hygiene_memory_rule_enabled

@dataclass
class CodeHygieneIssue:
    code: str
    severity: str
    message: str
    evidence: str = ""
    recommendation: str = ""
    patch_applied: bool = False

@dataclass
class CodeHygieneReport:
    schema_version: str = "dataflow.sdk_code_hygiene.v1"
    valid: bool = True
    patched: bool = False
    original_sha256: str = ""
    patched_sha256: str = ""
    patched_script_path: str | None = None
    hygiene_memory: dict[str, Any] = field(default_factory=enabled_hygiene_memory_manifest)
    issues: list[CodeHygieneIssue] = field(default_factory=list)

    @property
    def unresolved_blocking_issues(self) -> list[CodeHygieneIssue]:
        return [issue for issue in self.issues if issue.severity == "error" and not issue.patch_applied]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["unresolved_blocking_issue_count"] = len(self.unresolved_blocking_issues)
        return data

    def repair_context(self) -> str:
        unresolved = self.unresolved_blocking_issues
        if not unresolved:
            return ""
        return json.dumps([asdict(issue) for issue in unresolved], ensure_ascii=False, indent=2)

def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _read_csv_header(path: Path) -> list[str]:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            return [str(col) for col in next(reader, [])]
    except Exception:
        return []

def _input_columns_by_symbol(raw_paths: list[str | Path] | None) -> dict[str, set[str]]:
    columns: dict[str, set[str]] = {}
    for path_like in raw_paths or []:
        path = Path(path_like)
        match = re.match(r"input(\d+)\.csv$", path.name, flags=re.IGNORECASE)
        if not match:
            continue
        header = set(_read_csv_header(path))
        if not header:
            continue
        idx = match.group(1)
        for symbol in (f"input{idx}", f"df{idx}", f"in{idx}"):
            columns[symbol] = header
    return columns

def _literal_string(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None

def _literal_string_list(node: ast.AST | None) -> list[str]:
    if isinstance(node, ast.List | ast.Tuple):
        values: list[str] = []
        for item in node.elts:
            value = _literal_string(item)
            if value is None:
                return []
            values.append(value)
        return values
    value = _literal_string(node)
    return [value] if value is not None else []

def _subscript_string_key(node: ast.AST) -> tuple[str, str] | None:
    if not isinstance(node, ast.Subscript):
        return None
    if not isinstance(node.value, ast.Name):
        return None
    key = _literal_string(node.slice)
    if key is None:
        return None
    return node.value.id, key

def _copy_source_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        return node.value.id
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "copy":
        return _copy_source_name(node.func.value)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"drop_duplicates", "reset_index"}:
        return _copy_source_name(node.func.value)
    return None

def _projected_name_and_columns(node: ast.AST) -> tuple[str, set[str]] | None:
    if not isinstance(node, ast.Subscript) or not isinstance(node.value, ast.Name):
        return None
    columns = set(_literal_string_list(node.slice))
    if not columns:
        return None
    return node.value.id, columns

def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None

def _merge_call_parts(node: ast.AST) -> dict[str, Any] | None:
    if not isinstance(node, ast.Call):
        return None
    left: str | None = None
    right: str | None = None
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "merge"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pd"
        and len(node.args) >= 2
        and isinstance(node.args[0], ast.Name)
    ):
        left = node.args[0].id
        if isinstance(node.args[1], ast.Name):
            right = node.args[1].id
        else:
            projected = _projected_name_and_columns(node.args[1])
            if projected:
                right = projected[0]
    elif (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "merge"
        and isinstance(node.func.value, ast.Name)
        and node.args
    ):
        left = node.func.value.id
        if isinstance(node.args[0], ast.Name):
            right = node.args[0].id
        else:
            projected = _projected_name_and_columns(node.args[0])
            if projected:
                right = projected[0]
    if not left or not right:
        return None
    suffix_values = _literal_string_list(_keyword(node, "suffixes"))
    suffixes = tuple(suffix_values[:2]) if len(suffix_values) == 2 else ("_x", "_y")
    keys = set(_literal_string_list(_keyword(node, "on")))
    left_on = _literal_string_list(_keyword(node, "left_on"))
    right_on = _literal_string_list(_keyword(node, "right_on"))
    keys.update(left_on)
    keys.update(right_on)
    projected: tuple[str, set[str]] | None = None
    if node.args:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "merge" and isinstance(node.func.value, ast.Name):
            if node.func.value.id == "pd" and len(node.args) >= 2:
                projected = _projected_name_and_columns(node.args[1])
            elif node.func.value.id != "pd":
                projected = _projected_name_and_columns(node.args[0])
    return {
        "left": left,
        "right": right,
        "right_columns": set(projected[1]) if projected else None,
        "suffixes": suffixes,
        "keys": keys,
    }

def _merge_output_columns(
    left_columns: set[str],
    right_columns: set[str],
    *,
    keys: set[str],
    suffixes: tuple[str, str],
) -> set[str]:
    output: set[str] = set()
    overlap = (left_columns & right_columns) - keys
    for column in left_columns:
        if column in keys:
            output.add(column)
        elif column in overlap:
            output.add(f"{column}{suffixes[0]}")
        else:
            output.add(column)
    for column in right_columns:
        if column in keys:
            output.add(column)
        elif column in overlap:
            output.add(f"{column}{suffixes[1]}")
        else:
            output.add(column)
    return output

def _symbol_columns_with_script_assignments(code: str, raw_paths: list[str | Path] | None) -> dict[str, set[str]]:
    columns = {name: set(values) for name, values in _input_columns_by_symbol(raw_paths).items()}
    raw_columns: dict[str, set[str]] = {}
    for path_like in raw_paths or []:
        path = Path(path_like)
        header = set(_read_csv_header(path))
        if not header:
            continue
        raw_columns[path.name] = set(header)
        raw_columns[path.stem] = set(header)
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return columns
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        target_names = [target.id for target in node.targets if isinstance(target, ast.Name)]
        input_name = _read_csv_input_name(node.value)
        if input_name and target_names:
            header = raw_columns.get(Path(input_name).name) or raw_columns.get(Path(input_name).stem)
            if header:
                for target_name in target_names:
                    columns[target_name] = set(header)
            continue
        merge = _merge_call_parts(node.value)
        if merge and target_names:
            left_cols = columns.get(merge["left"], set())
            right_cols = set(merge.get("right_columns") or columns.get(merge["right"], set()))
            if left_cols and right_cols:
                merged = _merge_output_columns(
                    left_cols,
                    right_cols,
                    keys=set(merge["keys"]),
                    suffixes=merge["suffixes"],
                )
                for target_name in target_names:
                    columns[target_name] = set(merged)
            continue
        source = _copy_source_name(node.value)
        if source and source in columns and target_names:
            for target_name in target_names:
                columns[target_name] = set(columns[source])
        for target in node.targets:
            subscript = _subscript_string_key(target)
            if subscript:
                frame, key = subscript
                columns.setdefault(frame, set()).add(key)
    return columns

def _detect_invalid_openpyxl_styles_copy_import(code: str) -> list[CodeHygieneIssue]:
    pattern = re.compile(
        r"^\s*from\s+openpyxl\.styles\s+import\s+copy(?:\s+as\s+[A-Za-z_]\w*)?\s*$",
        flags=re.MULTILINE,
    )
    match = pattern.search(code)
    if not match:
        return []
    return [
        CodeHygieneIssue(
            code="invalid_openpyxl_styles_copy_import",
            severity="error",
            message="openpyxl.styles does not export copy; import copy from the Python standard library.",
            evidence=match.group(0).strip(),
            recommendation="Use `from copy import copy` (or preserve the existing alias).",
        )
    ]


def _apply_safe_patches(code: str, issues: list[CodeHygieneIssue]) -> str:
    patched = code
    invalid_openpyxl_copy_issues = [issue for issue in issues if issue.code == "invalid_openpyxl_styles_copy_import"]
    if invalid_openpyxl_copy_issues:
        updated = re.sub(
            r"^\s*from\s+openpyxl\.styles\s+import\s+copy\s+as\s+(?P<alias>[A-Za-z_]\w*)\s*$",
            lambda match: f"from copy import copy as {match.group('alias')}",
            patched,
            flags=re.MULTILINE,
        )
        updated = re.sub(
            r"^\s*from\s+openpyxl\.styles\s+import\s+copy\s*$",
            "from copy import copy",
            updated,
            flags=re.MULTILINE,
        )
        if updated != patched:
            patched = updated
            for issue in invalid_openpyxl_copy_issues:
                issue.patch_applied = True
    ordinal_header_issues = [
        issue for issue in issues if issue.code == "workbook_excel_letters_accessed_as_ordinal_headers"
    ]
    if ordinal_header_issues:
        updated = _patch_workbook_excel_letters_accessed_as_ordinal_headers(
            patched,
            ordinal_header_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in ordinal_header_issues:
                issue.patch_applied = True
    fenced_issues = [issue for issue in issues if issue.code == "markdown_fenced_python_script"]
    if fenced_issues:
        updated = _patch_markdown_fenced_python_script(patched)
        if updated != patched:
            patched = updated
            for issue in fenced_issues:
                issue.patch_applied = True
    if any(issue.code == "literal_escaped_newlines_in_script" for issue in issues):
        patched = patched.replace("\\r\\n", "\n").replace("\\n", "\n")
        if patched.count('\\"') >= 10:
            patched = patched.replace('\\"', '"')
        for issue in issues:
            if issue.code == "literal_escaped_newlines_in_script":
                issue.patch_applied = True
    escaped_quote_issues = [issue for issue in issues if issue.code == "escaped_quote_tokens_in_script"]
    if escaped_quote_issues:
        updated = _patch_escaped_quote_tokens_in_script(patched)
        if updated != patched:
            patched = updated
            for issue in escaped_quote_issues:
                issue.patch_applied = True
    literal_case_issues = [issue for issue in issues if issue.code == "public_new_literal_case_mismatch"]
    if literal_case_issues:
        updated = _patch_public_new_literal_case(patched)
        if updated != patched:
            patched = updated
            for issue in literal_case_issues:
                issue.patch_applied = True
    interval_upper_issues = [issue for issue in issues if issue.code == "workbook_interval_lookup_skips_blank_upper_bound"]
    if interval_upper_issues:
        updated = _patch_workbook_interval_lookup_blank_upper_bound(patched)
        if updated != patched:
            patched = updated
            for issue in interval_upper_issues:
                issue.patch_applied = True
    malformed_rename_issues = [issue for issue in issues if issue.code == "malformed_rename_columns_missing_brace"]
    if malformed_rename_issues:
        updated = _patch_malformed_rename_columns_missing_brace(patched)
        if updated != patched:
            patched = updated
            for issue in malformed_rename_issues:
                issue.patch_applied = True
    malformed_concat_issues = [issue for issue in issues if issue.code == "malformed_pd_concat_list_missing_bracket"]
    if malformed_concat_issues:
        updated = _patch_malformed_pd_concat_list_missing_bracket(patched)
        if updated != patched:
            patched = updated
            for issue in malformed_concat_issues:
                issue.patch_applied = True
    malformed_merge_keyword_issues = [issue for issue in issues if issue.code == "malformed_merge_keyword_self_alias"]
    if malformed_merge_keyword_issues:
        updated = _patch_malformed_merge_keyword_self_alias(patched, malformed_merge_keyword_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in malformed_merge_keyword_issues:
                issue.patch_applied = True
    empty_path_split_issues = [issue for issue in issues if issue.code == "empty_string_path_split_or_replace"]
    if empty_path_split_issues:
        updated = _patch_empty_string_path_split_or_replace(patched)
        if updated != patched:
            patched = updated
            for issue in empty_path_split_issues:
                issue.patch_applied = True
    openpyxl_alignment_issues = [issue for issue in issues if issue.code == "openpyxl_alignment_reading_order_keyword"]
    if openpyxl_alignment_issues:
        updated = _patch_openpyxl_alignment_reading_order_keyword(patched)
        if updated != patched:
            patched = updated
            for issue in openpyxl_alignment_issues:
                issue.patch_applied = True
    forward_slash_basename_issues = [issue for issue in issues if issue.code == "forward_slash_basename_for_cli_input"]
    if forward_slash_basename_issues:
        updated = _patch_forward_slash_basename_for_cli_input(patched)
        if updated != patched or not _forward_slash_basename_for_cli_input_needs_patch(patched):
            if updated != patched:
                patched = updated
            for issue in forward_slash_basename_issues:
                issue.patch_applied = True
    workbook_assert_issues = [issue for issue in issues if issue.code == "generated_workbook_self_assertion"]
    if workbook_assert_issues:
        updated = _patch_generated_workbook_self_assertions(patched)
        if updated != patched:
            patched = updated
            for issue in workbook_assert_issues:
                issue.patch_applied = True
    argparse_nargs_issues = [issue for issue in issues if issue.code == "argparse_nargs_plus_missing_quotes"]
    if argparse_nargs_issues:
        updated = _patch_argparse_nargs_plus_missing_quotes(patched)
        if updated != patched:
            patched = updated
            for issue in argparse_nargs_issues:
                issue.patch_applied = True
    openpyxl_font_attr_issues = [issue for issue in issues if issue.code == "openpyxl_font_optional_attr_missing"]
    if openpyxl_font_attr_issues:
        updated = _patch_openpyxl_font_optional_attr_missing(patched)
        if updated != patched:
            patched = updated
            for issue in openpyxl_font_attr_issues:
                issue.patch_applied = True
    style_proxy_self_assign_issues = [issue for issue in issues if issue.code == "openpyxl_style_proxy_self_assignment"]
    if style_proxy_self_assign_issues:
        updated = _patch_openpyxl_style_proxy_self_assignment(patched)
        if updated != patched:
            patched = updated
            for issue in style_proxy_self_assign_issues:
                issue.patch_applied = True
    excel_formula_format_issues = [issue for issue in issues if issue.code == "excel_formula_format_row_brace_collision"]
    if excel_formula_format_issues:
        updated = _patch_excel_formula_format_row_brace_collision(patched)
        if updated != patched:
            patched = updated
            for issue in excel_formula_format_issues:
                issue.patch_applied = True
    merged_cell_issues = [issue for issue in issues if issue.code == "openpyxl_merged_cell_value_write"]
    if merged_cell_issues:
        updated = _patch_openpyxl_merged_cell_value_write(patched)
        if updated != patched:
            patched = updated
            for issue in merged_cell_issues:
                issue.patch_applied = True
    current_frame_none_issues = [issue for issue in issues if issue.code == "current_frame_set_none_before_later_use"]
    if current_frame_none_issues:
        updated = _patch_current_frame_set_none_before_later_use(patched, current_frame_none_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in current_frame_none_issues:
                issue.patch_applied = True
    left_retention_inner_issues = [issue for issue in issues if issue.code == "inner_merge_loses_left_rows_under_left_retention_language"]
    if left_retention_inner_issues:
        updated = _patch_payload_column_add_inner_join(patched, left_retention_inner_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in left_retention_inner_issues:
                issue.patch_applied = True
    invalid_merge_rebuild_issues = [issue for issue in issues if issue.code == "invalid_merge_placeholder_before_rebuild"]
    if invalid_merge_rebuild_issues:
        updated = _patch_invalid_merge_placeholder_before_rebuild(patched, invalid_merge_rebuild_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in invalid_merge_rebuild_issues:
                issue.patch_applied = True
    overwritten_invalid_merge_issues = [issue for issue in issues if issue.code == "overwritten_invalid_merge_before_rebuild"]
    if overwritten_invalid_merge_issues:
        updated = _patch_invalid_merge_placeholder_before_rebuild(patched, overwritten_invalid_merge_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in overwritten_invalid_merge_issues:
                issue.patch_applied = True
    missing_dot_method_issues = [issue for issue in issues if issue.code == "pandas_method_missing_dot_after_subscript"]
    if missing_dot_method_issues:
        updated = _patch_pandas_method_missing_dot_after_subscript(patched)
        if updated != patched:
            patched = updated
            for issue in missing_dot_method_issues:
                issue.patch_applied = True
    duplicate_helper_payload_issues = [issue for issue in issues if issue.code == "duplicate_helper_key_in_payload_list"]
    if duplicate_helper_payload_issues:
        updated = _patch_duplicate_helper_key_in_payload_list(patched)
        if updated != patched:
            patched = updated
            for issue in duplicate_helper_payload_issues:
                issue.patch_applied = True
    inline_payload_key_issues = [issue for issue in issues if issue.code == "inline_right_payload_excludes_merge_keys"]
    if inline_payload_key_issues:
        updated = _patch_inline_right_payload_excludes_merge_keys(patched)
        if updated != patched:
            patched = updated
            for issue in inline_payload_key_issues:
                issue.patch_applied = True
    drop_rename_issues = [issue for issue in issues if issue.code == "drop_before_rename_source_column"]
    if drop_rename_issues:
        updated = _patch_drop_before_rename_source_column(patched)
        if updated != patched:
            patched = updated
            for issue in drop_rename_issues:
                issue.patch_applied = True
    geo_seq_issues = [issue for issue in issues if issue.code == "geographic_merge_uses_ordinal_sequence_key"]
    if geo_seq_issues:
        updated = _patch_geographic_merge_uses_ordinal_sequence_key(patched)
        if updated != patched:
            patched = updated
            for issue in geo_seq_issues:
                issue.patch_applied = True
    entity_seq_issues = [issue for issue in issues if issue.code == "entity_attribute_merge_uses_ordinal_sequence_key"]
    if entity_seq_issues:
        updated = _patch_entity_attribute_merge_uses_ordinal_sequence_key(patched)
        if updated != patched:
            patched = updated
            for issue in entity_seq_issues:
                issue.patch_applied = True
    aggregation_naming_issues = [issue for issue in issues if issue.code == "aggregation_output_columns_missing_stat_suffix"]
    if aggregation_naming_issues:
        updated = _patch_aggregation_output_columns_missing_stat_suffix(patched, aggregation_naming_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in aggregation_naming_issues:
                issue.patch_applied = True
    pivot_whitelist_issues = [issue for issue in issues if issue.code == "pivot_columns_whitelisted_before_sort_all_categories"]
    if pivot_whitelist_issues:
        updated = _patch_pivot_columns_whitelisted_before_sort_all_categories(patched)
        if updated != patched:
            patched = updated
            for issue in pivot_whitelist_issues:
                issue.patch_applied = True
    total_cost_rounding_issues = [issue for issue in issues if issue.code == "unrequested_total_cost_rounding"]
    if total_cost_rounding_issues:
        updated = _patch_unrequested_total_cost_rounding(patched)
        if updated != patched:
            patched = updated
            for issue in total_cost_rounding_issues:
                issue.patch_applied = True
    latlong_swap_issues = [issue for issue in issues if issue.code == "latlong_swap_reorders_columns_without_swapping_values"]
    if latlong_swap_issues:
        updated = _patch_latlong_swap_reorders_columns_without_swapping_values(patched)
        if updated != patched:
            patched = updated
            for issue in latlong_swap_issues:
                issue.patch_applied = True
    replacements = {
        'r"\\\\D"': 'r"\\D"',
        "r'\\\\D'": "r'\\D'",
        'r"\\\\d': 'r"\\d',
        "r'\\\\d": "r'\\d",
        'r"\\\\s': 'r"\\s',
        "r'\\\\s": "r'\\s",
        'r"\\\\w': 'r"\\w',
        "r'\\\\w": "r'\\w",
        'r"\\\\.': 'r"\\.',
        "r'\\\\.": "r'\\.",
    }
    for before, after in replacements.items():
        if before in patched:
            patched = patched.replace(before, after)
            for issue in issues:
                if issue.code == "escaped_regex_token_in_raw_string":
                    issue.patch_applied = True
    if any(issue.code == "escaped_regex_token_in_raw_string" for issue in issues):
        def _patch_raw_regex(match: re.Match[str]) -> str:
            prefix = match.group(1)
            quote = match.group(2)
            body = match.group(3)
            fixed = re.sub(r"\\\\([DdWwSs.])", r"\\\1", body)
            return f"{prefix}{quote}{fixed}{quote}"

        updated = re.sub(r"""([rR])(['"])([^'"\n]*?\\\\[DdWwSs.][^'"\n]*?)\2""", _patch_raw_regex, patched)
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "escaped_regex_token_in_raw_string":
                    issue.patch_applied = True
    if any(issue.code == "unrequested_stable_sort_kind" for issue in issues):
        updated = re.sub(
            r",\s*kind\s*=\s*['\"](?:mergesort|stable)['\"]",
            "",
            patched,
            flags=re.IGNORECASE,
        )
        updated = re.sub(
            r"kind\s*=\s*['\"](?:mergesort|stable)['\"]\s*,\s*",
            "",
            updated,
            flags=re.IGNORECASE,
        )
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "unrequested_stable_sort_kind":
                    issue.patch_applied = True
    leading_stable_sort_issues = [issue for issue in issues if issue.code == "leading_stable_sort_before_preserved_prior_sort"]
    if leading_stable_sort_issues:
        updated = _patch_leading_stable_sort_before_preserved_prior_sort(patched)
        if updated != patched:
            patched = updated
            for issue in leading_stable_sort_issues:
                issue.patch_applied = True
    requested_stable_sort_issues = [issue for issue in issues if issue.code == "missing_stable_sort_for_preserved_prior_sort"]
    if requested_stable_sort_issues:
        updated = _patch_missing_stable_sort_for_preserved_prior_sort(patched)
        if updated != patched:
            patched = updated
            for issue in requested_stable_sort_issues:
                issue.patch_applied = True
    sequential_sort_issues = [issue for issue in issues if issue.code == "preserved_sequential_sort_keys_reversed"]
    if sequential_sort_issues:
        updated = _patch_preserved_sequential_sort_keys_reversed(patched, sequential_sort_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in sequential_sort_issues:
                issue.patch_applied = True
    count_pivot_fill_issues = [issue for issue in issues if issue.code == "count_pivot_missing_zero_fill"]
    if count_pivot_fill_issues:
        updated = _patch_count_pivot_missing_zero_fill(patched, count_pivot_fill_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in count_pivot_fill_issues:
                issue.patch_applied = True
    if any(issue.code == "unrequested_acquired_spelling_normalization" for issue in issues):
        updated = re.sub(
            r"\s*\|\s*\([^)]*==\s*['\"]acquired['\"]\)",
            "",
            patched,
            flags=re.IGNORECASE,
        )
        updated = re.sub(
            r"\s*\|\s*\w+\.str\.contains\(\s*['\"]acquired['\"]\s*,\s*na\s*=\s*False\s*\)",
            "",
            updated,
            flags=re.IGNORECASE,
        )
        updated = re.sub(
            r"\s+or\s+['\"]acquired['\"]\s+in\s+\w+",
            "",
            updated,
            flags=re.IGNORECASE,
        )
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "unrequested_acquired_spelling_normalization":
                    issue.patch_applied = True
    if any(issue.code == "literal_mapping_helper_strips_unmatched_values" for issue in issues):
        updated = _patch_literal_mapping_helper_strips_unmatched_values(patched)
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "literal_mapping_helper_strips_unmatched_values":
                    issue.patch_applied = True
    if any(issue.code == "unrequested_population_zscore_ddof" for issue in issues):
        updated = re.sub(
            r"\.std\s*\((?P<body>[^)]*?)ddof\s*=\s*0(?P<rest>[^)]*?)\)",
            lambda match: f".std({match.group('body')}ddof=1{match.group('rest')})",
            patched,
            flags=re.IGNORECASE,
        )
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "unrequested_population_zscore_ddof":
                    issue.patch_applied = True
    pivot_axis_issues = [issue for issue in issues if issue.code == "pivot_index_name_dropped_before_downstream_key_use"]
    if pivot_axis_issues:
        updated = _patch_pivot_index_name_dropped_before_downstream_key_use(patched)
        if updated != patched:
            patched = updated
            for issue in pivot_axis_issues:
                issue.patch_applied = True
    groupby_first_issues = [issue for issue in issues if issue.code == "groupby_first_representative_for_required_output_key"]
    if groupby_first_issues:
        updated = _patch_groupby_first_representative_for_required_output_key(patched, groupby_first_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in groupby_first_issues:
                issue.patch_applied = True
    threshold_assert_issues = [issue for issue in issues if issue.code == "overstrict_missing_threshold_lookup_assertion"]
    if threshold_assert_issues:
        updated = _patch_overstrict_missing_threshold_lookup_assertion(patched)
        if updated != patched:
            patched = updated
            for issue in threshold_assert_issues:
                issue.patch_applied = True
    if any(issue.code == "nonpositive_anomaly_mean_includes_anomalies" for issue in issues):
        updated = _patch_nonpositive_anomaly_mean(patched)
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "nonpositive_anomaly_mean_includes_anomalies":
                    issue.patch_applied = True
    if any(issue.code == "outlier_replacement_stat_includes_anomalies" for issue in issues):
        updated = _patch_outlier_stat_reference_population(patched)
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "outlier_replacement_stat_includes_anomalies":
                    issue.patch_applied = True
    if any(issue.code == "dataframe_split_result_unpacked_as_series" for issue in issues):
        updated = _patch_dataframe_split_unpack(patched)
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "dataframe_split_result_unpacked_as_series":
                    issue.patch_applied = True
    split_padding_issues = [issue for issue in issues if issue.code == "split_expand_second_column_without_padding"]
    if split_padding_issues:
        updated = _patch_split_expand_second_column_padding(patched)
        if updated != patched:
            patched = updated
            for issue in split_padding_issues:
                issue.patch_applied = True
    name_split_order_issues = [issue for issue in issues if issue.code == "last_first_name_split_order_reversed"]
    if name_split_order_issues:
        updated = _patch_last_first_name_split_order(patched)
        if updated != patched:
            patched = updated
            for issue in name_split_order_issues:
                issue.patch_applied = True
    stale_transform_issues = [issue for issue in issues if issue.code == "cross_dataframe_groupby_transform_assignment"]
    if stale_transform_issues:
        updated = _patch_cross_dataframe_groupby_transform_assignment(patched)
        if updated != patched:
            patched = updated
            for issue in stale_transform_issues:
                issue.patch_applied = True
    payload_projection_issues = [issue for issue in issues if issue.code == "left_payload_merge_without_right_projection"]
    if payload_projection_issues:
        updated = _patch_left_payload_merge_projection(patched, payload_projection_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in payload_projection_issues:
                issue.patch_applied = True
    named_payload_projection_issues = [
        issue for issue in issues if issue.code == "named_payload_join_uses_whole_right_frame"
    ]
    if named_payload_projection_issues:
        updated = _patch_named_payload_join_projection(patched, named_payload_projection_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in named_payload_projection_issues:
                issue.patch_applied = True
    named_payload_left_projection_issues = [
        issue for issue in issues if issue.code == "named_payload_join_reads_payload_from_left_projection"
    ]
    if named_payload_left_projection_issues:
        updated = _patch_named_payload_join_reads_payload_from_left_projection(
            patched,
            named_payload_left_projection_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in named_payload_left_projection_issues:
                issue.patch_applied = True
    paired_default_mask_issues = [
        issue for issue in issues if issue.code == "paired_default_fields_use_separate_missing_masks"
    ]
    if paired_default_mask_issues:
        updated = _patch_paired_default_fields_atomic_masks(patched, paired_default_mask_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in paired_default_mask_issues:
                issue.patch_applied = True
    vector_rounding_issues = [
        issue for issue in issues if issue.code == "vector_transform_uses_scalar_apply_rounding"
    ]
    if vector_rounding_issues:
        updated = _patch_vector_transform_series_rounding(patched, vector_rounding_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in vector_rounding_issues:
                issue.patch_applied = True
    literal_empty_issues = [
        issue for issue in issues if issue.code == "literal_empty_string_rule_conflates_missing_values"
    ]
    if literal_empty_issues:
        updated = _patch_literal_empty_string_fillna_conflation(patched, literal_empty_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in literal_empty_issues:
                issue.patch_applied = True
    formatted_concat_issues = [
        issue for issue in issues if issue.code == "formatted_series_concat_emits_missing_literals"
    ]
    if formatted_concat_issues:
        updated = _patch_formatted_series_concat_missing_literals(patched, formatted_concat_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in formatted_concat_issues:
                issue.patch_applied = True
    fixed_decimal_issues = [
        issue for issue in issues if issue.code == "fixed_decimal_string_uses_double_rounding"
    ]
    if fixed_decimal_issues:
        updated = _patch_fixed_decimal_string_double_rounding(patched, fixed_decimal_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in fixed_decimal_issues:
                issue.patch_applied = True
    if any(issue.code == "deprecated_to_datetime_infer_datetime_format" for issue in issues):
        updated = re.sub(
            r",\s*infer_datetime_format\s*=\s*(?:True|False)",
            "",
            patched,
        )
        updated = re.sub(
            r"infer_datetime_format\s*=\s*(?:True|False)\s*,\s*",
            "",
            updated,
        )
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "deprecated_to_datetime_infer_datetime_format":
                    issue.patch_applied = True
    percent_strip_issues = [issue for issue in issues if issue.code == "unrequested_percent_strip_before_non_numeric_zero"]
    if percent_strip_issues:
        updated = _patch_unrequested_percent_strip_before_non_numeric_zero(patched)
        if updated != patched:
            patched = updated
            for issue in percent_strip_issues:
                issue.patch_applied = True
    groupby_sort_false_issues = [issue for issue in issues if issue.code == "unrequested_groupby_sort_false_for_public_pivot_summary"]
    if groupby_sort_false_issues:
        updated = _patch_unrequested_groupby_sort_false_for_public_pivot_summary(patched)
        if updated != patched:
            patched = updated
            for issue in groupby_sort_false_issues:
                issue.patch_applied = True
    string_where_issues = [issue for issue in issues if issue.code == "string_array_where_with_mapped_nonstring_fill"]
    if string_where_issues:
        updated = _patch_string_array_where_with_mapped_nonstring_fill(patched)
        if updated != patched:
            patched = updated
            for issue in string_where_issues:
                issue.patch_applied = True
    categorical_groupby_issues = [
        issue for issue in issues if issue.code == "categorical_groupby_includes_unobserved_combinations"
    ]
    if categorical_groupby_issues:
        updated = _patch_categorical_groupby_observed_true(patched, categorical_groupby_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in categorical_groupby_issues:
                issue.patch_applied = True
    append_groupby_payload_issues = [
        issue for issue in issues if issue.code == "append_groupby_agg_drops_payload_columns"
    ]
    if append_groupby_payload_issues:
        updated = _patch_append_groupby_agg_drops_payload_columns(
            patched,
            append_groupby_payload_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in append_groupby_payload_issues:
                issue.patch_applied = True
    concat_readd_issues = [issue for issue in issues if issue.code == "concat_readds_existing_columns"]
    if concat_readd_issues:
        updated = _patch_concat_readds_existing_columns(patched)
        if updated != patched:
            patched = updated
            for issue in concat_readd_issues:
                issue.patch_applied = True
    anchor_payload_issues = [issue for issue in issues if issue.code == "later_anchor_missing_earlier_source_columns"]
    if anchor_payload_issues:
        updated = _patch_later_anchor_missing_earlier_source_columns(
            patched,
            anchor_payload_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in anchor_payload_issues:
                issue.patch_applied = True
    masked_float_assignment_issues = [
        issue for issue in issues if issue.code == "masked_float_assignment_requires_dtype_upcast"
    ]
    if masked_float_assignment_issues:
        updated = _patch_masked_float_assignment_dtype_upcast(
            patched,
            masked_float_assignment_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in masked_float_assignment_issues:
                issue.patch_applied = True
    reversed_source_merge_issues = [issue for issue in issues if issue.code == "reversed_public_source_merge_order"]
    if reversed_source_merge_issues:
        updated = _patch_reversed_public_source_merge_order(
            patched,
            reversed_source_merge_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in reversed_source_merge_issues:
                issue.patch_applied = True
    mapping_helper_leak_issues = [issue for issue in issues if issue.code == "mapping_merge_helper_column_leak"]
    if mapping_helper_leak_issues:
        updated = _patch_mapping_merge_helper_column_leak(
            patched,
            mapping_helper_leak_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in mapping_helper_leak_issues:
                issue.patch_applied = True
    duplicate_payload_merge_issues = [
        issue for issue in issues if issue.code == "nonunique_duplicate_payload_merge_row_explosion"
    ]
    if duplicate_payload_merge_issues:
        updated = _patch_nonunique_duplicate_payload_merge(
            patched,
            duplicate_payload_merge_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in duplicate_payload_merge_issues:
                issue.patch_applied = True
    unknown_fill_issues = [issue for issue in issues if issue.code == "categorical_unknown_missing_values_not_filled"]
    if unknown_fill_issues:
        updated = _patch_categorical_unknown_fillna(
            patched,
            unknown_fill_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in unknown_fill_issues:
                issue.patch_applied = True
    rank_sort_issues = [issue for issue in issues if issue.code == "custom_rank_sort_ascending_for_descending_task"]
    if rank_sort_issues:
        updated = _patch_custom_rank_sort_direction(patched)
        if updated != patched:
            patched = updated
            for issue in rank_sort_issues:
                issue.patch_applied = True
    concat_guard_issues = [issue for issue in issues if issue.code == "concat_without_unique_columns_guard"]
    if concat_guard_issues:
        updated = _patch_concat_unique_columns_guard(patched)
        if updated != patched:
            patched = updated
            for issue in concat_guard_issues:
                issue.patch_applied = True
    overlap_merge_issues = [issue for issue in issues if issue.code == "raw_input_merge_without_overlap_projection"]
    if overlap_merge_issues:
        updated = _patch_raw_input_overlap_merge(patched, overlap_merge_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in overlap_merge_issues:
                issue.patch_applied = True
    payload_add_join_issues = [issue for issue in issues if issue.code == "payload_column_add_inner_join_drops_current_rows"]
    if payload_add_join_issues:
        updated = _patch_payload_column_add_inner_join(patched, payload_add_join_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in payload_add_join_issues:
                issue.patch_applied = True
    right_payload_key_issues = [issue for issue in issues if issue.code == "merge_on_includes_right_payload_key_missing_from_left"]
    if right_payload_key_issues:
        updated = _patch_merge_on_right_payload_key(patched, right_payload_key_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in right_payload_key_issues:
                issue.patch_applied = True
    left_key_missing_right_issues = [
        issue for issue in issues if issue.code == "mapping_merge_on_left_key_missing_from_right"
    ]
    if left_key_missing_right_issues:
        updated = _patch_mapping_merge_on_left_key_missing_from_right(
            patched,
            left_key_missing_right_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in left_key_missing_right_issues:
                issue.patch_applied = True
    composite_match_issues = [issue for issue in issues if issue.code == "public_composite_entity_match_single_key_merge"]
    if composite_match_issues:
        updated = _patch_public_composite_entity_match_single_key(patched, composite_match_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in composite_match_issues:
                issue.patch_applied = True
    entity_inner_issues = [issue for issue in issues if issue.code == "public_entity_match_written_as_left_join"]
    if entity_inner_issues:
        updated = _patch_public_entity_match_left_join(patched, entity_inner_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in entity_inner_issues:
                issue.patch_applied = True
    append_group_key_issues = [
        issue for issue in issues if issue.code == "append_rows_missing_derived_group_key"
    ]
    if append_group_key_issues:
        updated = _patch_append_rows_missing_derived_group_key(patched)
        if updated != patched:
            patched = updated
            for issue in append_group_key_issues:
                issue.patch_applied = True
    groupby_count_sort_issues = [
        issue for issue in issues if issue.code == "groupby_count_drops_later_sort_columns"
    ]
    if groupby_count_sort_issues:
        updated = _patch_groupby_count_drops_later_sort_columns(patched, groupby_count_sort_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in groupby_count_sort_issues:
                issue.patch_applied = True
    groupby_transform_count_issues = [
        issue for issue in issues if issue.code == "groupby_transform_count_keeps_detail_rows"
    ]
    if groupby_transform_count_issues:
        updated = _patch_groupby_transform_count_keeps_detail_rows(
            patched,
            groupby_transform_count_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in groupby_transform_count_issues:
                issue.patch_applied = True
    split_numeric_issues = [issue for issue in issues if issue.code == "split_identifier_numeric_cast_before_sort"]
    if split_numeric_issues:
        updated = _patch_split_identifier_numeric_cast(patched, split_numeric_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in split_numeric_issues:
                issue.patch_applied = True
    payload_key_issues = [issue for issue in issues if issue.code == "right_payload_alias_drops_later_merge_key"]
    if payload_key_issues:
        updated = _patch_right_payload_alias_drop_keys(patched, payload_key_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in payload_key_issues:
                issue.patch_applied = True
    suffix_reference_issues = [issue for issue in issues if issue.code == "merge_suffix_reference_on_unsuffixed_column"]
    if suffix_reference_issues:
        updated = _patch_merge_suffix_references(patched, suffix_reference_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in suffix_reference_issues:
                issue.patch_applied = True
    default_suffix_issues = [issue for issue in issues if issue.code == "merge_overlap_base_reference_after_suffixing"]
    if default_suffix_issues:
        updated = _patch_merge_overlap_base_references(patched, default_suffix_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in default_suffix_issues:
                issue.patch_applied = True
    later_key_issues = [issue for issue in issues if issue.code == "merge_overlap_payload_used_as_unsuffixed_later_key"]
    if later_key_issues:
        updated = _patch_merge_overlap_payload_used_as_unsuffixed_later_key(patched, later_key_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in later_key_issues:
                issue.patch_applied = True
    multi_metric_pivot_issues = [
        issue for issue in issues if issue.code == "multi_metric_groupby_pivot_drops_non_pivot_metrics"
    ]
    if multi_metric_pivot_issues:
        updated = _patch_multi_metric_groupby_pivot_drops_non_pivot_metrics(
            patched,
            multi_metric_pivot_issues[0].evidence,
        )
        if updated != patched:
            patched = updated
            for issue in multi_metric_pivot_issues:
                issue.patch_applied = True
    pivot_column_order_issues = [issue for issue in issues if issue.code == "pivot_alphabetical_sort_moves_row_index"]
    if pivot_column_order_issues:
        updated = _patch_pivot_alphabetical_sort_moves_row_index(patched, pivot_column_order_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in pivot_column_order_issues:
                issue.patch_applied = True
    pivot_filter_issues = [issue for issue in issues if issue.code == "unrequested_pivot_axis_whitelist_filter"]
    if pivot_filter_issues:
        updated = _patch_unrequested_pivot_axis_whitelist_filter(patched, pivot_filter_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in pivot_filter_issues:
                issue.patch_applied = True
    split_projection_issues = [issue for issue in issues if issue.code == "split_replacement_final_projection_order"]
    if split_projection_issues:
        updated = _patch_split_replacement_final_projection_order(patched, split_projection_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in split_projection_issues:
                issue.patch_applied = True
    categorical_upper_bound_issues = [issue for issue in issues if issue.code == "categorical_range_upper_bound_excluded"]
    if categorical_upper_bound_issues:
        updated = _patch_categorical_range_upper_bound_excluded(patched, categorical_upper_bound_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in categorical_upper_bound_issues:
                issue.patch_applied = True
    categorical_pd_cut_issues = [issue for issue in issues if issue.code == "categorical_partition_pd_cut_mixed_closure"]
    if categorical_pd_cut_issues:
        updated = _patch_categorical_partition_pd_cut_mixed_closure(patched, categorical_pd_cut_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in categorical_pd_cut_issues:
                issue.patch_applied = True
    strict_mapping_issues = [issue for issue in issues if issue.code == "strict_mapping_transform_should_not_passthrough"]
    if strict_mapping_issues:
        updated = _patch_strict_mapping_transform_passthrough(patched)
        if updated != patched:
            patched = updated
            for issue in strict_mapping_issues:
                issue.patch_applied = True
    mapping_payload_join_issues = [issue for issue in issues if issue.code == "mapping_payload_join_uses_source_key_after_transform"]
    if mapping_payload_join_issues:
        updated = _patch_mapping_payload_join_uses_source_key(patched, mapping_payload_join_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in mapping_payload_join_issues:
                issue.patch_applied = True
    column_swap_issues = [issue for issue in issues if issue.code == "column_position_swap_reorders_columns_only"]
    if column_swap_issues:
        updated = _patch_column_position_swap_reorders_columns_only(patched)
        if updated != patched:
            patched = updated
            for issue in column_swap_issues:
                issue.patch_applied = True
    ordinal_swap_issues = [issue for issue in issues if issue.code == "public_ordinal_column_swap_used_as_zero_based"]
    if ordinal_swap_issues:
        updated = _patch_zero_based_public_ordinal_column_swap(patched, ordinal_swap_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in ordinal_swap_issues:
                issue.patch_applied = True
    overstrict_self_check_issues = [issue for issue in issues if issue.code == "overstrict_entity_preserving_row_count_assertion"]
    if overstrict_self_check_issues:
        updated = _patch_overstrict_entity_preserving_row_count_assertion(patched)
        if updated != patched:
            patched = updated
            for issue in overstrict_self_check_issues:
                issue.patch_applied = True
    left_join_dedup_issues = [issue for issue in issues if issue.code == "left_join_right_dedup_without_public_contract"]
    if left_join_dedup_issues:
        updated = _patch_left_join_right_dedup_without_public_contract(patched)
        if updated != patched:
            patched = updated
            for issue in left_join_dedup_issues:
                issue.patch_applied = True
    sort_self_check_issues = [issue for issue in issues if issue.code == "pandas_index_aligned_sort_self_check"]
    if sort_self_check_issues:
        updated = _patch_pandas_index_aligned_sort_self_check(patched)
        if updated != patched:
            patched = updated
            for issue in sort_self_check_issues:
                issue.patch_applied = True
    missing_final_sort_issues = [issue for issue in issues if issue.code == "missing_sort_before_monotonic_assertion"]
    if missing_final_sort_issues:
        updated = _patch_missing_sort_before_monotonic_assertion(patched)
        if updated != patched:
            patched = updated
            for issue in missing_final_sort_issues:
                issue.patch_applied = True
    sequential_sort_issues = [
        issue
        for issue in issues
        if issue.code
        in {
            "priority_preserving_sequential_sort_reversed",
            "priority_preserving_sequential_sort_collapsed",
        }
    ]
    if sequential_sort_issues:
        updated = _patch_priority_preserving_sequential_sort(patched)
        if updated != patched:
            patched = updated
            for issue in sequential_sort_issues:
                issue.patch_applied = True
    missing_isin_paren_issues = [issue for issue in issues if issue.code == "missing_isin_filter_parenthesis"]
    if missing_isin_paren_issues:
        updated = _patch_missing_isin_filter_parenthesis(patched)
        if updated != patched:
            patched = updated
            for issue in missing_isin_paren_issues:
                issue.patch_applied = True
    chained_fillna_issues = [issue for issue in issues if issue.code == "pandas_chained_fillna_inplace"]
    if chained_fillna_issues:
        updated = _patch_pandas_chained_fillna_inplace(patched)
        if updated != patched:
            patched = updated
            for issue in chained_fillna_issues:
                issue.patch_applied = True
    return patched

def _patch_dataframe_split_unpack(code: str) -> str:
    split_dataframe_helpers = _split_dataframe_returning_helpers(code)
    pattern = re.compile(
        r"^(?P<indent>\s*)(?P<left>[A-Za-z_]\w*)\s*,\s*(?P<right>[A-Za-z_]\w*)\s*=\s*"
        r"(?P<call>(?P<func>\w*split\w*)\([^\n]*\)|[^\n]*\.str\.split\([^\n]*expand\s*=\s*True[^\n]*\))\s*$",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        func = match.group("func")
        call = match.group("call")
        if ".str.split" not in call and func not in split_dataframe_helpers:
            return match.group(0)
        indent = match.group("indent")
        left = match.group("left")
        right = match.group("right")
        temp = f"_{left}_{right}_parts"
        return "\n".join(
            [
                f"{indent}{temp} = {call}",
                f"{indent}{left} = {temp}.iloc[:, 0]",
                f"{indent}{right} = {temp}.iloc[:, 1]",
            ]
        )

    return pattern.sub(_replace, code)

def _patch_concat_readds_existing_columns(code: str) -> str:
    pattern = re.compile(
        r"\b(?P<base>[A-Za-z_]\w*)\.drop\(\s*columns\s*=\s*\[(?P<drop>[^\]]*)\]\s*\)"
        r"(?P<between>[\s\S]{0,800}?)"
        r"\b(?P=base)\s*\[\s*\[(?P<select>[^\]]+)\]\s*\]",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        window_start = max(0, match.start() - 200)
        window = code[window_start : min(len(code), match.end() + 200)]
        if "pd.concat" not in window:
            return match.group(0)
        drop_cols = _quoted_strings(match.group("drop"))
        selected_cols = _quoted_strings(match.group("select"))
        additions = [col for col in selected_cols if col not in set(drop_cols)]
        if not additions:
            return match.group(0)
        combined = drop_cols + additions
        quote = "'"
        drop_text = ", ".join(f"{quote}{col}{quote}" for col in combined)
        base = match.group("base")
        return f"{base}.drop(columns=[{drop_text}]){match.group('between')}{base}[[{match.group('select')}]]"

    return pattern.sub(_replace, code)

def _patch_later_anchor_missing_earlier_source_columns(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    insertions = payload.get("insertions")
    if not isinstance(insertions, list) or not insertions:
        return code
    lines = code.splitlines(keepends=True)
    for item in sorted(insertions, key=lambda row: int(row.get("insert_after_line", 0)), reverse=True):
        try:
            line_no = int(item.get("insert_after_line", 0))
        except Exception:
            continue
        if line_no <= 0 or line_no > len(lines):
            continue
        anchor = str(item.get("anchor") or "")
        source = str(item.get("source") or "")
        keys = [str(value) for value in item.get("keys", []) if str(value)]
        if not anchor or not source or len(keys) < 2:
            continue
        helper = f"_sdk_{anchor}_{source}_payload"
        key_expr = "[" + ", ".join(repr(key) for key in keys) + "]"
        indent = re.match(r"^(\s*)", lines[line_no - 1]).group(1)  # type: ignore[union-attr]
        block = [
            f"{indent}# SDK hygiene: preserve earlier public-source columns referenced by later rules.\n",
            f"{indent}_sdk_{anchor}_{source}_keys = {key_expr}\n",
            f"{indent}if set(_sdk_{anchor}_{source}_keys).issubset({source}.columns) and set(_sdk_{anchor}_{source}_keys).issubset({anchor}.columns):\n",
            f"{indent}    _sdk_{anchor}_{source}_anchor_cols = list({anchor}.columns)\n",
            f"{indent}    {helper} = [c for c in {source}.columns if c in _sdk_{anchor}_{source}_keys or c not in {anchor}.columns]\n",
            f"{indent}    {anchor} = {anchor}.merge({source}[{helper}], on=_sdk_{anchor}_{source}_keys, how='left', validate='many_to_one')\n",
            f"{indent}    _sdk_{anchor}_{source}_order = [c for c in {helper} if c in {anchor}.columns] + [c for c in _sdk_{anchor}_{source}_anchor_cols if c in {anchor}.columns and c not in {helper}]\n",
            f"{indent}    {anchor} = {anchor}[_sdk_{anchor}_{source}_order + [c for c in {anchor}.columns if c not in _sdk_{anchor}_{source}_order]]\n",
        ]
        existing_window = "".join(lines[max(0, line_no - 3) : min(len(lines), line_no + 8)])
        if f"_sdk_{anchor}_{source}_keys" in existing_window:
            continue
        lines[line_no:line_no] = block
    return "".join(lines)

def _patch_masked_float_assignment_dtype_upcast(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    assignments = payload.get("assignments")
    if not isinstance(assignments, list) or not assignments:
        return code
    inserted: set[tuple[str, str]] = set()
    patched = code
    for item in assignments:
        frame = str(item.get("frame") or "")
        column = str(item.get("column") or "")
        if not frame or not column:
            continue
        key = (frame, column)
        if key in inserted:
            continue
        target_pattern = re.compile(
            rf"^(?P<indent>[ \t]*){re.escape(frame)}\.loc\[[^=\n]+,\s*"
            rf"['\"]{re.escape(column)}['\"]\s*\]\s*=\s*(?P<expr>.+)$",
            flags=re.MULTILINE,
        )

        def _replace(match: re.Match[str]) -> str:
            prefix = patched[: match.start()]
            recent_lines = prefix.splitlines()[-5:]
            existing_window = "\n".join(recent_lines)
            cast_pattern = re.compile(
                rf"{re.escape(frame)}\s*\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*="
                rf"\s*pd\.to_numeric\(\s*{re.escape(frame)}\s*\[\s*['\"]{re.escape(column)}['\"]",
                flags=re.DOTALL,
            )
            if cast_pattern.search(existing_window):
                return match.group(0)
            indent = match.group("indent")
            block = (
                f"{indent}# SDK hygiene: upcast numeric column before masked float assignment.\n"
                f"{indent}{frame}[{column!r}] = pd.to_numeric({frame}[{column!r}], errors='coerce').astype('float64')\n"
            )
            return block + match.group(0)

        updated = target_pattern.sub(_replace, patched)
        if updated != patched:
            patched = updated
            inserted.add(key)
    return patched

def _patch_reversed_public_source_merge_order(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    merges = payload.get("merges")
    if not isinstance(merges, list) or not merges:
        return code
    patched = code
    for item in merges:
        target = str(item.get("target") or "")
        left = str(item.get("left") or "")
        right = str(item.get("right") or "")
        left_columns = [str(value) for value in item.get("left_columns", []) if str(value)]
        right_columns = [str(value) for value in item.get("right_columns", []) if str(value)]
        if not target or not left or not right or not left_columns or not right_columns:
            continue
        pattern = re.compile(
            rf"^(?P<indent>[ \t]*){re.escape(target)}\s*=\s*{re.escape(left)}\.merge\(\s*"
            rf"{re.escape(right)}\b(?P<tail>[^\n]*)\)\s*$",
            flags=re.MULTILINE,
        )

        def _replace(match: re.Match[str]) -> str:
            line = match.group(0)
            following = patched[match.end() : match.end() + 500]
            marker = f"_sdk_{target}_{left}_{right}_right_cols"
            if marker in following:
                return line
            indent = match.group("indent")
            right_expr = "[" + ", ".join(repr(col) for col in right_columns) + "]"
            left_expr = "[" + ", ".join(repr(col) for col in left_columns) + "]"
            block = (
                f"{indent}_sdk_{target}_{left}_{right}_right_cols = {right_expr}\n"
                f"{indent}_sdk_{target}_{left}_{right}_left_cols = {left_expr}\n"
                f"{indent}_sdk_{target}_{left}_{right}_order = [c for c in _sdk_{target}_{left}_{right}_right_cols if c in {target}.columns] + "
                f"[c for c in _sdk_{target}_{left}_{right}_left_cols if c in {target}.columns and c not in _sdk_{target}_{left}_{right}_right_cols]\n"
                f"{indent}{target} = {target}[_sdk_{target}_{left}_{right}_order + [c for c in {target}.columns if c not in _sdk_{target}_{left}_{right}_order]]"
            )
            return line + "\n" + block

        patched = pattern.sub(_replace, patched, count=1)
    return patched

def _patch_mapping_merge_helper_column_leak(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    merges = payload.get("merges")
    if not isinstance(merges, list) or not merges:
        return code
    patched = code
    for item in merges:
        target = str(item.get("target") or "")
        right_on = [str(value) for value in item.get("right_on", []) if str(value)]
        if not target or not right_on:
            continue
        right_expr = "[" + ", ".join(repr(col) for col in right_on) + "]"
        if len(right_on) == 1:
            right_on_pattern = rf"right_on\s*=\s*['\"]{re.escape(right_on[0])}['\"]"
        else:
            right_on_pattern = r"right_on\s*=\s*\[[^\]]+\]"
        pattern = re.compile(
            rf"^(?P<indent>[ \t]*){re.escape(target)}\s*=\s*{re.escape(target)}\.merge\([^\n]*"
            rf"{right_on_pattern}(?P<tail>[^\n]*)\)\s*$",
            flags=re.MULTILINE,
        )

        def _replace(match: re.Match[str]) -> str:
            line = match.group(0)
            following = patched[match.end() : match.end() + 2000]
            drop_line = f"{target} = {target}.drop(columns={right_expr}, errors='ignore')"
            existing_drop = any(
                re.search(
                    rf"{re.escape(target)}(?:\s*=\s*{re.escape(target)})?\.drop\(\s*columns\s*=\s*"
                    rf"(?:\[[^\]]*['\"]{re.escape(column)}['\"][^\]]*\]|['\"]{re.escape(column)}['\"])",
                    following,
                )
                for column in right_on
            )
            if drop_line in following or existing_drop:
                return line
            indent = match.group("indent")
            return line + "\n" + f"{indent}{drop_line}"

        patched = pattern.sub(_replace, patched, count=1)
    return patched

def _patch_nonunique_duplicate_payload_merge(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    merges = payload.get("merges")
    if not isinstance(merges, list) or not merges:
        return code
    patched = code
    for item in merges:
        target = str(item.get("target") or "")
        right = str(item.get("right") or "")
        if not target or not right:
            continue
        pattern = re.compile(
            rf"^(?P<indent>[ \t]*){re.escape(target)}\s*=\s*{re.escape(target)}\.merge\(\s*"
            rf"{re.escape(right)}\s*\[\s*\[[^\]]+\]\s*\](?P<tail>[^\n]*)\)\s*$",
            flags=re.MULTILINE,
        )

        def _replace(match: re.Match[str]) -> str:
            line = match.group(0)
            if "SDK hygiene: skipped non-unique duplicate-payload merge" in line:
                return line
            indent = match.group("indent")
            return (
                f"{indent}# SDK hygiene: skipped non-unique duplicate-payload merge to avoid row expansion.\n"
                f"{indent}# {line.strip()}"
            )

        patched = pattern.sub(_replace, patched, count=1)
    return patched
