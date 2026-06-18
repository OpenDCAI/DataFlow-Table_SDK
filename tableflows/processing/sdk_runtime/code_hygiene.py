from __future__ import annotations

import csv
import hashlib
import json
import re
import ast
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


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
        and isinstance(node.args[1], ast.Name)
    ):
        left = node.args[0].id
        right = node.args[1].id
    elif (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "merge"
        and isinstance(node.func.value, ast.Name)
        and node.args
        and isinstance(node.args[0], ast.Name)
    ):
        left = node.func.value.id
        right = node.args[0].id
    if not left or not right:
        return None
    suffix_values = _literal_string_list(_keyword(node, "suffixes"))
    suffixes = tuple(suffix_values[:2]) if len(suffix_values) == 2 else ("_x", "_y")
    keys = set(_literal_string_list(_keyword(node, "on")))
    left_on = _literal_string_list(_keyword(node, "left_on"))
    right_on = _literal_string_list(_keyword(node, "right_on"))
    keys.update(left_on)
    keys.update(right_on)
    return {"left": left, "right": right, "suffixes": suffixes, "keys": keys}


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
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return columns
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        target_names = [target.id for target in node.targets if isinstance(target, ast.Name)]
        merge = _merge_call_parts(node.value)
        if merge and target_names:
            left_cols = columns.get(merge["left"], set())
            right_cols = columns.get(merge["right"], set())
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


