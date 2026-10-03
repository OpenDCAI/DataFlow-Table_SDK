from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any, Callable

import pandas as pd


AddBlock = Callable[[Any, str, str, str, str], None]


def check_payloadless_inner_merge_after_explicit_filter(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    executable_script_path: str | Path | None,
    report: Any,
    add_block: AddBlock,
) -> None:
    if output_df is None or not script_text or not executable_script_path:
        return
    task_lower = (task_objective or "").lower()
    if not any(token in task_lower for token in ["filter data", "keep only records", "keep only rows", "only keep records"]):
        return
    if "merge" not in task_lower and "join" not in task_lower:
        return
    workspace = _infer_workspace_dir(executable_script_path)
    if workspace is None:
        return
    var_inputs = _script_input_var_map(script_text)
    if not var_inputs:
        return
    try:
        tree = ast.parse(script_text)
    except SyntaxError:
        return
    lines = script_text.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        if _merge_how(node) != "inner":
            continue
        right_symbols = _merge_right_symbols(node)
        if not right_symbols:
            continue
        right_keys = {_normalize_column_phrase(column) for column in _merge_right_key_columns(node)}
        for symbol in right_symbols:
            input_name = var_inputs.get(symbol) or _infer_input_name_from_symbol(symbol)
            if not input_name:
                continue
            header = _read_csv_header(workspace / input_name)
            if not header:
                continue
            payload_columns = [
                column for column in _non_key_payload_columns(header)
                if _normalize_column_phrase(column) not in right_keys
            ]
            if not payload_columns:
                continue
            if _payload_columns_reach_output(payload_columns, output_df):
                continue
            if any(_column_used_after_line(lines, column, getattr(node, "lineno", 0)) for column in payload_columns):
                continue
            add_block(
                report,
                "payloadless_inner_merge_after_explicit_filter",
                (
                    "Script performs an inner merge after public filter rules using an input table whose non-key "
                    "payload columns are not used in the final output or later computation. This can silently change "
                    "the row set without public row-set evidence."
                ),
                json.dumps(
                    {
                        "input": input_name,
                        "script_symbol": symbol,
                        "merge_line": getattr(node, "lineno", None),
                        "right_key_columns": sorted(right_keys),
                        "unused_payload_columns": payload_columns[:12],
                    },
                    ensure_ascii=False,
                ),
                (
                    "Do not accept filter/sort row-set tasks by schema alone. Either preserve the filtered row set "
                    "unless public text explicitly requires an existence filter, or produce public evidence that the "
                    "inner merge is intended and that row identities/order remain bound to the task."
                ),
            )
            return


def check_key_only_payloadless_merge_without_public_effect(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    executable_script_path: str | Path | None,
    report: Any,
    add_block: AddBlock,
) -> None:
    if output_df is None or not script_text or not executable_script_path:
        return
    task_lower = (task_objective or "").lower()
    if "merge" not in task_lower and "join" not in task_lower:
        return
    if any(token in task_lower for token in _EXPLICIT_EXISTENCE_FILTER_TERMS):
        return
    workspace = _infer_workspace_dir(executable_script_path)
    if workspace is None:
        return
    var_inputs = _script_input_var_map(script_text)
    if not var_inputs:
        return
    try:
        tree = ast.parse(script_text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        right_symbols = _merge_right_symbols(node)
        if not right_symbols:
            continue
        right_keys = {_normalize_column_phrase(column) for column in _merge_right_key_columns(node)}
        for symbol in right_symbols:
            input_name = var_inputs.get(symbol) or _infer_input_name_from_symbol(symbol)
            if not input_name:
                continue
            if not _public_mentions_input_name(task_lower, input_name):
                continue
            projected_columns = _merge_right_projected_columns(node)
            if not projected_columns:
                continue
            projected_normalized = {_normalize_column_phrase(column) for column in projected_columns}
            if not right_keys or not projected_normalized.issubset(right_keys):
                continue
            header = _read_csv_header(workspace / input_name)
            if not header:
                continue
            payload_columns = [
                column for column in _non_key_payload_columns(header)
                if _normalize_column_phrase(column) not in right_keys
            ]
            if not payload_columns:
                continue
            add_block(
                report,
                "key_only_payloadless_merge_without_public_effect",
                (
                    "Script merges a publicly mentioned input table using only key columns, while that table's "
                    "payload columns do not reach the final output or later computation. The merge has no public "
                    "observable effect except possible row-set changes, so runtime cannot accept it without stronger evidence."
                ),
                json.dumps(
                    {
                        "input": input_name,
                        "script_symbol": symbol,
                        "merge_line": getattr(node, "lineno", None),
                        "projected_columns": projected_columns,
                        "right_key_columns": sorted(right_keys),
                        "unused_payload_columns": payload_columns[:12],
                    },
                    ensure_ascii=False,
                ),
                (
                    "For a key-only merge, either use public payload columns required by later rules/output, "
                    "or record public evidence that this is an intended existence/row-set operation. Otherwise stop "
                    "rather than accepting a schema-shaped artifact."
                ),
            )
            return


def check_payloadless_left_merge_without_public_effect(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    executable_script_path: str | Path | None,
    report: Any,
    add_block: AddBlock,
) -> None:
    if output_df is None or not script_text or not executable_script_path:
        return
    task_lower = (task_objective or "").lower()
    if not any(token in task_lower for token in ["merge", "join", "match", "mapping", "lookup", "convert"]):
        return
    if any(
        token in task_lower
        for token in [
            "left join",
            "left merge",
            "keep all rows from the left",
            "keep all records from the left",
            "keeping all rows from",
            "keeping all records from",
            "retaining all rows from",
            "retaining all records from",
        ]
    ):
        return
    workspace = _infer_workspace_dir(executable_script_path)
    if workspace is None:
        return
    var_inputs = _script_input_var_map(script_text)
    if not var_inputs:
        return
    try:
        tree = ast.parse(script_text)
    except SyntaxError:
        return
    lines = script_text.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        if _merge_how(node) != "left":
            continue
        right_symbols = _merge_right_symbols(node)
        if not right_symbols:
            continue
        right_keys = {_normalize_column_phrase(column) for column in _merge_right_key_columns(node)}
        for symbol in right_symbols:
            input_name = var_inputs.get(symbol) or _infer_input_name_from_symbol(symbol)
            if not input_name or not _public_mentions_input_name(task_lower, input_name):
                continue
            header = _read_csv_header(workspace / input_name)
            if not header:
                continue
            payload_columns = [
                column for column in _non_key_payload_columns(header)
                if _normalize_column_phrase(column) not in right_keys
            ]
            if not payload_columns:
                continue
            if _payload_columns_reach_output(payload_columns, output_df):
                continue
            if any(_column_used_after_line(lines, column, getattr(node, "lineno", 0)) for column in payload_columns):
                continue
            if _task_final_output_explicitly_excludes_payload(task_lower, payload_columns, output_df):
                continue
            if _is_optional_lookup_payload_merge(
                task_lower=task_lower,
                input_name=input_name,
                payload_columns=payload_columns,
                output_df=output_df,
            ):
                continue
            add_block(
                report,
                "payloadless_left_merge_without_public_effect",
                (
                    "Script performs a left merge with a publicly requested input table, but none of that table's "
                    "non-key payload columns are used afterward. The merge therefore has no observable public effect "
                    "and may hide a missed row-set/existence requirement."
                ),
                json.dumps(
                    {
                        "input": input_name,
                        "script_symbol": symbol,
                        "merge_line": getattr(node, "lineno", None),
                        "right_key_columns": sorted(right_keys),
                        "unused_payload_columns": payload_columns[:12],
                    },
                    ensure_ascii=False,
                ),
                (
                    "If the public task requests this input merge, either use its payload columns in the requested "
                    "output/later computation, or provide explicit public evidence that a left-preserve no-payload "
                    "merge is intended. Otherwise stop instead of accepting a schema-shaped artifact."
                ),
            )
            return


def check_retain_all_merge_input_keys_preserved(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    executable_script_path: str | Path | None,
    report: Any,
    add_block: AddBlock,
) -> None:
    if output_df is None or not task_objective:
        return
    task_text = task_objective or ""
    task_lower = task_text.lower()
    if "retain all columns" not in task_lower and "retaining all columns" not in task_lower:
        return
    if "match the" not in task_lower or ("merge" not in task_lower and "join" not in task_lower):
        return

    output_columns = {_normalize_column_phrase(str(column)) for column in output_df.columns}
    missing: list[dict[str, str]] = []
    for match in re.finditer(
        r"match\s+the\s+(?P<left_col>[A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+column\s+in\s+"
        r"(?P<left_src>input\d+|the\s+result\s+of\s+rule\s+\d+|the\s+result)\s+with\s+the\s+"
        r"(?P<right_col>[A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+column\s+in\s+"
        r"(?P<right_src>input\d+|the\s+result\s+of\s+rule\s+\d+|the\s+result)"
        r"(?P<trailing>[^.\n]{0,180}?retain(?:ing)?\s+all\s+columns)",
        task_text,
        flags=re.IGNORECASE,
    ):
        for side in ("left", "right"):
            source = match.group(f"{side}_src")
            column = match.group(f"{side}_col").strip(" '\"`")
            if not column or not source.lower().startswith("input"):
                continue
            normalized = _normalize_column_phrase(column)
            if not normalized or normalized in output_columns:
                continue
            if _task_explicitly_drops_column(task_text, column):
                continue
            missing.append(
                {
                    "input": source,
                    "column": column,
                    "rule_excerpt": match.group(0)[:240],
                }
            )

    if not missing:
        return

    add_block(
        report,
        "retain_all_merge_input_key_missing_from_output",
        (
            "Task says a merge should retain all columns, but input-side match key columns are missing "
            "from the final output. Runtime cannot accept this as a faithful retain-all merge."
        ),
        json.dumps({"missing_input_key_columns": missing[:8]}, ensure_ascii=False),
        (
            "For retain-all merge rules, keep public input key aliases as ordinary output columns unless "
            "the task explicitly says to delete/drop them. Repair only the merge projection/final projection."
        ),
    )


def check_public_single_key_merge_uses_extra_keys(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    executable_script_path: str | Path | None,
    report: Any,
    add_block: AddBlock,
) -> None:
    if not script_text or not task_objective:
        return
    public_single_keys = _public_single_join_keys(task_objective)
    if not public_single_keys:
        return
    try:
        tree = ast.parse(script_text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        merge_keys = {_normalize_column_phrase(column) for column in _merge_all_key_columns(node)}
        if len(merge_keys) <= 1:
            continue
        for public_key in public_single_keys:
            normalized_public = _normalize_column_phrase(public_key)
            if normalized_public not in merge_keys:
                continue
            extras = sorted(key for key in merge_keys if key != normalized_public)
            if not extras:
                continue
            add_block(
                report,
                "public_single_key_merge_uses_extra_keys",
                (
                    "Public task states a merge should join on one named field, but the script adds extra join keys. "
                    "This can silently drop valid rows from another processing branch."
                ),
                json.dumps(
                    {
                        "public_key": public_key,
                        "script_merge_keys": sorted(merge_keys),
                        "extra_script_keys": extras,
                        "merge_line": getattr(node, "lineno", None),
                    },
                    ensure_ascii=False,
                ),
                (
                    "Repair only the merge key list for this join. Use exactly the public join key unless another "
                    "public rule explicitly names the extra key for the same merge."
                ),
            )
            return


def check_inner_merge_loses_left_rows_under_left_retention_language(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    executable_script_path: str | Path | None,
    report: Any,
    add_block: AddBlock,
) -> None:
    if output_df is None or not script_text or not executable_script_path:
        return
    task_lower = (task_objective or "").lower()
    if not re.search(r"\b(?:retain(?:ing)?|preserve|keep(?:ing)?)\s+all\s+(?:rows|records)\s+from\s+input\d+", task_lower):
        return
    workspace = _infer_workspace_dir(executable_script_path)
    if workspace is None:
        return
    var_inputs = _script_input_var_map(script_text)
    try:
        tree = ast.parse(script_text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        if _merge_how(node) != "inner":
            continue
        left_symbols = _merge_left_symbols(node)
        for symbol in left_symbols:
            input_name = var_inputs.get(symbol) or _infer_input_name_from_symbol(symbol)
            if not input_name or not _public_retains_all_rows_from_input(task_lower, input_name):
                continue
            left_rows = _read_csv_row_count(workspace / input_name)
            if left_rows is None or len(output_df) >= left_rows:
                continue
            add_block(
                report,
                "inner_merge_loses_left_rows_under_left_retention_language",
                (
                    "Script uses an inner merge even though the public task says to retain all rows from the "
                    "left public input, and the final output has fewer rows than that left input. Runtime cannot "
                    "treat this as safe without explicit public existence-filter wording."
                ),
                json.dumps(
                    {
                        "left_input": input_name,
                        "left_rows": left_rows,
                        "output_rows": int(len(output_df)),
                        "merge_line": getattr(node, "lineno", None),
                        "merge_keys": _merge_all_key_columns(node),
                    },
                    ensure_ascii=False,
                ),
                (
                    "Use a left-preserving merge or provide public evidence that unmatched left rows are intended "
                    "to be removed. Do not accept a row-losing inner merge by schema alone."
                ),
            )
            return


def check_pivot_drops_named_aggregate_metrics(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    executable_script_path: str | Path | None,
    report: Any,
    add_block: AddBlock,
) -> None:
    if output_df is None or not task_objective:
        return
    task_lower = task_objective.lower()
    if "group by" not in task_lower or "transform" not in task_lower:
        return
    if "row dimension" not in task_lower or "column dimension" not in task_lower:
        return
    if not re.search(r"\b(?:average|avg|mean)\b", task_lower) or not re.search(r"\b(?:total|sum)\b", task_lower):
        return
    output_columns = [_normalize_column_phrase(str(column)) for column in output_df.columns]
    has_aggregate_metric_column = any(
        re.search(r"(avg|average|mean|total|sum|span|diff|difference|appear)", column)
        for column in output_columns
    )
    if has_aggregate_metric_column and len(output_df) > 1:
        return
    add_block(
        report,
        "pivot_drops_named_aggregate_metrics",
        (
            "Public task asks for grouped aggregate metrics and then a row-to-column pivot, but the output appears "
            "to keep only pivot count columns. Runtime cannot accept a pivot that drops earlier named metrics."
        ),
        json.dumps(
            {
                "output_rows": int(len(output_df)),
                "output_columns": [str(column) for column in output_df.columns],
                "task_signals": ["group by", "average/avg", "total/sum", "row dimension to column dimension"],
            },
            ensure_ascii=False,
        ),
        (
            "Preserve grouped aggregate metric columns while pivoting the count dimension. If the task explicitly "
            "asks to output only pivot counts, record that public evidence; otherwise repair the final pivot shape."
        ),
    )


_EXPLICIT_EXISTENCE_FILTER_TERMS = (
    "matching records only",
    "matched records only",
    "keep only matching",
    "keep only records present",
    "keep records present",
    "inner join",
    "existence",
)


def _is_optional_lookup_payload_merge(
    *,
    task_lower: str,
    input_name: str,
    payload_columns: list[str],
    output_df: pd.DataFrame | None,
) -> bool:
    """Return true for lookup/mapping joins whose payload is not an observable output contract.

    Mapping tables are often used as intermediate normalization aids. If a final
    task later aggregates/pivots away that field and does not ask to retain all
    columns or output the lookup payload, treating the unused mapping payload as
    a blocking error creates false rejects.
    """
    if not _public_mentions_input_name(task_lower, input_name):
        return False
    if any(token in task_lower for token in ["retain all columns", "retaining all columns", "output all columns"]):
        return False
    if not any(token in task_lower for token in ["mapping relationship", "lookup", "map ", "mapped", "convert"]):
        return False
    output_columns = {
        _normalize_column_phrase(str(column))
        for column in (output_df.columns if output_df is not None else [])
    }
    for column in payload_columns:
        normalized = _normalize_column_phrase(column)
        if normalized in output_columns:
            return False
        if _task_mentions_payload_as_required_output(task_lower, normalized):
            return False
    return True


def _task_mentions_payload_as_required_output(task_lower: str, normalized_column: str) -> bool:
    if not normalized_column:
        return False
    if normalized_column in task_lower and any(
        token in task_lower for token in ["output", "write", "include", "retain", "keep", "final"]
    ):
        return True
    phrase = re.escape(normalized_column.replace("_", " "))
    underscored = re.escape(normalized_column)
    pattern = rf"(?:{phrase}|{underscored})"
    return (
        re.search(rf"\b(?:output|write|include|retain|keep)\b[^.\n]{{0,100}}\b{pattern}\b", task_lower) is not None
        or re.search(rf"\b{pattern}\b[^.\n]{{0,100}}\b(?:output|write|include|retain|keep)\b", task_lower)
        is not None
    )


def _public_single_join_keys(task_objective: str) -> list[str]:
    keys: list[str] = []
    for match in re.finditer(
        r"\b(?:join(?:ing)?|merge|merging)\s+on\s+the\s+([A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+field\b",
        task_objective,
        flags=re.IGNORECASE,
    ):
        key = match.group(1).strip(" '\"`")
        if key and not re.search(r"\b(?:and|,)\b", key, flags=re.IGNORECASE):
            keys.append(key)
    return sorted(set(keys))


def _public_retains_all_rows_from_input(task_lower: str, input_name: str) -> bool:
    stem = Path(input_name).stem.lower()
    spaced = re.sub(r"input(\d+)", r"input \1", stem)
    return (
        re.search(rf"\b(?:retain(?:ing)?|preserve|keep(?:ing)?)\s+all\s+(?:rows|records)\s+from\s+{re.escape(stem)}\b", task_lower)
        is not None
        or re.search(
            rf"\b(?:retain(?:ing)?|preserve|keep(?:ing)?)\s+all\s+(?:rows|records)\s+from\s+{re.escape(spaced)}\b",
            task_lower,
        )
        is not None
    )


def _task_explicitly_drops_column(task_text: str, column: str) -> bool:
    escaped = re.escape(column)
    return (
        re.search(rf"\b(?:delete|drop|remove)\b[^.\n]{{0,100}}\b{escaped}\b", task_text, flags=re.IGNORECASE)
        is not None
        or re.search(rf"\b{escaped}\b[^.\n]{{0,80}}\b(?:delete|drop|remove)d?\b", task_text, flags=re.IGNORECASE)
        is not None
    )


def _infer_workspace_dir(executable_script_path: str | Path) -> Path | None:
    path = Path(executable_script_path)
    for parent in [path.parent, *path.parents]:
        for directory_name in ("w", "workspace"):
            candidate = parent / directory_name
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


def _read_csv_row_count(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        return int(len(pd.read_csv(path, usecols=[0])))
    except Exception:
        try:
            return int(len(pd.read_csv(path)))
        except Exception:
            return None


def _non_key_payload_columns(columns: list[str]) -> list[str]:
    key_like = {"id", "key", "name", "rank", "year", "index"}
    payload: list[str] = []
    for column in columns:
        normalized = _normalize_column_phrase(column)
        if normalized in key_like or normalized.endswith("_id") or normalized.endswith("_key"):
            continue
        payload.append(column)
    return payload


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


def _is_merge_call(node: ast.Call) -> bool:
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "merge"
        or (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "pd"
            and node.func.attr == "merge"
        )
    )


def _merge_how(node: ast.Call) -> str:
    value = _ast_call_keyword(node, "how")
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value.lower()
    return "inner"


def _merge_right_symbols(node: ast.Call) -> list[str]:
    right: ast.AST | None = None
    if isinstance(node.func, ast.Attribute) and not (
        isinstance(node.func.value, ast.Name) and node.func.value.id == "pd"
    ):
        right = node.args[0] if node.args else None
    elif len(node.args) >= 2:
        right = node.args[1]
    return sorted(_ast_root_names(right)) if right is not None else []


def _merge_right_key_columns(node: ast.Call) -> list[str]:
    right_on = _ast_literal_string_list(_ast_call_keyword(node, "right_on"))
    if right_on:
        return right_on
    on_keys = _ast_literal_string_list(_ast_call_keyword(node, "on"))
    if on_keys:
        return on_keys
    return []


def _merge_left_key_columns(node: ast.Call) -> list[str]:
    left_on = _ast_literal_string_list(_ast_call_keyword(node, "left_on"))
    if left_on:
        return left_on
    on_keys = _ast_literal_string_list(_ast_call_keyword(node, "on"))
    if on_keys:
        return on_keys
    return []


def _merge_all_key_columns(node: ast.Call) -> list[str]:
    keys = _merge_left_key_columns(node) + _merge_right_key_columns(node)
    seen: set[str] = set()
    result: list[str] = []
    for key in keys:
        normalized = _normalize_column_phrase(key)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(key)
    return result


def _merge_right_projected_columns(node: ast.Call) -> list[str]:
    right: ast.AST | None = None
    if isinstance(node.func, ast.Attribute) and not (
        isinstance(node.func.value, ast.Name) and node.func.value.id == "pd"
    ):
        right = node.args[0] if node.args else None
    elif len(node.args) >= 2:
        right = node.args[1]
    return _projection_columns_from_ast(right)


def _merge_left_symbols(node: ast.Call) -> list[str]:
    left: ast.AST | None = None
    if isinstance(node.func, ast.Attribute) and not (
        isinstance(node.func.value, ast.Name) and node.func.value.id == "pd"
    ):
        left = node.func.value
    elif node.args:
        left = node.args[0]
    return sorted(_ast_root_names(left)) if left is not None else []


def _projection_columns_from_ast(node: ast.AST | None) -> list[str]:
    if not isinstance(node, ast.Subscript):
        return []
    return _ast_literal_string_list(node.slice)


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


def _public_mentions_input_name(task_lower: str, input_name: str) -> bool:
    stem = Path(input_name).stem.lower()
    spaced = re.sub(r"input(\d+)", r"input \1", stem)
    return stem in task_lower or spaced in task_lower


def _ast_root_names(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Subscript):
        return _ast_root_names(node.value)
    if isinstance(node, ast.Attribute):
        return _ast_root_names(node.value)
    if isinstance(node, ast.Call):
        names: set[str] = set()
        for arg in node.args:
            names.update(_ast_root_names(arg))
        return names
    if isinstance(node, (ast.List, ast.Tuple)):
        names: set[str] = set()
        for item in node.elts:
            names.update(_ast_root_names(item))
        return names
    return set()


def _column_used_after_line(lines: list[str], column: str, lineno: int) -> bool:
    if lineno <= 0:
        return False
    tail = "\n".join(lines[lineno:])
    return re.search(rf"['\"]{re.escape(column)}['\"]", tail) is not None


def _payload_columns_reach_output(payload_columns: list[str], output_df: pd.DataFrame | None) -> bool:
    """Return true when a right-table payload is observable in the final artifact.

    Some correct scripts preserve lookup payloads by carrying the full dataframe
    into ``to_csv`` rather than re-projecting literal column names after the
    merge. Static "used after merge line" checks miss that pattern, so the
    executed output schema is a safer public signal.
    """
    if output_df is None:
        return False
    output_columns = {_normalize_column_phrase(str(column)) for column in output_df.columns}
    return any(_normalize_column_phrase(column) in output_columns for column in payload_columns)


def _task_final_output_explicitly_excludes_payload(
    task_lower: str,
    payload_columns: list[str],
    output_df: pd.DataFrame | None,
) -> bool:
    """Return true when the public final projection excludes intermediate payloads.

    Some workflows ask for a left-preserving intermediate merge that retains a
    right-table payload, then later define an exact final output column list
    that drops that intermediate payload. In that case, blocking the artifact
    as "payloadless" creates false rejects: the merge payload is intentionally
    non-observable in the final artifact. This helper is deliberately narrow:
    it requires explicit final-output/projection language and an executed output
    schema whose columns also omit the payload.
    """
    if output_df is None or not payload_columns:
        return False
    if not _has_explicit_final_projection_clause(task_lower):
        return False
    output_columns = {_normalize_column_phrase(str(column)) for column in output_df.columns}
    for column in payload_columns:
        normalized = _normalize_column_phrase(column)
        if normalized in output_columns:
            return False
        if _final_projection_clause_mentions_payload(task_lower, normalized):
            return False
    return True


def _has_explicit_final_projection_clause(task_lower: str) -> bool:
    patterns = [
        r"\bfinal\s+output\s+(?:includes?|contains?|has)\s+(?:the\s+)?following\s+columns\b",
        r"\boutput(?:ting)?\s+(?:the\s+)?following\s+columns\b",
        r"\boutput\s+columns\s*:",
        r"\bfinal\s+columns\s*:",
        r"\bcolumn\s+order\s*:",
        r"\boutput\s+(?:should\s+)?(?:include|contain|have)\s+columns?\b",
        r"\b(?:arrange|reorder)\s+(?:the\s+)?columns\s+in\s+(?:the\s+)?(?:following\s+)?order\s*:",
        r"\bcolumns?\s+in\s+(?:the\s+)?(?:following\s+)?order\s*:",
    ]
    return any(re.search(pattern, task_lower) is not None for pattern in patterns)


def _final_projection_clause_mentions_payload(task_lower: str, normalized_column: str) -> bool:
    if not normalized_column:
        return False
    start = re.search(
        r"\b(?:final\s+output|output(?:ting)?|output\s+columns|final\s+columns|column\s+order|arrange\s+(?:the\s+)?columns|reorder\s+(?:the\s+)?columns|columns?\s+in\s+(?:the\s+)?(?:following\s+)?order)\b",
        task_lower,
    )
    if not start:
        return False
    tail = task_lower[start.start() : start.start() + 500]
    phrase = normalized_column.replace("_", " ")
    return normalized_column in tail or phrase in tail


def _normalize_column_phrase(text: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return re.sub(r"_+", "_", normalized)


def _infer_input_name_from_symbol(symbol: str) -> str:
    # Only conventional raw-input symbols may be inferred positionally. A
    # derived rule intermediate such as r3 is not evidence that it still has
    # the schema or payload of input3.csv.
    match = re.fullmatch(r"(?:input|df)(\d+)", symbol or "", flags=re.IGNORECASE)
    return f"input{match.group(1)}.csv" if match else ""