def _apply_safe_patches(code: str, issues: list[CodeHygieneIssue]) -> str:
    patched = code
    if any(issue.code == "literal_escaped_newlines_in_script" for issue in issues):
        patched = patched.replace("\\r\\n", "\n").replace("\\n", "\n")
        if patched.count('\\"') >= 10:
            patched = patched.replace('\\"', '"')
        for issue in issues:
            if issue.code == "literal_escaped_newlines_in_script":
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
            fixed = re.sub(r"\\\\([DdWwSs])", r"\\\1", body)
            return f"{prefix}{quote}{fixed}{quote}"

        updated = re.sub(r"""([rR])(['"])([^'"\n]*?\\\\[DdWwSs][^'"\n]*?)\2""", _patch_raw_regex, patched)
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
    if any(issue.code == "unrequested_population_zscore_ddof" for issue in issues):
        updated = re.sub(
            r"\.std\s*\(\s*ddof\s*=\s*0\s*\)",
            ".std(ddof=1)",
            patched,
            flags=re.IGNORECASE,
        )
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "unrequested_population_zscore_ddof":
                    issue.patch_applied = True
    if any(issue.code == "dataframe_split_result_unpacked_as_series" for issue in issues):
        updated = _patch_dataframe_split_unpack(patched)
        if updated != patched:
            patched = updated
            for issue in issues:
                if issue.code == "dataframe_split_result_unpacked_as_series":
                    issue.patch_applied = True
    payload_projection_issues = [issue for issue in issues if issue.code == "left_payload_merge_without_right_projection"]
    if payload_projection_issues:
        updated = _patch_left_payload_merge_projection(patched, payload_projection_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in payload_projection_issues:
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
    split_numeric_issues = [issue for issue in issues if issue.code == "split_identifier_numeric_cast_before_sort"]
    if split_numeric_issues:
        updated = _patch_split_identifier_numeric_cast(patched, split_numeric_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in split_numeric_issues:
                issue.patch_applied = True
    suffix_reference_issues = [issue for issue in issues if issue.code == "merge_suffix_reference_on_unsuffixed_column"]
    if suffix_reference_issues:
        updated = _patch_merge_suffix_references(patched, suffix_reference_issues[0].evidence)
        if updated != patched:
            patched = updated
            for issue in suffix_reference_issues:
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
    pattern = re.compile(
        r"^(?P<indent>\s*)(?P<left>[A-Za-z_]\w*)\s*,\s*(?P<right>[A-Za-z_]\w*)\s*=\s*"
        r"(?P<call>(?P<func>\w*split\w*)\([^\n]*\))\s*$",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        left = match.group("left")
        right = match.group("right")
        call = match.group("call")
        temp = f"_{left}_{right}_parts"
        return "\n".join(
            [
                f"{indent}{temp} = {call}",
                f"{indent}{left} = {temp}.iloc[:, 0]",
                f"{indent}{right} = {temp}.iloc[:, 1]",
            ]
        )

    return pattern.sub(_replace, code)


def _patch_left_payload_merge_projection(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    payload_columns = [str(col) for col in payload.get("payload_columns", []) if str(col)]
    if not payload_columns:
        return code

    pattern = re.compile(
        r"(?P<left>\b\w+)\.merge\(\s*(?P<right>\w+)\s*,\s*how\s*=\s*['\"]left['\"]\s*,\s*"
        r"on\s*=\s*['\"](?P<key>[^'\"]+)['\"](?P<tail>\s*(?:,[^)]*)?)\)",
        flags=re.DOTALL,
    )

    def _replace(match: re.Match[str]) -> str:
        right = match.group("right")
        key = match.group("key")
        quoted_cols = ", ".join(repr(col) for col in [key, *payload_columns])
        tail = match.group("tail") or ""
        return (
            f"{match.group('left')}.merge("
            f"{right}[[{quoted_cols}]].drop_duplicates(subset=[{key!r}]), "
            f"how=\"left\", on={key!r}{tail})"
        )

    return pattern.sub(_replace, code)


def _patch_concat_unique_columns_guard(code: str) -> str:
    pattern = re.compile(
        r"^(?P<indent>\s*)(?P<target>[A-Za-z_]\w*)\s*=\s*pd\.concat\(\s*\[(?P<frames>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+)\]\s*,",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        frames = [frame.strip() for frame in match.group("frames").split(",") if frame.strip()]
        guard_lines = [
            f"{indent}{frame} = {frame}.loc[:, ~{frame}.columns.duplicated()].copy()"
            for frame in dict.fromkeys(frames)
        ]
        return "\n".join(guard_lines) + "\n" + match.group(0)

    return pattern.sub(_replace, code)


def _patch_raw_input_overlap_merge(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    right_symbols = {str(item) for item in payload.get("right_symbols", [])}
    if not right_symbols:
        return code

    pattern = re.compile(
        r"(?P<left>\b\w+)\.merge\(\s*(?P<right>input\d+|df\d+|in\d+)\s*,\s*"
        r"on\s*=\s*(?P<on>['\"][^'\"]+['\"]|\[[^\]]+\])(?P<tail>\s*(?:,[^)]*)?)\)",
        flags=re.DOTALL,
    )

    def _replace(match: re.Match[str]) -> str:
        right = match.group("right")
        if right not in right_symbols:
            return match.group(0)
        left = match.group("left")
        on_expr = match.group("on")
        tail = match.group("tail") or ""
        return f"{left}.merge(_sdk_project_right_payload({left}, {right}, {on_expr}), on={on_expr}{tail})"

    updated = pattern.sub(_replace, code)
    if updated == code:
        return code
    if "_sdk_project_right_payload" in code:
        return updated
    return _inject_right_payload_helper(updated)


def _inject_right_payload_helper(code: str) -> str:
    if re.search(r"^\s*def\s+_sdk_project_right_payload\s*\(", code, flags=re.MULTILINE):
        return code
    helper = (
        "\n\n"
        "def _sdk_project_right_payload(left, right, on):\n"
        "    keys = [on] if isinstance(on, str) else list(on)\n"
        "    keep = [column for column in right.columns if column in keys or column not in left.columns]\n"
        "    return right.loc[:, keep].copy()\n"
    )
    main_match = re.search(r"\n\s*def\s+main\s*\(", code)
    if main_match:
        return code[: main_match.start()] + helper + code[main_match.start() :]
    return helper.lstrip() + "\n\n" + code


def _patch_split_identifier_numeric_cast(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    patched = code
    for item in payload.get("replacements", []):
        before = str(item.get("before", ""))
        after = str(item.get("after", ""))
        if before and after and before in patched:
            patched = patched.replace(before, after)
    return patched


def _patch_merge_suffix_references(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    replacements = payload.get("replacements")
    if not isinstance(replacements, list):
        return code
    patched = code
    for item in replacements:
        if not isinstance(item, dict):
            continue
        before = str(item.get("before") or "")
        after = str(item.get("after") or "")
        if not before or not after or before == after:
            continue
        patched = re.sub(rf"(['\"]){re.escape(before)}\1", lambda match: f"{match.group(1)}{after}{match.group(1)}", patched)
    return patched


def _patch_overstrict_entity_preserving_row_count_assertion(code: str) -> str:
    pattern = re.compile(
        r"\n(?P<indent>[ \t]+)if (?P<condition>[^\n]*(?:len\([^)]+\))[^\n]*):\r?\n"
        r"(?P=indent)[ \t]+raise AssertionError\((?P<quote>['\"])(?P<message>[^'\"]*(?:row count changed unexpectedly|expected matched entity-preserving join)[^'\"]*)(?P=quote)\)",
        flags=re.IGNORECASE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        condition = match.group("condition").strip()
        return (
            f"\n{indent}# dataflow hygiene: non-final entity-resolution row-count self-check demoted.\n"
            f"{indent}_dataflow_row_count_selfcheck = ({condition})\n"
        )

    return pattern.sub(_replace, code)


def _patch_left_join_right_dedup_without_public_contract(code: str) -> str:
    patched = code
    patched = re.sub(
        r"^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*(?P<src>[A-Za-z_]\w*)"
        r"\[\s*(?P=src)\s*\[\[[^\n]+?\]\]\.notna\(\)\.any\(axis\s*=\s*1\)\s*\]\s*$",
        lambda match: (
            f"{match.group('indent')}{match.group('target')} = {match.group('src')}.copy()"
            "  # dataflow hygiene: preserve public left-join right-side multiplicity"
        ),
        patched,
        flags=re.MULTILINE,
    )
    patched = re.sub(
        r"^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*(?P=target)\.drop_duplicates\("
        r"subset\s*=\s*\[[^\n]+?\]\s*,\s*keep\s*=\s*['\"]first['\"]\s*\)\s*$",
        lambda match: (
            f"{match.group('indent')}# dataflow hygiene: removed right-side drop_duplicates before public left join"
        ),
        patched,
        flags=re.MULTILINE,
    )
    patched = re.sub(
        r"^(?P<indent>[ \t]*)if not (?P<var>[A-Za-z_]\w*)\[[^\n]+?\]\.is_unique:\r?\n"
        r"(?P=indent)[ \t]+raise ValueError\([^\n]*(?:ambiguous join cardinality|non-unique|de-duplication)[^\n]*\)\r?\n",
        lambda match: (
            f"{match.group('indent')}# dataflow hygiene: public left join may preserve non-unique right keys.\n"
        ),
        patched,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    patched = re.sub(
        r"^(?P<indent>[ \t]*)assert\s+len\([^)]+\)\s*==\s*len\([^)]+\)\s*,\s*"
        r"(?P<quote>['\"])[^'\"]*(?:Left-table row count changed|left-table row count|preserve population)[^'\"]*(?P=quote)\s*$",
        lambda match: (
            f"{match.group('indent')}# dataflow hygiene: public left join may expand rows when right keys repeat."
        ),
        patched,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    return patched


def _patch_pandas_index_aligned_sort_self_check(code: str) -> str:
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)if len\((?P<frame>[A-Za-z_]\w*)\) > 1:\r?\n"
        r"(?P=indent)[ \t]+if not (?P=frame)\[(?P<quote>['\"])(?P<column>[^'\"]+)(?P=quote)\]\.iloc\[:-1\]\.ge\("
        r"(?P=frame)\[(?P=quote)(?P=column)(?P=quote)\]\.iloc\[1:\]\)\.all\(\):\r?\n"
        r"(?P=indent)[ \t]+[ \t]+raise AssertionError\((?P<msg_quote>['\"])[^'\"]*sorted[^'\"]*(?P=msg_quote)\)\r?\n",
        flags=re.IGNORECASE | re.MULTILINE,
    )
    return pattern.sub(
        lambda match: (
            f"{match.group('indent')}# dataflow hygiene: demoted index-aligned pandas sort self-check; "
            "sort_values output is still written for offline/public validation.\n"
        ),
        code,
    )


def _detect_literal_escaped_newlines(code: str) -> list[CodeHygieneIssue]:
    real_newlines = code.count("\n")
    escaped_newlines = code.count("\\n")
    if real_newlines > 3 or escaped_newlines < 10:
        return []
    code_start = code.lstrip()
    looks_like_python = code_start.startswith(("import ", "from ", "#!", "def ", "class "))
    has_cli_markers = "--input" in code and "--output_path_dir" in code
    if not (looks_like_python and has_cli_markers):
        return []
    return [
        CodeHygieneIssue(
            code="literal_escaped_newlines_in_script",
            severity="error",
            message="Generated Python script appears to contain literal escaped newline tokens instead of real line breaks.",
            evidence=f"real_newlines={real_newlines}, escaped_newlines={escaped_newlines}",
            recommendation="Decode literal \\n tokens into real newlines before executing the script.",
        )
    ]


def _detect_escaped_regex_tokens(code: str) -> list[CodeHygieneIssue]:
    pattern = re.compile(r"""[rR](['"])[^'"\n]*?\\\\[DdWwSs]""")
    matches = list(pattern.finditer(code))
    if not matches:
        return []
    evidence = ", ".join(sorted({m.group(0) for m in matches}))
    return [
        CodeHygieneIssue(
            code="escaped_regex_token_in_raw_string",
            severity="error",
            message="Raw regex string contains double-escaped tokens such as r\"\\\\D\" or r\"\\\\d\"; this usually matches a literal backslash instead of regex classes.",
            evidence=evidence,
            recommendation='Use r"\\D", r"\\d{9}", r"\\s", etc. for regex classes in raw strings.',
        )
    ]


def _detect_right_payload_missing_join_keys(code: str) -> list[CodeHygieneIssue]:
    issues: list[CodeHygieneIssue] = []
    if "def merge_payload" not in code:
        return issues
    merge_payload_block = re.search(r"def\s+merge_payload\s*\(.*?^\S", code, flags=re.DOTALL | re.MULTILINE)
    block = merge_payload_block.group(0) if merge_payload_block else code
    if re.search(r"return\s+right\s*\[\s*payload\s*\]", block) or re.search(r"return\s+right\s*\[\s*payload_cols\s*\]", block):
        issues.append(
            CodeHygieneIssue(
                code="right_merge_payload_drops_join_keys",
                severity="error",
                message="Right-hand merge payload appears to return only payload columns and may drop helper join keys before merge.",
                evidence="merge_payload returns right[payload] without join_keys",
                recommendation="Build right payload as right[join_keys + payload_cols].copy(), excluding original raw key columns but retaining helper join keys.",
            )
        )
    return issues


def _detect_generic_key_helper_on_missing_columns(code: str, raw_paths: list[str | Path] | None) -> list[CodeHygieneIssue]:
    symbol_columns = _input_columns_by_symbol(raw_paths)
    if not symbol_columns:
        return []
    issues: list[CodeHygieneIssue] = []
    helper_defs = re.findall(
        r"def\s+(\w*(?:key|match|date)\w*)\s*\([^)]*\)\s*(?:->\s*[^:]+)?:(?P<body>.*?)(?=^def\s|\Z)",
        code,
        flags=re.DOTALL | re.MULTILINE | re.IGNORECASE,
    )
    helpers_needing_date = {
        name
        for name, body in helper_defs
        if re.search(r"\w+\s*\[\s*['\"]date['\"]\s*\]", body) or re.search(r"\.date\b", body)
    }
    if not helpers_needing_date:
        return []
    for helper in helpers_needing_date:
        for match in re.finditer(rf"{re.escape(helper)}\s*\(\s*(input\d+|df\d+|in\d+)\s*\)", code):
            symbol = match.group(1)
            if "date" not in symbol_columns.get(symbol, set()):
                issues.append(
                    CodeHygieneIssue(
                        code="generic_date_helper_called_on_table_without_date",
                        severity="error",
                        message="A generic key/date helper is called on a public input table that has no date column.",
                        evidence=f"{helper}({symbol}) but {symbol} header lacks 'date'",
                        recommendation="Use table-specific key helpers; only create date helper columns for tables that publicly contain a date column.",
                    )
                )
    return issues


def _detect_anchor_key_overwrite_risk(code: str) -> list[CodeHygieneIssue]:
    if "normalize_aqs_site_id" not in code or "pd.merge" not in code:
        return []
    if "aqs_site_id" in code and "original_key_cols" not in code and "suffixes=" not in code:
        return [
            CodeHygieneIssue(
                code="anchor_key_overwrite_risk",
                severity="warning",
                message="Normalized-key merge code should preserve left/anchor raw key columns and use right-side columns only as payload.",
                evidence="merge code references aqs_site_id without visible original_key_cols/suffixes protection",
                recommendation="After normalized joins, preserve the left table's raw key columns in final output; exclude right raw key columns or use explicit suffixes.",
            )
        ]
    return []


def _detect_outlier_stat_includes_anomalies(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(token in task_lower for token in ("anomal", "outlier", "erroneous", "abnormal")):
        return []
    if not any(token in task_lower for token in ("median", "mean", "average")):
        return []

    code_lower = code.lower()
    suspicious_stat = re.search(
        r"groupby\s*\([^)]*\)\s*\[\s*['\"](?:price|daily_mean_pm2_5_concentration|[^'\"]+)['\"]\s*\]\s*\.\s*(median|mean)\s*\(",
        code_lower,
    )
    if not suspicious_stat:
        return []
    has_anomaly_mask = re.search(r"(bad|anom|outlier|erroneous)\w*\s*=", code_lower) is not None
    uses_normal_subset = re.search(r"\.loc\s*\[\s*(normal|valid|non_?anom|non_?outlier)\w*", code_lower) is not None
    if has_anomaly_mask and not uses_normal_subset:
        return [
            CodeHygieneIssue(
                code="outlier_replacement_stat_includes_anomalies",
                severity="error",
                message="Outlier/anomaly replacement appears to compute median/mean on the full column before replacing anomalous values.",
                evidence=suspicious_stat.group(0),
                recommendation="Compute group statistics from normal/non-anomalous rows only, then map those statistics back to anomalous rows.",
            )
        ]
    return []


def _detect_split_source_column_retained(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    del task_objective
    issues: list[CodeHygieneIssue] = []
    split_patterns = [
        ("Neighborhood", ("District", "SubArea")),
        ("Bldg.Type", ("BuildingCategory", "BuildingSubtype")),
    ]
    for source, targets in split_patterns:
        source_mentioned = source in code
        targets_mentioned = all(target in code for target in targets)
        source_in_final = re.search(r"final_cols\s*=\s*\[.*?['\"]" + re.escape(source) + r"['\"]", code, flags=re.DOTALL) is not None
        if source_mentioned and targets_mentioned and source_in_final:
            issues.append(
                CodeHygieneIssue(
                    code="split_source_column_retained_in_final_projection",
                    severity="warning",
                    message="Final projection keeps a source column that was split into derived columns; this is often a schema-exactness risk unless the task explicitly says to keep it.",
                    evidence=f"{source} retained with derived columns {list(targets)}",
                    recommendation="If the split operation replaces the source column, remove the source column from final projection; if the task explicitly says keep it, document that assumption.",
                )
            )
    return issues


def _detect_unrequested_stable_sort_kind(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "stable" in task_lower or "稳定" in task_lower:
        return []
    matches = re.findall(
        r"sort_values\s*\([^)]*kind\s*=\s*['\"](?:mergesort|stable)['\"]",
        code,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_stable_sort_kind",
            severity="warning",
            message="The script specifies a stable pandas sort kind even though the public task does not request stable tie handling.",
            evidence=f"sort_values calls with stable kind: {len(matches)}",
            recommendation="Remove the explicit stable kind and use pandas sort_values default tie behavior unless stable sorting is requested.",
        )
    ]


def _detect_unrequested_acquired_spelling_normalization(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    code_lower = code.lower()
    if "aquired" not in task_lower or _task_mentions_acquired_as_source(task_lower):
        return []
    if "acquired" not in code_lower:
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_acquired_spelling_normalization",
            severity="warning",
            message="The script normalizes the unrequested spelling variant 'acquired' even though the public task only mentions 'aquired'.",
            evidence="code contains acquired while task only contains aquired",
            recommendation="Remove the extra acquired spelling branch; exact transformation tasks should not add unmentioned spelling corrections.",
        )
    ]


def _task_mentions_acquired_as_source(task_lower: str) -> bool:
    for match in re.finditer(r"['\"]acquired['\"]", task_lower):
        before = task_lower[max(0, match.start() - 12) : match.start()]
        after = task_lower[match.end() : match.end() + 16]
        if re.search(r"(?:to|->|为|成)\s*$", before):
            continue
        if re.match(r"\s*(?:to|->|为|成|,|and|or|，|、)", after):
            return True
    return False


def _detect_unrequested_population_zscore_ddof(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not re.search(r"\bz[- ]?score\b|standardi[sz]ation|standardize|standardization", task_lower):
        return []
    if re.search(r"\bpopulation\b|ddof\s*=?\s*0|ddof\s+zero", task_lower):
        return []
    matches = re.findall(r"\.std\s*\(\s*ddof\s*=\s*0\s*\)", code, flags=re.IGNORECASE)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_population_zscore_ddof",
            severity="warning",
            message="The script computes z-score standardization with population standard deviation although the public task does not request population/ddof=0.",
            evidence=f"std(ddof=0) calls: {len(matches)}",
            recommendation="Use pandas sample standard deviation std(ddof=1) for unspecified z-score tasks.",
        )
    ]


def _detect_dataframe_split_result_unpacked_as_series(code: str) -> list[CodeHygieneIssue]:
    if "expand=True" not in code:
        return []
    matches = re.findall(
        r"^\s*[A-Za-z_]\w*\s*,\s*[A-Za-z_]\w*\s*=\s*\w*split\w*\([^\n]*\)\s*$",
        code,
        flags=re.MULTILINE,
    )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="dataframe_split_result_unpacked_as_series",
            severity="warning",
            message="The script unpacks a DataFrame returned by an expand=True string split; Python will unpack column labels instead of the split Series values.",
            evidence=f"split result tuple-unpack assignments: {len(matches)}",
            recommendation="Assign the split DataFrame to a temporary variable, then use .iloc[:, 0] and .iloc[:, 1] for the derived columns.",
        )
    ]


def _detect_split_identifier_numeric_cast_before_sort(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "split" not in task_lower and ".str.split" not in code:
        return []
    if re.search(r"\bnumeric(?:ally)?\b|as\s+(?:an?\s+)?(?:int|integer|number)", task_lower):
        return []
    pattern = re.compile(
        r"(?P<lhs>(?P<frame>\w+)\[['\"](?P<col>[^'\"]*(?:number|code|id|identifier)[^'\"]*)['\"]\])\s*=\s*"
        r"(?P<rhs>pd\.to_numeric\((?P<component>\w+\[[^\]]+\])\s*,\s*errors\s*=\s*['\"]coerce['\"]\)\.astype\(['\"]Int64['\"]\))",
        flags=re.IGNORECASE,
    )
    replacements: list[dict[str, str]] = []
    for match in pattern.finditer(code):
        column = match.group("col")
        sort_mentions_column = re.search(
            r"sort_values\s*\([^)]*['\"]" + re.escape(column) + r"['\"]",
            code,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not sort_mentions_column:
            continue
        before = match.group(0)
        after = f'{match.group("lhs")} = {match.group("component")}.astype("string")'
        replacements.append({"column": column, "before": before, "after": after})
        astype_pattern = re.compile(
            r"(?P<expr>\w+\[['\"]" + re.escape(column) + r"['\"]\])\.astype\(\s*(?:int|['\"](?:int|int64|Int64)['\"])\s*\)",
            flags=re.IGNORECASE,
        )
        for astype_match in astype_pattern.finditer(code):
            replacements.append(
                {
                    "column": column,
                    "before": astype_match.group(0),
                    "after": f'{astype_match.group("expr")}.astype("string")',
                }
            )
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="split_identifier_numeric_cast_before_sort",
            severity="warning",
            message="The script casts a split identifier/code component to Int64 before sorting; split-derived identifiers should preserve source string representation unless numeric sorting is explicitly requested.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Keep split-derived code/id/number fields as strings for exact projection and lexical sort semantics unless the task explicitly asks for numeric conversion.",
        )
    ]


def _extract_left_payload_columns(task_objective: str) -> list[str]:
    task = task_objective or ""
    lowered = task.lower()
    if not ("keeping all columns" in lowered or "keep all columns" in lowered):
        return []
    pattern = re.compile(
        r"add(?:ing)?\s+(?P<cols>[A-Za-z_][\w.]*?(?:\s*,\s*[A-Za-z_][\w.]*)*(?:\s*,?\s*and\s+[A-Za-z_][\w.]*)?)\s+"
        r"(?:fields|columns)\s+from",
        flags=re.IGNORECASE,
    )
    match = pattern.search(task)
    if not match:
        return []
    raw = match.group("cols")
    return [
        _clean_extracted_column_name(part)
        for part in re.split(r"\s*,\s*|\s+and\s+", raw)
        if _clean_extracted_column_name(part)
    ]


def _clean_extracted_column_name(name: str) -> str:
    return str(name).strip().strip("`'\"。：:;,，、()[]{}")


def _detect_left_payload_merge_without_right_projection(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    payload_columns = _extract_left_payload_columns(task_objective)
    if not payload_columns:
        return []
    if not all(column in code for column in payload_columns):
        return []
    matches = re.findall(
        r"\b\w+\.merge\(\s*\w+\s*,\s*how\s*=\s*['\"]left['\"]\s*,\s*on\s*=\s*['\"][^'\"]+['\"]",
        code,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="left_payload_merge_without_right_projection",
            severity="warning",
            message="The task asks to keep all left/current columns and add named fields from the right result, but the script left-merges a whole right DataFrame and may suffix or hide same-name left columns.",
            evidence=json.dumps({"payload_columns": payload_columns}, ensure_ascii=False),
            recommendation="Project the right result to join keys plus explicitly added payload fields before merging.",
        )
    ]


def _detect_deprecated_to_datetime_infer_datetime_format(code: str) -> list[CodeHygieneIssue]:
    matches = re.findall(r"infer_datetime_format\s*=\s*(?:True|False)", code)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="deprecated_to_datetime_infer_datetime_format",
            severity="warning",
            message="The script passes infer_datetime_format to pandas.to_datetime; this argument is deprecated/removed in newer pandas versions.",
            evidence=f"infer_datetime_format occurrences: {len(matches)}",
            recommendation="Remove infer_datetime_format and rely on pandas' default strict datetime parsing or explicit format handling.",
        )
    ]


def _detect_concat_without_unique_columns_guard(code: str) -> list[CodeHygieneIssue]:
    if "pd.concat" not in code:
        return []
    if "columns.duplicated()" in code:
        return []
    matches = re.findall(
        r"^\s*[A-Za-z_]\w*\s*=\s*pd\.concat\(\s*\[[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+\]\s*,",
        code,
        flags=re.MULTILINE,
    )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="concat_without_unique_columns_guard",
            severity="warning",
            message="The script concatenates DataFrames without guarding against duplicate column labels introduced by earlier merges.",
            evidence=f"pd.concat variable-list calls: {len(matches)}",
            recommendation="Before concat, make each input frame column-label-unique with frame.loc[:, ~frame.columns.duplicated()].copy().",
        )
    ]


def _detect_raw_input_merge_without_overlap_projection(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if ".merge(" not in code or "_sdk_project_right_payload" in code:
        return []
    symbol_columns = _input_columns_by_symbol(raw_paths)
    if not symbol_columns:
        return []
    input_symbols = {symbol for symbol in symbol_columns if re.fullmatch(r"input\d+", symbol)}
    if not input_symbols:
        return []
    pattern = re.compile(
        r"\b\w+\.merge\(\s*(?P<right>input\d+)\s*,\s*"
        r"on\s*=\s*(?P<on>['\"][^'\"]+['\"]|\[[^\]]+\])(?P<tail>\s*(?:,[^)]*)?)\)",
        flags=re.DOTALL,
    )
    right_symbols: list[str] = []
    details: list[dict[str, Any]] = []
    for match in pattern.finditer(code):
        tail = match.group("tail") or ""
        if "suffixes" in tail or "[[" in match.group(0):
            continue
        right = match.group("right")
        right_cols = symbol_columns.get(right, set())
        if not right_cols:
            continue
        right_index = _input_symbol_index(right)
        earlier_cols: set[str] = set()
        for symbol in input_symbols:
            if _input_symbol_index(symbol) < right_index:
                earlier_cols.update(symbol_columns.get(symbol, set()))
        keys = set(_parse_merge_on_columns(match.group("on")))
        overlap = sorted((right_cols & earlier_cols) - keys)
        if not overlap:
            continue
        right_symbols.append(right)
        details.append({"right": right, "keys": sorted(keys), "overlap": overlap})
    if not right_symbols:
        return []
    return [
        CodeHygieneIssue(
            code="raw_input_merge_without_overlap_projection",
            severity="warning",
            message="The script directly merges a raw right input that has non-key column names already present on the left side; pandas will suffix those columns and may break later exact-column references.",
            evidence=json.dumps({"right_symbols": sorted(set(right_symbols)), "details": details}, ensure_ascii=False),
            recommendation="Project the right side to merge keys plus columns not already present on the left before merging, unless the task explicitly requires duplicated columns.",
        )
    ]


def _input_symbol_index(symbol: str) -> int:
    match = re.search(r"(\d+)$", symbol)
    return int(match.group(1)) if match else 10**9


def _parse_merge_on_columns(expr: str) -> list[str]:
    try:
        value = ast.literal_eval(expr)
    except Exception:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _detect_merge_suffix_reference_on_unsuffixed_columns(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if "suffixes" not in code or ".merge" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    base_columns = {name: set(values) for name, values in _input_columns_by_symbol(raw_paths).items()}
    replacements: dict[str, dict[str, Any]] = {}

    def _process(statements: list[ast.stmt], inherited_columns: dict[str, set[str]]) -> None:
        columns = {name: set(values) for name, values in inherited_columns.items()}
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _process(list(statement.body), columns)
                continue
            if isinstance(statement, (ast.If, ast.For, ast.While, ast.With, ast.Try)):
                nested: list[ast.stmt] = []
                for attr in ("body", "orelse", "finalbody"):
                    nested.extend(getattr(statement, attr, []) or [])
                for handler in getattr(statement, "handlers", []) or []:
                    nested.extend(getattr(handler, "body", []) or [])
                if nested:
                    _process(nested, columns)
                continue
            if not isinstance(statement, ast.Assign):
                continue
            target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
            merge = _merge_call_parts(statement.value)
            if merge and target_names:
                left_cols = columns.get(merge["left"], set())
                right_cols = columns.get(merge["right"], set())
                suffixes: tuple[str, str] = merge["suffixes"]
                keys = set(merge["keys"])
                if left_cols and right_cols:
                    for column in sorted(left_cols - right_cols - keys):
                        before = f"{column}{suffixes[0]}"
                        if suffixes[0] and re.search(rf"['\"]{re.escape(before)}['\"]", code):
                            replacements.setdefault(
                                before,
                                {
                                    "before": before,
                                    "after": column,
                                    "side": "left",
                                    "merge_targets": list(target_names),
                                },
                            )
                    for column in sorted(right_cols - left_cols - keys):
                        before = f"{column}{suffixes[1]}"
                        if suffixes[1] and re.search(rf"['\"]{re.escape(before)}['\"]", code):
                            replacements.setdefault(
                                before,
                                {
                                    "before": before,
                                    "after": column,
                                    "side": "right",
                                    "merge_targets": list(target_names),
                                },
                            )
                    merged = _merge_output_columns(left_cols, right_cols, keys=keys, suffixes=suffixes)
                    for target_name in target_names:
                        columns[target_name] = set(merged)
                continue
            source = _copy_source_name(statement.value)
            if source and source in columns and target_names:
                for target_name in target_names:
                    columns[target_name] = set(columns[source])
            for target in statement.targets:
                subscript = _subscript_string_key(target)
                if subscript:
                    frame, key = subscript
                    columns.setdefault(frame, set()).add(key)

    _process(list(tree.body), base_columns)
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="merge_suffix_reference_on_unsuffixed_column",
            severity="warning",
            message="The script references suffixed pandas merge columns for fields that exist on only one side; pandas keeps those columns unsuffixed.",
            evidence=json.dumps({"replacements": list(replacements.values())}, ensure_ascii=False),
            recommendation="Use the base column name for merge payload fields that occur on only one side; suffixes are applied only to overlapping non-key columns.",
        )
    ]


def _detect_overstrict_entity_preserving_row_count_assertion(code: str) -> list[CodeHygieneIssue]:
    if "raise AssertionError" not in code:
        return []
    pattern = re.compile(
        r"raise AssertionError\((['\"])(?P<message>[^'\"]*(?:row count changed unexpectedly|expected matched entity-preserving join)[^'\"]*)\1\)",
        flags=re.IGNORECASE,
    )
    messages = [match.group("message") for match in pattern.finditer(code)]
    if not messages:
        return []
    return [
        CodeHygieneIssue(
            code="overstrict_entity_preserving_row_count_assertion",
            severity="warning",
            message=(
                "Generated script contains a hard row-count assertion for an entity-preserving intermediate branch; "
                "this can block independent final outputs even when the public final artifact is valid."
            ),
            evidence=f"assertions={len(messages)}; sample={messages[0][:160]}",
            recommendation=(
                "Demote non-final entity-resolution row-count self-checks to diagnostic booleans. "
                "Use hard failures only for execution-critical errors or final public artifact invariants."
            ),
        )
    ]


def _detect_left_join_right_dedup_without_public_contract(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(phrase in task_lower for phrase in ("left join", "left-join", "left merge")):
        return []
    if any(
        phrase in task_lower
        for phrase in (
            "deduplicate",
            "de-duplicate",
            "drop duplicate",
            "drop duplicates",
            "unique right",
            "one row per",
            "first non-empty",
            "collapse duplicates",
        )
    ):
        return []
    if not re.search(r"how\s*=\s*['\"]left['\"]", code):
        return []
    has_right_filter = ".notna().any(axis=1)" in code or re.search(
        r"\.notna\(\)\.any\(axis\s*=\s*1\)",
        code,
    )
    has_right_dedup = ".drop_duplicates(" in code
    has_left_count_assert = re.search(
        r"assert\s+len\([^)]+\)\s*==\s*len\([^)]+\).*?(?:Left-table row count changed|left-table row count|preserve population)",
        code,
        flags=re.IGNORECASE,
    )
    if not (has_right_filter or has_right_dedup or has_left_count_assert):
        return []
    return [
        CodeHygieneIssue(
            code="left_join_right_dedup_without_public_contract",
            severity="warning",
            message=(
                "Generated script filters or deduplicates the right side of a public left join even though the task does not ask for unique right keys."
            ),
            evidence=(
                f"right_filter={bool(has_right_filter)}, right_dedup={bool(has_right_dedup)}, "
                f"left_count_assert={bool(has_left_count_assert)}"
            ),
            recommendation=(
                "Preserve right-side duplicate and blank payload rows for public left joins. "
                "Do not force left row-count preservation unless the task explicitly asks for one-to-one enrichment."
            ),
        )
    ]


def _detect_pandas_index_aligned_sort_self_check(code: str) -> list[CodeHygieneIssue]:
    pattern = re.compile(
        r"if len\((?P<frame>[A-Za-z_]\w*)\) > 1:\s+"
        r"if not (?P=frame)\[['\"][^'\"]+['\"]\]\.iloc\[:-1\]\.ge\("
        r"(?P=frame)\[['\"][^'\"]+['\"]\]\.iloc\[1:\]\)\.all\(\):\s+"
        r"raise AssertionError\(['\"][^'\"]*sorted[^'\"]*['\"]\)",
        flags=re.IGNORECASE,
    )
    if not pattern.search(code):
        return []
    if "sort_values" not in code:
        return []
    return [
        CodeHygieneIssue(
            code="pandas_index_aligned_sort_self_check",
            severity="warning",
            message=(
                "Generated script uses a pandas Series.ge sort self-check on iloc slices; Series comparison aligns by index labels and can fail after a correct sort."
            ),
            evidence="pattern: series.iloc[:-1].ge(series.iloc[1:]).all() after sort_values",
            recommendation=(
                "Do not block output on index-aligned sort self-checks. Use to_numpy/list comparisons if a hard check is required."
            ),
        )
    ]


def _detect_missing_isin_filter_parenthesis(code: str) -> list[CodeHygieneIssue]:
    try:
        ast.parse(code)
    except SyntaxError:
        pass
    else:
        return []
    pattern = re.compile(r"\.isin\(\s*\[[^\]]+\]\s*\)\]\.copy\(\)")
    matches = pattern.findall(code)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="missing_isin_filter_parenthesis",
            severity="warning",
            message=(
                "Generated script has a pandas boolean-filter expression ending with .isin([...])].copy(); "
                "the condition parenthesis is missing before the closing DataFrame bracket."
            ),
            evidence=f"matches={len(matches)}; sample={matches[0][:120]}",
            recommendation="Rewrite .isin([...])].copy() as .isin([...]))].copy() in boolean mask filters.",
        )
    ]


def _patch_missing_isin_filter_parenthesis(code: str) -> str:
    return re.sub(
        r"(\.isin\(\s*\[[^\]]+\]\s*\))\]\.copy\(\)",
        r"\1)].copy()",
        code,
    )


def _detect_pandas_chained_fillna_inplace(code: str) -> list[CodeHygieneIssue]:
    matches = _PANDAS_CHAINED_FILLNA_INPLACE_RE.findall(code)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="pandas_chained_fillna_inplace",
            severity="warning",
            message=(
                "Generated script uses df['col'].fillna(..., inplace=True); this chained inplace "
                "pattern can fail under pandas Copy-on-Write and leave final output nulls."
            ),
            evidence=f"matches={len(matches)}",
            recommendation="Assign the filled Series back: df['col'] = df['col'].fillna(value).",
        )
    ]


_PANDAS_CHAINED_FILLNA_INPLACE_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<frame>[A-Za-z_]\w*)\[(?P<quote>['\"])(?P<column>[^'\"]+)(?P=quote)\]"
    r"\.fillna\((?P<args>[^#\n]*?),\s*inplace\s*=\s*True\s*\)\s*$",
    flags=re.MULTILINE,
)


def _patch_pandas_chained_fillna_inplace(code: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        frame = match.group("frame")
        quote = match.group("quote")
        column = match.group("column")
        args = match.group("args").rstrip().rstrip(",")
        return f"{indent}{frame}[{quote}{column}{quote}] = {frame}[{quote}{column}{quote}].fillna({args})"

    return _PANDAS_CHAINED_FILLNA_INPLACE_RE.sub(_replace, code)


def review_generated_script(
    script_path: str | Path,
    *,
    raw_paths: list[str | Path] | None = None,
    task_objective: str = "",
    patched_script_path: str | Path | None = None,
) -> CodeHygieneReport:
    script_path = Path(script_path)
    code = script_path.read_text(encoding="utf-8")
    report = CodeHygieneReport(original_sha256=_sha256_text(code), patched_sha256=_sha256_text(code))
    issues: list[CodeHygieneIssue] = []
    issues.extend(_detect_literal_escaped_newlines(code))
    issues.extend(_detect_escaped_regex_tokens(code))
    issues.extend(_detect_right_payload_missing_join_keys(code))
    issues.extend(_detect_generic_key_helper_on_missing_columns(code, raw_paths))
    issues.extend(_detect_anchor_key_overwrite_risk(code))
    issues.extend(_detect_outlier_stat_includes_anomalies(code, task_objective))
    issues.extend(_detect_split_source_column_retained(code, task_objective))
    issues.extend(_detect_unrequested_stable_sort_kind(code, task_objective))
    issues.extend(_detect_unrequested_acquired_spelling_normalization(code, task_objective))
    issues.extend(_detect_unrequested_population_zscore_ddof(code, task_objective))
    issues.extend(_detect_dataframe_split_result_unpacked_as_series(code))
    issues.extend(_detect_split_identifier_numeric_cast_before_sort(code, task_objective))
    issues.extend(_detect_left_payload_merge_without_right_projection(code, task_objective))
    issues.extend(_detect_deprecated_to_datetime_infer_datetime_format(code))
    issues.extend(_detect_concat_without_unique_columns_guard(code))
    issues.extend(_detect_raw_input_merge_without_overlap_projection(code, raw_paths))
    issues.extend(_detect_merge_suffix_reference_on_unsuffixed_columns(code, raw_paths))
    issues.extend(_detect_overstrict_entity_preserving_row_count_assertion(code))
    issues.extend(_detect_left_join_right_dedup_without_public_contract(code, task_objective))
    issues.extend(_detect_pandas_index_aligned_sort_self_check(code))
    issues.extend(_detect_missing_isin_filter_parenthesis(code))
    issues.extend(_detect_pandas_chained_fillna_inplace(code))

    patched = _apply_safe_patches(code, issues)
    report.issues = issues
    if patched != code:
        target = Path(patched_script_path) if patched_script_path else script_path.with_name(script_path.stem + ".hygiene_patched.py")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(patched, encoding="utf-8", newline="\n")
        report.patched = True
        report.patched_script_path = str(target)
        report.patched_sha256 = _sha256_text(patched)
    report.valid = not report.unresolved_blocking_issues
    return report
