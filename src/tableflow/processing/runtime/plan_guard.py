"""Static conformance and resource checks between plans and generated code."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

from .evidence_policy import (
    EvidenceClaim,
    EvidenceDisposition,
    EvidencePhase,
    EvidenceSource,
    annotate_issue,
)

from .tabular_ir import required_operation_sequence


_ACTION_ALIASES = {
    "load": "load",
    "read": "load",
    "merge": "join",
    "join": "join",
    "lookup": "join",
    "groupby": "aggregate",
    "aggregate": "aggregate",
    "summarize": "aggregate",
    "pivot": "pivot",
    "crosstab": "pivot",
    "append": "append",
    "concat_columns": "concat_columns",
    "horizontal": "concat_columns",
    "concat": "append",
    "union": "append",
    "filter": "filter",
    "sort": "sort",
    "order": "sort",
    "fill": "fill_missing",
    "impute": "fill_missing",
    "map": "map_values",
    "replace": "map_values",
    "standardize": "map_values",
    "split": "split",
    "derive": "derive",
    "calculate": "derive",
    "project": "project",
    "select": "project",
    "format": "format",
    "write": "write",
    "save": "write",
}


def _literal(node: ast.AST | None) -> Any:
    if node is None:
        return None
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return None


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _keyword(node: ast.Call, name: str, constants: dict[str, Any] | None = None) -> Any:
    for item in node.keywords:
        if item.arg == name:
            if isinstance(item.value, ast.Name) and constants and item.value.id in constants:
                return constants[item.value.id]
            return _literal(item.value)
    return None


def _static_constant_bindings(tree: ast.AST) -> dict[str, Any]:
    result: dict[str, Any] = {}
    assignments = sorted(
        [item for item in ast.walk(tree) if isinstance(item, (ast.Assign, ast.AnnAssign))],
        key=lambda item: int(getattr(item, "lineno", 0)),
    )
    for node in assignments:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        value = _literal(node.value)
        if isinstance(value, (str, int, float, bool, list, tuple)) or value is None:
            result[targets[0].id] = value
    return result


def _key_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _normalized_key_helper_lineage(script: str) -> dict[str, str]:
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return {}
    result: dict[str, str] = {}
    normalization_methods = {"strip", "lower", "upper", "casefold", "replace", "normalize"}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Subscript):
            continue
        target_column = _literal(targets[0].slice)
        if not isinstance(target_column, str):
            continue
        methods = {
            item.attr.casefold()
            for item in ast.walk(node.value)
            if isinstance(item, ast.Attribute)
        }
        if not methods.intersection(normalization_methods):
            continue
        source_columns = {
            value
            for item in ast.walk(node.value)
            if isinstance(item, ast.Subscript)
            for value in [_literal(item.slice)]
            if isinstance(value, str) and value.casefold() != target_column.casefold()
        }
        if len(source_columns) != 1:
            continue
        result[target_column.casefold()] = next(iter(source_columns)).casefold()
    return result


def _resolve_public_key_helper(key: str, helper_lineage: dict[str, str]) -> str:
    current = str(key).casefold()
    visited: set[str] = set()
    while current in helper_lineage and current not in visited:
        visited.add(current)
        current = helper_lineage[current]
    return current


def _split_fragment_postprocessing_sites(
    script: str,
    tabular_ir: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    protected: dict[str, str] = {}
    for node in (tabular_ir or {}).get("nodes") or []:
        if not isinstance(node, dict) or node.get("primary_operation") != "split":
            continue
        parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
        split = parameters.get("split") if isinstance(parameters.get("split"), dict) else {}
        if not split.get("preserve_fragment_text_exactly"):
            continue
        for column in split.get("output_columns") or node.get("columns_created") or []:
            protected[str(column).casefold()] = str(node.get("node_id") or "")
    if not protected:
        return []
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    sites: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Subscript):
            continue
        target_column = _literal(targets[0].slice)
        if not isinstance(target_column, str) or target_column.casefold() not in protected:
            continue
        methods = {
            item.attr.casefold()
            for item in ast.walk(node.value)
            if isinstance(item, ast.Attribute)
        }
        unsupported = sorted(methods.intersection({"strip", "lstrip", "rstrip"}))
        if unsupported:
            sites.append(
                {
                    "node_id": protected[target_column.casefold()],
                    "column": target_column,
                    "methods": unsupported,
                    "line": int(getattr(node, "lineno", 0)),
                }
            )
    return sites


def _derive_fragment_preprocessing_sites(
    script: str,
    tabular_ir: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    protected: dict[str, str] = {}
    for node in (tabular_ir or {}).get("nodes") or []:
        if not isinstance(node, dict):
            continue
        parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
        derive = parameters.get("derive") if isinstance(parameters.get("derive"), dict) else {}
        if not derive.get("preserve_source_fragments_exactly"):
            continue
        for column in derive.get("output_columns") or node.get("columns_created") or []:
            protected[str(column).casefold()] = str(node.get("node_id") or "")
    if not protected:
        return []
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    sites: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Subscript):
            continue
        target_column = _literal(targets[0].slice)
        if not isinstance(target_column, str) or target_column.casefold() not in protected:
            continue
        methods = {
            item.attr.casefold()
            for item in ast.walk(node.value)
            if isinstance(item, ast.Attribute)
        }
        unsupported = sorted(methods.intersection({"strip", "lstrip", "rstrip"}))
        if unsupported:
            sites.append(
                {
                    "node_id": protected[target_column.casefold()],
                    "column": target_column,
                    "methods": unsupported,
                    "line": int(getattr(node, "lineno", 0)),
                }
            )
    return sites


def _degenerate_normalization_denominators(
    script: str,
    tabular_ir: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    has_minmax_contract = any(
        isinstance(node, dict)
        and re.search(
            r"\bmin[- ]?max\b|\(\s*x\s*-\s*min\s*\)\s*/\s*\(\s*max\s*-\s*min\s*\)",
            str(node.get("source_text") or ""),
            re.IGNORECASE,
        )
        for node in (tabular_ir or {}).get("nodes") or []
    )
    if not has_minmax_contract:
        return []
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    sites: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Div):
            continue
        denominator = node.right
        if not isinstance(denominator, ast.BinOp) or not isinstance(denominator.op, ast.Sub):
            continue
        if ast.dump(denominator.left, include_attributes=False) != ast.dump(
            denominator.right,
            include_attributes=False,
        ):
            continue
        sites.append(
            {
                "line": int(getattr(node, "lineno", 0)),
                "denominator": ast.unparse(denominator),
            }
        )
    return sites


_STATISTIC_METHODS = {"median", "mean", "quantile", "std", "var", "average"}
_INTEGER_DTYPE_NAMES = {
    "int",
    "integer",
    "int8",
    "int16",
    "int32",
    "int64",
    "uint8",
    "uint16",
    "uint32",
    "uint64",
}


def _keyword_node(node: ast.Call, name: str) -> ast.AST | None:
    for item in node.keywords:
        if item.arg == name:
            return item.value
    return None


def _public_ir_nodes(tabular_ir: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [
        node
        for node in (tabular_ir or {}).get("nodes") or []
        if isinstance(node, dict)
    ]


def _node_operations(node: dict[str, Any]) -> set[str]:
    return {
        str(item).casefold()
        for item in (node.get("operations") or [node.get("primary_operation")])
        if str(item)
    }


def _public_requests_integer_statistic(
    statistic: str,
    tabular_ir: dict[str, Any] | None,
) -> bool:
    integer_request = re.compile(
        r"\b(?:u?int(?:eger|8|16|32|64)?|whole[-\s]+number|nearest\s+whole|zero\s+decimal|0\s+decimal|"
        r"truncate|truncation|floor|ceiling|ceil)\b",
        flags=re.IGNORECASE,
    )
    for node in _public_ir_nodes(tabular_ir):
        text = " ".join(
            [str(node.get("source_text") or ""), *[str(item) for item in node.get("public_evidence") or []]]
        )
        if statistic in text.casefold() and integer_request.search(text):
            return True
    return False


def _statistic_methods_in_expression(node: ast.AST, statistic_names: dict[str, set[str]]) -> set[str]:
    methods = {
        item.func.attr.casefold()
        for item in ast.walk(node)
        if isinstance(item, ast.Call)
        and isinstance(item.func, ast.Attribute)
        and item.func.attr.casefold() in _STATISTIC_METHODS
    }
    for item in ast.walk(node):
        if isinstance(item, ast.Name):
            methods.update(statistic_names.get(item.id, set()))
    return methods


def _integer_cast_kind(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name) and node.func.id.casefold() in _INTEGER_DTYPE_NAMES:
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        if node.func.attr.casefold() in _INTEGER_DTYPE_NAMES:
            return node.func.attr
        if node.func.attr == "astype" and node.args:
            dtype = _literal(node.args[0])
            if isinstance(node.args[0], ast.Name):
                dtype = node.args[0].id
            elif isinstance(node.args[0], ast.Attribute):
                dtype = node.args[0].attr
            normalized = str(dtype or "").casefold().replace("numpy.", "").replace("np.", "")
            if normalized in _INTEGER_DTYPE_NAMES or re.fullmatch(r"u?int\d*", normalized):
                return f"astype({dtype})"
    return ""


def _statistic_integer_narrowing_sites(
    script: str,
    tabular_ir: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    statistic_names: dict[str, set[str]] = {}
    assignments = sorted(
        [item for item in ast.walk(tree) if isinstance(item, (ast.Assign, ast.AnnAssign))],
        key=lambda item: int(getattr(item, "lineno", 0)),
    )
    for node in assignments:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        methods = _statistic_methods_in_expression(node.value, statistic_names)
        for target in targets:
            if isinstance(target, ast.Name):
                if methods:
                    statistic_names[target.id] = set(methods)
                else:
                    statistic_names.pop(target.id, None)

    sites: list[dict[str, Any]] = []
    for call in [item for item in ast.walk(tree) if isinstance(item, ast.Call)]:
        cast = _integer_cast_kind(call)
        if not cast:
            continue
        cast_input: ast.AST | None
        if isinstance(call.func, ast.Attribute) and call.func.attr == "astype":
            cast_input = call.func.value
        else:
            cast_input = call.args[0] if call.args else None
        if cast_input is None:
            continue
        statistics = _statistic_methods_in_expression(cast_input, statistic_names)
        for statistic in sorted(statistics):
            if _public_requests_integer_statistic(statistic, tabular_ir):
                continue
            sites.append(
                {
                    "line": int(getattr(call, "lineno", 0)),
                    "cast": cast,
                    "statistic": statistic,
                }
            )
    return sites


def _assignment_values(tree: ast.AST) -> dict[str, list[tuple[int, ast.AST]]]:
    result: dict[str, list[tuple[int, ast.AST]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                result.setdefault(target.id, []).append((int(getattr(node, "lineno", 0)), node.value))
    for values in result.values():
        values.sort(key=lambda item: item[0])
    return result


def _frame_projection(
    node: ast.AST,
    assignments: dict[str, list[tuple[int, ast.AST]]],
    before_line: int,
    seen: set[str] | None = None,
) -> dict[str, Any] | None:
    visited = set(seen or set())
    if isinstance(node, ast.Name):
        if node.id in visited:
            return {"root": node.id, "columns": None, "excluded": set()}
        previous = [item for item in assignments.get(node.id, []) if item[0] < before_line]
        if previous:
            visited.add(node.id)
            resolved = _frame_projection(previous[-1][1], assignments, previous[-1][0], visited)
            if resolved:
                return resolved
        return {"root": node.id, "columns": None, "excluded": set()}
    if isinstance(node, ast.Subscript):
        base = _frame_projection(node.value, assignments, before_line, visited)
        columns = _key_list(_literal(node.slice))
        if base and columns:
            return {"root": base["root"], "columns": set(columns), "excluded": set()}
        return base
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr not in {"copy", "reset_index", "sort_values", "drop", "reindex"}:
            return None
        base = _frame_projection(node.func.value, assignments, before_line, visited)
        if not base:
            return None
        if node.func.attr in {"copy", "reset_index", "sort_values"}:
            return base
        if node.func.attr == "drop":
            dropped = set(_key_list(_keyword(node, "columns")))
            if base["columns"] is None:
                return {
                    "root": base["root"],
                    "columns": None,
                    "excluded": set(base["excluded"]) | dropped,
                }
            return {
                "root": base["root"],
                "columns": set(base["columns"]) - dropped,
                "excluded": set(),
            }
        if node.func.attr == "reindex":
            columns = _key_list(_keyword(node, "columns"))
            if columns:
                return {"root": base["root"], "columns": set(columns), "excluded": set()}
        return base
    return None


def _projection_overlap(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    if left["root"] != right["root"]:
        return []
    left_columns = left["columns"]
    right_columns = right["columns"]
    if left_columns is not None and right_columns is not None:
        return sorted(set(left_columns).intersection(right_columns))
    if left_columns is not None:
        return sorted(set(left_columns) - set(right["excluded"]))
    if right_columns is not None:
        return sorted(set(right_columns) - set(left["excluded"]))
    return ["<all shared source columns>"]


def _concat_duplicate_column_sites(script: str) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    assignments = _assignment_values(tree)
    sites: list[dict[str, Any]] = []
    calls = sorted(
        [item for item in ast.walk(tree) if isinstance(item, ast.Call)],
        key=lambda item: int(getattr(item, "lineno", 0)),
    )
    for call in calls:
        if not (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "concat"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "pd"
            and call.args
            and isinstance(call.args[0], (ast.List, ast.Tuple))
        ):
            continue
        axis = _keyword(call, "axis")
        if axis is None and len(call.args) > 1:
            axis = _literal(call.args[1])
        if axis not in {1, "columns"} or _keyword_node(call, "keys") is not None:
            continue
        line = int(getattr(call, "lineno", 0))
        projections = [
            _frame_projection(item, assignments, line)
            for item in call.args[0].elts
        ]
        overlaps: list[dict[str, Any]] = []
        for left_index, left in enumerate(projections):
            if not left:
                continue
            for right_index in range(left_index + 1, len(projections)):
                right = projections[right_index]
                if not right:
                    continue
                columns = _projection_overlap(left, right)
                if columns:
                    overlaps.append(
                        {
                            "left_component": left_index,
                            "right_component": right_index,
                            "source_root": left["root"],
                            "overlapping_columns": columns,
                        }
                    )
        if overlaps:
            sites.append({"line": line, "overlaps": overlaps})
    return sites


def _split_expand_call(node: ast.AST) -> ast.Call | None:
    for item in ast.walk(node):
        if not (
            isinstance(item, ast.Call)
            and isinstance(item.func, ast.Attribute)
            and item.func.attr in {"split", "rsplit"}
        ):
            continue
        if _keyword(item, "expand") is True:
            return item
    return None


def _range_width(node: ast.AST | None) -> int:
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "range"
        and node.args
    ):
        return 0
    value = _literal(node.args[-1])
    return int(value) if isinstance(value, int) and value > 0 else 0


def _split_access(node: ast.Subscript, frame: str) -> int | None:
    if isinstance(node.value, ast.Name) and node.value.id == frame:
        value = _literal(node.slice)
        return value if isinstance(value, int) and value >= 0 else None
    if (
        isinstance(node.value, ast.Attribute)
        and node.value.attr == "iloc"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == frame
        and isinstance(node.slice, ast.Tuple)
        and len(node.slice.elts) >= 2
    ):
        value = _literal(node.slice.elts[1])
        return value if isinstance(value, int) and value >= 0 else None
    return None


def _split_expand_alignment_sites(script: str) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    split_frames: dict[str, int] = {}
    initial_widths: dict[str, int] = {}
    padding: dict[str, list[tuple[int, int]]] = {}
    direct_sites: list[dict[str, Any]] = []
    assignments = sorted(
        [item for item in ast.walk(tree) if isinstance(item, (ast.Assign, ast.AnnAssign))],
        key=lambda item: int(getattr(item, "lineno", 0)),
    )
    for node in assignments:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        line = int(getattr(node, "lineno", 0))
        split_call = _split_expand_call(node.value)
        if split_call:
            for target in targets:
                if isinstance(target, ast.Name):
                    split_frames[target.id] = line
                    initial_widths[target.id] = max(
                        [
                            _range_width(_keyword_node(call, "columns"))
                            for call in ast.walk(node.value)
                            if isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Attribute)
                            and call.func.attr == "reindex"
                        ]
                        or [1]
                    )
                elif isinstance(target, ast.Subscript):
                    width = len(_key_list(_literal(target.slice)))
                    if width > 1 and not (
                        isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Attribute)
                        and node.value.func.attr == "reindex"
                    ):
                        direct_sites.append({"line": line, "required_width": width, "frame": "<direct split>"})
        for target in targets:
            if not isinstance(target, ast.Name) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            for inner in [item for item in ast.walk(call) if isinstance(item, ast.Call)]:
                if not (
                    isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "reindex"
                    and isinstance(inner.func.value, ast.Name)
                    and inner.func.value.id == target.id
                ):
                    continue
                width = _range_width(_keyword_node(inner, "columns"))
                if width:
                    padding.setdefault(target.id, []).append((line, width))

    sites = list(direct_sites)
    for frame, split_line in split_frames.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Subscript) or not isinstance(node.ctx, ast.Load):
                continue
            index = _split_access(node, frame)
            access_line = int(getattr(node, "lineno", 0))
            if index is None or index < 1 or access_line <= split_line:
                continue
            required_width = index + 1
            available = max(
                [width for line, width in padding.get(frame, []) if split_line < line < access_line]
                or [initial_widths.get(frame, 1)]
            )
            if available < required_width:
                sites.append(
                    {
                        "line": access_line,
                        "split_line": split_line,
                        "frame": frame,
                        "required_width": required_width,
                    }
                )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Subscript) or not isinstance(node.ctx, ast.Load):
            continue
        if not _split_expand_call(node.value):
            continue
        index = _literal(node.slice)
        if isinstance(index, int) and index >= 1:
            sites.append(
                {
                    "line": int(getattr(node, "lineno", 0)),
                    "frame": "<direct split>",
                    "required_width": index + 1,
                }
            )
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[int, str, int]] = set()
    for site in sites:
        key = (int(site.get("line") or 0), str(site.get("frame") or ""), int(site.get("required_width") or 0))
        if key not in seen:
            seen.add(key)
            deduped.append(site)
    return deduped


def _public_pivot_contracts(tabular_ir: dict[str, Any] | None) -> list[dict[str, str]]:
    contracts: list[dict[str, str]] = []
    row_patterns = (
        r"\bwith\s+(?P<value>[A-Za-z_]\w*)\s+as\s+(?:the\s+)?row\s+index\b",
        r"\brow\s+index\s+(?:is|=)\s*(?P<value>[A-Za-z_]\w*)\b",
    )
    column_patterns = (
        r"\b(?P<value>[A-Za-z_]\w*)\s+as\s+(?:the\s+)?column\s+index\b",
        r"\bcolumn\s+index\s+(?:is|=)\s*(?P<value>[A-Za-z_]\w*)\b",
    )
    for node in _public_ir_nodes(tabular_ir):
        if "pivot" not in _node_operations(node):
            continue
        text = str(node.get("source_text") or "")
        row = next(
            (
                match.group("value")
                for pattern in row_patterns
                for match in [re.search(pattern, text, flags=re.IGNORECASE)]
                if match
            ),
            "",
        )
        column = next(
            (
                match.group("value")
                for pattern in column_patterns
                for match in [re.search(pattern, text, flags=re.IGNORECASE)]
                if match
            ),
            "",
        )
        if row:
            contracts.append(
                {
                    "node_id": str(node.get("node_id") or ""),
                    "row_index": row,
                    "column_index": column,
                }
            )
    return contracts


def _pivot_call(node: ast.AST) -> tuple[ast.Call | None, bool, bool]:
    materialized = False
    dropped = False
    current = node
    while isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
        if current.func.attr == "reset_index":
            materialized = True
            dropped = _keyword(current, "drop") is True
            current = current.func.value
            continue
        if current.func.attr in {"copy", "sort_values", "rename_axis"}:
            current = current.func.value
            continue
        if current.func.attr in {"pivot", "pivot_table"}:
            return current, materialized, dropped
        break
    return None, materialized, dropped


def _pivot_projection_sites(script: str, tabular_ir: dict[str, Any] | None) -> list[dict[str, Any]]:
    contracts = _public_pivot_contracts(tabular_ir)
    if not contracts:
        return []
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    states: dict[str, dict[str, Any]] = {}
    sites: list[dict[str, Any]] = []
    statements = sorted(
        [item for item in ast.walk(tree) if isinstance(item, (ast.Assign, ast.AnnAssign, ast.Expr))],
        key=lambda item: int(getattr(item, "lineno", 0)),
    )
    for statement in statements:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            if (
                isinstance(call.func, ast.Attribute)
                and call.func.attr == "reset_index"
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id in states
                and _keyword(call, "inplace") is True
            ):
                states[call.func.value.id] = {
                    **states[call.func.value.id],
                    "materialized": True,
                    "dropped": _keyword(call, "drop") is True,
                }
            continue
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
            continue
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        target_names = [target.id for target in targets if isinstance(target, ast.Name)]
        if not target_names:
            continue
        value = statement.value
        pivot, materialized, dropped = _pivot_call(value)
        if pivot:
            actual_row = _key_list(_keyword(pivot, "index"))
            contract = next(
                (item for item in contracts if not actual_row or item["row_index"].casefold() in {v.casefold() for v in actual_row}),
                contracts[0],
            )
            if actual_row and contract["row_index"].casefold() not in {value.casefold() for value in actual_row}:
                sites.append(
                    {
                        "code": "pivot_public_row_index_mismatch",
                        "line": int(getattr(pivot, "lineno", 0)),
                        "node_id": contract["node_id"],
                        "expected_row_index": contract["row_index"],
                        "observed_row_index": actual_row,
                    }
                )
            state = {
                "node_id": contract["node_id"],
                "row_index": contract["row_index"],
                "materialized": materialized,
                "dropped": dropped,
                "projection": None,
                "pivot_line": int(getattr(pivot, "lineno", 0)),
            }
            for target in target_names:
                states[target] = dict(state)
            continue
        if isinstance(value, ast.Name) and value.id in states:
            for target in target_names:
                states[target] = dict(states[value.id])
            continue
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "reset_index"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id in states
        ):
            state = {
                **states[value.func.value.id],
                "materialized": True,
                "dropped": _keyword(value, "drop") is True,
            }
            for target in target_names:
                states[target] = dict(state)
            continue
        if isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name) and value.value.id in states:
            projection = _key_list(_literal(value.slice))
            state = {**states[value.value.id], "projection": projection or None}
            for target in target_names:
                states[target] = dict(state)

    for call in [item for item in ast.walk(tree) if isinstance(item, ast.Call)]:
        if not (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "to_csv"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in states
        ):
            continue
        state = states[call.func.value.id]
        writes_index = _keyword(call, "index") is not False
        row = str(state["row_index"])
        projection = [str(item) for item in state.get("projection") or []]
        if state.get("dropped") or (state.get("materialized") and projection and row not in projection):
            sites.append(
                {
                    "code": "pivot_row_dimension_dropped_from_projection",
                    "line": int(getattr(call, "lineno", 0)),
                    "node_id": state["node_id"],
                    "row_index": row,
                    "projection": projection,
                }
            )
        elif not state.get("materialized") and not writes_index:
            sites.append(
                {
                    "code": "pivot_row_dimension_dropped_from_projection",
                    "line": int(getattr(call, "lineno", 0)),
                    "node_id": state["node_id"],
                    "row_index": row,
                    "projection": [],
                }
            )
    return sites


def _prior_sort_preservation_sites(script: str, tabular_ir: dict[str, Any] | None) -> list[dict[str, Any]]:
    contracts: list[dict[str, Any]] = []
    for node in _public_ir_nodes(tabular_ir):
        if "sort" not in _node_operations(node):
            continue
        parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
        sort = parameters.get("sort") if isinstance(parameters.get("sort"), dict) else {}
        text = str(node.get("source_text") or "")
        explicit_preservation = re.search(
            r"\b(?:preserv|maintain|keep|retain)\w*\b[^.\n]{0,80}\b(?:prior|previous|existing|original|tie)\w*\b[^.\n]{0,40}\b(?:sort|order)",
            text,
            flags=re.IGNORECASE,
        )
        if not sort.get("stable_ties_required") and not explicit_preservation:
            continue
        columns = [str(item) for item in sort.get("columns_in_public_order") or [] if str(item)]
        if columns:
            contracts.append({"node_id": str(node.get("node_id") or ""), "columns": columns})
    if not contracts:
        return []
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    sites: list[dict[str, Any]] = []
    for call in [item for item in ast.walk(tree) if isinstance(item, ast.Call)]:
        if not isinstance(call.func, ast.Attribute) or call.func.attr != "sort_values":
            continue
        observed = _key_list(_keyword(call, "by"))
        if not observed and call.args:
            observed = _key_list(_literal(call.args[0]))
        contract = next((item for item in contracts if item["columns"] == observed), None)
        if not contract:
            continue
        kind = str(_keyword(call, "kind") or "").casefold()
        if kind not in {"mergesort", "stable"}:
            sites.append(
                {
                    "line": int(getattr(call, "lineno", 0)),
                    "node_id": contract["node_id"],
                    "columns": observed,
                    "observed_kind": kind or "default_unstable",
                }
            )
    return sites


def _operation_plan_lifecycle_gaps(operation_plan: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    required_by_operation = {
        "concat_columns": ("output_projection", "column_collision_policy", "ordering_after"),
        "split": ("output_projection", "split_width_policy", "ordering_after"),
        "aggregate": ("row_grain_after", "output_projection", "ordering_after", "dtype_policy"),
        "pivot": ("row_grain_after", "output_projection", "ordering_after", "dtype_policy"),
        "sort": ("ordering_after",),
        "project": ("output_projection",),
    }
    for index, item in enumerate(operation_plan or []):
        if not isinstance(item, dict):
            continue
        operation = str(item.get("operation") or "").casefold()
        required_fields = required_by_operation.get(operation, ())
        missing = [field for field in required_fields if item.get(field) is None or item.get(field) == "" or item.get(field) == []]
        if missing:
            gaps.append(
                {
                    "step": item.get("step", index + 1),
                    "node_id": item.get("node_id") or "",
                    "operation": operation,
                    "missing_fields": missing,
                }
            )
    return gaps


def _operation_plan_projection_mismatches(
    operation_plan: list[dict[str, Any]] | None,
    optimizer_plan: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    expected_by_node: dict[str, list[str]] = {}
    for node in (optimizer_plan or {}).get("logical_plan") or []:
        if not isinstance(node, dict):
            continue
        operation = str(node.get("logical_operator") or "").casefold()
        if operation not in {"aggregate", "pivot"}:
            continue
        schema = node.get("schema_contract") if isinstance(node.get("schema_contract"), dict) else {}
        expected = [str(item) for item in schema.get("ordered_schema_after") or [] if str(item)]
        if expected:
            expected_by_node[str(node.get("node_id") or "")] = expected
    mismatches: list[dict[str, Any]] = []
    wildcard_terms = {"*", "all", "all_columns", "current_columns", "dynamic_columns"}
    for index, item in enumerate(operation_plan or []):
        if not isinstance(item, dict):
            continue
        node_id = str(item.get("node_id") or "")
        expected = expected_by_node.get(node_id)
        projection = item.get("output_projection")
        if not expected or not isinstance(projection, (list, tuple)) or not projection:
            continue
        normalized = {str(value).strip().casefold() for value in projection if str(value).strip()}
        if normalized.intersection(wildcard_terms) or any("dynamic" in value for value in normalized):
            continue
        missing = [column for column in expected if column.casefold() not in normalized]
        if missing:
            mismatches.append(
                {
                    "step": item.get("step", index + 1),
                    "node_id": node_id,
                    "operation": str(item.get("operation") or ""),
                    "declared_output_projection": [str(value) for value in projection],
                    "public_expected_projection": expected,
                    "missing_columns": missing,
                }
            )
    return mismatches


def _script_operations(script: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    try:
        tree = ast.parse(script)
    except SyntaxError as exc:
        return [], [], f"SyntaxError: {exc}"
    operations: list[dict[str, Any]] = []
    merges: list[dict[str, Any]] = []
    lineage = _build_symbol_lineage(tree)
    constants = _static_constant_bindings(tree)
    call_to_operation = {
        "read_csv": "load",
        "read_excel": "load",
        "load_workbook": "load",
        "merge": "join",
        "groupby": "aggregate",
        "agg": "aggregate",
        "pivot": "pivot",
        "pivot_table": "pivot",
        "crosstab": "pivot",
        "unstack": "pivot",
        "fillna": "fill_missing",
        "map": "map_values",
        "replace": "map_values",
        "split": "split",
        "sort_values": "sort",
        "drop": "project",
        "to_csv": "write",
        "to_excel": "write",
        "save": "write",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name == "concat":
            axis = _keyword(node, "axis", constants)
            operation = "concat_columns" if axis in {1, "columns"} else "append"
        else:
            operation = call_to_operation.get(name)
        if operation:
            operations.append({"operation": operation, "call": name, "line": int(getattr(node, "lineno", 0))})
        if name != "merge":
            continue
        left_operand, right_operand = _merge_operand_nodes(node)
        left_symbols, right_symbols = _merge_operand_symbols(node)
        on = _key_list(_keyword(node, "on", constants))
        left_on = _key_list(_keyword(node, "left_on", constants)) or on
        right_on = _key_list(_keyword(node, "right_on", constants)) or on
        how = _keyword(node, "how", constants) or "inner"
        suffixes = _keyword(node, "suffixes", constants)
        merges.append(
            {
                "line": int(getattr(node, "lineno", 0)),
                "left_on": left_on,
                "right_on": right_on,
                "how": str(how),
                "validate": str(_keyword(node, "validate", constants) or ""),
                "left_symbols": sorted(left_symbols),
                "right_symbols": sorted(right_symbols),
                "left_inputs": sorted({item for symbol in left_symbols for item in lineage.get(symbol, set())}),
                "right_inputs": sorted({item for symbol in right_symbols for item in lineage.get(symbol, set())}),
                "left_projected_columns": _projected_columns(left_operand),
                "right_projected_columns": _projected_columns(right_operand),
                "suffixes": list(suffixes) if isinstance(suffixes, (list, tuple)) else [],
            }
        )
    sql_operations, sql_merges = _duckdb_sql_operations(tree)
    operations.extend(sql_operations)
    merges.extend(sql_merges)
    operations.sort(key=lambda item: item["line"])
    merges.sort(key=lambda item: item["line"])
    return operations, merges, None


def _canonical_source_projection_omissions(
    merges: list[dict[str, Any]],
    optimizer_plan: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    omissions: list[dict[str, Any]] = []
    for node in (optimizer_plan or {}).get("logical_plan") or []:
        if not isinstance(node, dict):
            continue
        physical = node.get("physical_plan") if isinstance(node.get("physical_plan"), dict) else {}
        contract = physical.get("overlap_resolution_contract")
        if not isinstance(contract, dict):
            schema = node.get("schema_contract") if isinstance(node.get("schema_contract"), dict) else {}
            contract = schema.get("overlap_resolution_contract") if isinstance(schema.get("overlap_resolution_contract"), dict) else {}
        for binding in contract.get("bindings") or []:
            if not isinstance(binding, dict):
                continue
            recommended = binding.get("recommended_canonical_source")
            if not isinstance(recommended, dict):
                continue
            source_input = str(recommended.get("input") or "").casefold()
            source_column = str(recommended.get("column") or binding.get("semantic_column") or "")
            candidate_inputs = {
                str(item.get("input") or "").casefold()
                for item in binding.get("candidates") or []
                if isinstance(item, dict)
            }
            other_inputs = candidate_inputs - {source_input, ""}
            if not source_input or not source_column or not other_inputs:
                continue
            for merge in merges:
                left_inputs = {str(item).casefold() for item in merge.get("left_inputs") or []}
                right_inputs = {str(item).casefold() for item in merge.get("right_inputs") or []}
                projected: list[str] = []
                if source_input in left_inputs and right_inputs.intersection(other_inputs):
                    projected = [str(item) for item in merge.get("left_projected_columns") or []]
                elif source_input in right_inputs and left_inputs.intersection(other_inputs):
                    projected = [str(item) for item in merge.get("right_projected_columns") or []]
                else:
                    continue
                if projected and source_column.casefold() not in {item.casefold() for item in projected}:
                    omissions.append(
                        {
                            "node_id": str(node.get("node_id") or ""),
                            "line": int(merge.get("line") or 0),
                            "semantic_column": str(binding.get("semantic_column") or source_column),
                            "recommended_source": {"input": source_input, "column": source_column},
                            "projected_columns": projected,
                        }
                    )
                break
    return omissions


def _canonical_source_binding_omissions(
    script: str,
    merges: list[dict[str, Any]],
    optimizer_plan: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    omissions: list[dict[str, Any]] = []
    lines = script.splitlines()
    for node in (optimizer_plan or {}).get("logical_plan") or []:
        if not isinstance(node, dict):
            continue
        physical = node.get("physical_plan") if isinstance(node.get("physical_plan"), dict) else {}
        contract = physical.get("overlap_resolution_contract")
        if not isinstance(contract, dict):
            schema = node.get("schema_contract") if isinstance(node.get("schema_contract"), dict) else {}
            contract = schema.get("overlap_resolution_contract") if isinstance(schema.get("overlap_resolution_contract"), dict) else {}
        for binding in contract.get("bindings") or []:
            if not isinstance(binding, dict):
                continue
            recommended = binding.get("recommended_canonical_source")
            if not isinstance(recommended, dict):
                continue
            source_input = str(recommended.get("input") or "").casefold()
            source_column = str(recommended.get("column") or binding.get("semantic_column") or "")
            candidate_inputs = {
                str(item.get("input") or "").casefold()
                for item in binding.get("candidates") or []
                if isinstance(item, dict)
            }
            other_inputs = candidate_inputs - {source_input, ""}
            if not source_input or not source_column or not other_inputs:
                continue
            for merge in merges:
                left_inputs = {str(item).casefold() for item in merge.get("left_inputs") or []}
                right_inputs = {str(item).casefold() for item in merge.get("right_inputs") or []}
                source_side = ""
                if source_input in left_inputs and right_inputs.intersection(other_inputs):
                    source_side = "left"
                elif source_input in right_inputs and left_inputs.intersection(other_inputs):
                    source_side = "right"
                else:
                    continue
                join_keys = {
                    str(item).casefold()
                    for item in (merge.get("left_on") or []) + (merge.get("right_on") or [])
                }
                if source_column.casefold() in join_keys:
                    break
                suffixes = [str(item) for item in merge.get("suffixes") or []]
                if len(suffixes) != 2:
                    break
                suffix = suffixes[0] if source_side == "left" else suffixes[1]
                if not suffix:
                    break
                expected_column = f"{source_column}{suffix}"
                remaining = "\n".join(lines[int(merge.get("line") or 0) :])
                if not re.search(
                    rf"['\"]{re.escape(expected_column)}['\"]",
                    remaining,
                    re.IGNORECASE,
                ):
                    omissions.append(
                        {
                            "node_id": str(node.get("node_id") or ""),
                            "line": int(merge.get("line") or 0),
                            "semantic_column": str(binding.get("semantic_column") or source_column),
                            "recommended_source": {"input": source_input, "column": source_column},
                            "expected_merged_column": expected_column,
                        }
                    )
                break
    return omissions


_SQL_IDENTIFIER = r'(?:[A-Za-z_][A-Za-z0-9_$]*|"[^"]+"|`[^`]+`|\[[^\]]+\])'
_SQL_COLUMN_EQUALITY_RE = re.compile(
    rf"(?:{_SQL_IDENTIFIER}\s*\.\s*)?(?P<left>{_SQL_IDENTIFIER})\s*=\s*"
    rf"(?:{_SQL_IDENTIFIER}\s*\.\s*)?(?P<right>{_SQL_IDENTIFIER})",
    re.IGNORECASE,
)
_SQL_JOIN_RE = re.compile(
    rf"\b(?:(?P<how>left|right|full|inner|cross)\s+(?:outer\s+)?)?join\s+"
    rf"{_SQL_IDENTIFIER}(?:\s*\.\s*{_SQL_IDENTIFIER})*"
    rf"(?:\s+(?:as\s+)?{_SQL_IDENTIFIER})?\s+on\s+(?P<condition>.*?)"
    rf"(?=\b(?:(?:left|right|full|inner|cross)\s+(?:outer\s+)?|)join\b|"
    rf"\b(?:where|group\s+by|order\s+by|qualify|having|limit|union)\b|$)",
    re.IGNORECASE | re.DOTALL,
)


def _unquote_sql_identifier(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and ((text[0], text[-1]) in {("\"", "\""), ("`", "`"), ("[", "]")}):
        return text[1:-1]
    return text


def _duckdb_sql_operations(tree: ast.AST) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract relational operators from static SQL passed to DuckDB.

    Generated scripts commonly keep SQL in triple-quoted constants, so Python
    AST call inspection alone cannot see their logical operators.  This parser
    intentionally handles only validation facts: operator presence, join type,
    and equality keys.  It does not rewrite or execute SQL.
    """

    operations: list[dict[str, Any]] = []
    merges: list[dict[str, Any]] = []
    operation_patterns = (
        ("join", r"\bjoin\b"),
        ("aggregate", r"\bgroup\s+by\b"),
        ("pivot", r"\bpivot\b"),
        ("append", r"\bunion(?:\s+all)?\b"),
        ("filter", r"\bwhere\b"),
        ("sort", r"\border\s+by\b"),
        ("project", r"\bselect\b"),
        ("load", r"\bread_(?:csv|parquet|json)(?:_auto)?\s*\("),
        ("write", r"\bcopy\s*\(.*?\bto\b"),
    )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        sql = node.value
        if not re.search(r"\b(?:select|with|copy|create\s+(?:or\s+replace\s+)?(?:table|view))\b", sql, re.IGNORECASE):
            continue
        line = int(getattr(node, "lineno", 0))
        for operation, pattern in operation_patterns:
            if re.search(pattern, sql, re.IGNORECASE | re.DOTALL):
                operations.append(
                    {
                        "operation": operation,
                        "call": "duckdb_sql",
                        "line": line,
                        "engine": "duckdb_sql",
                    }
                )
        for match in _SQL_JOIN_RE.finditer(sql):
            pairs = [
                (_unquote_sql_identifier(item.group("left")), _unquote_sql_identifier(item.group("right")))
                for item in _SQL_COLUMN_EQUALITY_RE.finditer(match.group("condition") or "")
            ]
            if not pairs:
                continue
            merges.append(
                {
                    "line": line,
                    "left_on": [left for left, _ in pairs],
                    "right_on": [right for _, right in pairs],
                    "how": str(match.group("how") or "inner").casefold(),
                    "validate": "",
                    "left_symbols": [],
                    "right_symbols": [],
                    "left_inputs": [],
                    "right_inputs": [],
                    "engine": "duckdb_sql",
                }
            )
    return operations, merges


def _script_uses_duckdb(script: str) -> bool:
    return bool(
        re.search(r"^\s*(?:import\s+duckdb|from\s+duckdb\s+import)\b", script, re.IGNORECASE | re.MULTILINE)
        or re.search(r"\bduckdb\s*\.", script, re.IGNORECASE)
    )


def _root_names(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}


def _input_name_from_read(node: ast.AST) -> str:
    if not isinstance(node, ast.Call) or _call_name(node) not in {"read_csv", "read_excel"}:
        return ""
    for arg in node.args:
        value = _literal(arg)
        if isinstance(value, str):
            match = re.search(r"\b(input\d+)\.(?:csv|xlsx|xlsm|xls)\b", value, re.IGNORECASE)
            if match:
                return match.group(1).casefold()
    # os.path.join(input_dir, 'inputN.csv') keeps the filename as a nested
    # literal, so inspect all constants in the call tree.
    for item in ast.walk(node):
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            match = re.search(r"\b(input\d+)\.(?:csv|xlsx|xlsm|xls)\b", item.value, re.IGNORECASE)
            if match:
                return match.group(1).casefold()
    return ""


def _build_symbol_lineage(tree: ast.AST) -> dict[str, set[str]]:
    lineage: dict[str, set[str]] = {}
    assignments = sorted(
        [item for item in ast.walk(tree) if isinstance(item, (ast.Assign, ast.AnnAssign))],
        key=lambda item: int(getattr(item, "lineno", 0)),
    )
    for node in assignments:
        value = node.value
        direct_input = _input_name_from_read(value)
        sources: set[str] = {direct_input} if direct_input else set()
        for symbol in _root_names(value):
            if symbol in lineage:
                sources.update(lineage[symbol])
            else:
                match = re.fullmatch(r"input(\d+)", symbol, re.IGNORECASE)
                if match:
                    sources.add(f"input{match.group(1)}")
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            for name in _root_names(target):
                lineage[name] = set(sources)
    return lineage


def _merge_operand_nodes(node: ast.Call) -> tuple[ast.AST | None, ast.AST | None]:
    if isinstance(node.func, ast.Attribute) and not (
        isinstance(node.func.value, ast.Name) and node.func.value.id == "pd"
    ):
        left = node.func.value
        right = node.args[0] if node.args else None
    else:
        left = node.args[0] if node.args else None
        right = node.args[1] if len(node.args) > 1 else None
    return left, right


def _merge_operand_symbols(node: ast.Call) -> tuple[set[str], set[str]]:
    left, right = _merge_operand_nodes(node)
    return _root_names(left), _root_names(right)


def _projected_columns(node: ast.AST | None) -> list[str]:
    if not isinstance(node, ast.Subscript):
        return []
    return _key_list(_literal(node.slice))


def _normalized_model_actions(operation_plan: list[dict[str, Any]] | None) -> list[str]:
    result: list[str] = []
    for item in operation_plan or []:
        if not isinstance(item, dict):
            continue
        text = " ".join(
            str(item.get(key) or "")
            for key in ("action", "operation", "physical_implementation", "why")
        ).casefold()
        for token, normalized in _ACTION_ALIASES.items():
            if token in text and normalized not in result:
                result.append(normalized)
    return result


def _grounded_graph_actions(operation_plan: list[dict[str, Any]] | None) -> list[str]:
    """Normalize only the graph's typed action field, never free-form rationale."""

    result: list[str] = []
    for item in operation_plan or []:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("operation") or item.get("action") or "").casefold()
        normalized = next(
            (
                value
                for token, value in _ACTION_ALIASES.items()
                if re.search(rf"\b{re.escape(token)}\b", raw)
            ),
            "",
        )
        if normalized and normalized not in result:
            result.append(normalized)
    return result


def _critical_relationships(optimizer_plan: dict[str, Any] | None) -> list[dict[str, Any]]:
    raw = optimizer_plan if isinstance(optimizer_plan, dict) else {}
    selected: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    rejected: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for node in raw.get("logical_plan") or []:
        if not isinstance(node, dict):
            continue
        for candidate in node.get("join_candidates") or []:
            if not isinstance(candidate, dict):
                continue
            risk = candidate.get("risk") if isinstance(candidate.get("risk"), dict) else {}
            if risk.get("level") in {"high", "critical"}:
                selected[_candidate_identity(candidate)] = candidate
        for candidate in node.get("rejected_join_candidates") or []:
            if not isinstance(candidate, dict):
                continue
            risk = candidate.get("risk") if isinstance(candidate.get("risk"), dict) else {}
            if risk.get("level") in {"high", "critical"}:
                rejected.setdefault(_candidate_identity(candidate), candidate)
    # If the same public key pair is selected for its actual IR node and
    # rejected for an unrelated node, the selected binding is authoritative.
    for identity in selected:
        rejected.pop(identity, None)
    return list(selected.values()) + list(rejected.values())


def _candidate_identity(candidate: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(candidate.get("left_input") or "").casefold(),
        str(candidate.get("right_input") or "").casefold(),
        str(candidate.get("left_column") or "").casefold(),
        str(candidate.get("right_column") or "").casefold(),
    )


def _merge_matches_candidate(merge: dict[str, Any], candidate: dict[str, Any]) -> bool:
    left = [str(item).casefold() for item in merge.get("left_on") or []]
    right = [str(item).casefold() for item in merge.get("right_on") or []]
    candidate_left = str(candidate.get("left_column") or "").casefold()
    candidate_right = str(candidate.get("right_column") or "").casefold()
    key_matches = bool(
        candidate_left
        and candidate_right
        and ((candidate_left in left and candidate_right in right) or (candidate_right in left and candidate_left in right))
    )
    if not key_matches:
        return False
    observed_left_inputs = {str(item).casefold() for item in merge.get("left_inputs") or []}
    observed_right_inputs = {str(item).casefold() for item in merge.get("right_inputs") or []}
    candidate_left_input = str(candidate.get("left_input") or "").casefold()
    candidate_right_input = str(candidate.get("right_input") or "").casefold()
    if observed_left_inputs or observed_right_inputs:
        oriented = candidate_left_input in observed_left_inputs and candidate_right_input in observed_right_inputs
        reversed_orientation = candidate_right_input in observed_left_inputs and candidate_left_input in observed_right_inputs
        return oriented or reversed_orientation
    return True


def _directly_loaded_merge_symbols(script: str) -> set[str]:
    """Return symbols assigned directly from public input files."""
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return set()
    loaded: set[str] = set()
    assignments = sorted(
        [item for item in ast.walk(tree) if isinstance(item, (ast.Assign, ast.AnnAssign))],
        key=lambda item: int(getattr(item, "lineno", 0)),
    )
    for node in assignments:
        if not _input_name_from_read(node.value):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            loaded.update(_root_names(target))
    return loaded


def _merge_uses_derived_operands(script: str, merge: dict[str, Any]) -> bool:
    """Distinguish a merge of intermediate rule results from raw input tables."""
    symbols = {
        str(item).casefold()
        for item in (merge.get("left_symbols") or []) + (merge.get("right_symbols") or [])
        if str(item)
    }
    if not symbols:
        return False
    raw_names = {item.casefold() for item in symbols if re.fullmatch(r"input\d+", item, re.IGNORECASE)}
    directly_loaded = {item.casefold() for item in _directly_loaded_merge_symbols(script)}
    return not raw_names and not symbols.intersection(directly_loaded)


def _rejected_raw_candidate_does_not_bind_derived_merge(
    *,
    script: str,
    merge: dict[str, Any],
    candidate: dict[str, Any],
    ir_node: dict[str, Any] | None,
) -> bool:
    """Do not apply a raw-table rejection to an already materialized rule result."""
    reasons = {str(item).casefold() for item in candidate.get("rejection_reasons") or []}
    if "rejected_input_pair_conflicts_with_public_rule" not in reasons:
        return False
    candidate_inputs = {
        str(candidate.get("left_input") or "").casefold(),
        str(candidate.get("right_input") or "").casefold(),
    }
    if not all(re.fullmatch(r"input\d+", item, re.IGNORECASE) for item in candidate_inputs if item):
        return False
    dependencies = {
        str(item).casefold()
        for item in (ir_node or {}).get("dependencies") or []
        if str(item)
    }
    if not any(item.startswith("rule_") for item in dependencies):
        return False
    return _merge_uses_derived_operands(script, merge)


def review_plan_conformance(
    *,
    script_path: str | Path,
    operation_plan: list[dict[str, Any]] | None,
    tabular_ir: dict[str, Any] | None,
    optimizer_plan: dict[str, Any] | None,
    operation_plan_source: str = "",
) -> dict[str, Any]:
    path = Path(script_path)
    script = path.read_text(encoding="utf-8", errors="ignore") if path.exists() else ""
    helper_lineage = _normalized_key_helper_lineage(script)
    observed, merges, syntax_error = _script_operations(script)
    observed_actions = list(dict.fromkeys(item["operation"] for item in observed))
    model_actions = _normalized_model_actions(operation_plan)
    required = required_operation_sequence(tabular_ir)
    issues: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = []
    if syntax_error:
        issues.append(
            {
                "code": "optimizer_script_syntax_error",
                "message": syntax_error,
                "severity": "blocking",
                "repair_scope": "code_lowering",
            }
        )
    if str(operation_plan_source or "").casefold() == "model_grounded_operation_graph":
        observable_actions = {
            "load",
            "join",
            "aggregate",
            "pivot",
            "append",
            "concat_columns",
            "sort",
            "write",
        }
        for operation in _grounded_graph_actions(operation_plan):
            if operation not in observable_actions or operation in observed_actions:
                continue
            issues.append(
                {
                    "code": "model_graph_action_not_lowered",
                    "message": (
                        f"The submitted operation graph declares `{operation}`, but the static script "
                        "structure does not contain that lowering. This requests model review; it does "
                        "not prove the executed artifact is wrong."
                    ),
                    "severity": "repair",
                    "repair_scope": "operation_graph_lowering",
                    "operation": operation,
                }
            )
    split_postprocessing = _split_fragment_postprocessing_sites(script, tabular_ir)
    if split_postprocessing:
        issues.append(
            {
                "code": "split_fragment_unrequested_postprocessing",
                "message": (
                    "Generated code strips characters from public split fragments even though the split rule requests "
                    "no cleanup. Delimiter splitting preserves each fragment verbatim."
                ),
                "severity": "blocking",
                "repair_scope": "split_value_preservation",
                "sites": split_postprocessing,
            }
        )
    derive_preprocessing = _derive_fragment_preprocessing_sites(script, tabular_ir)
    if derive_preprocessing:
        issues.append(
            {
                "code": "derive_fragment_unrequested_preprocessing",
                "message": (
                    "Generated code trims source fragments while constructing a formatted display column even though "
                    "the public derive rule requests no cleanup. Preserve source fragments and normalize a separate "
                    "helper key only where a later matching rule requests it."
                ),
                "severity": "blocking",
                "repair_scope": "derived_value_preservation",
                "sites": derive_preprocessing,
            }
        )
    degenerate_denominators = _degenerate_normalization_denominators(script, tabular_ir)
    if degenerate_denominators:
        issues.append(
            {
                "code": "degenerate_normalization_denominator",
                "message": (
                    "A public Min-Max normalization divides by a subtraction whose operands are identical, "
                    "so the denominator is always zero."
                ),
                "severity": "blocking",
                "repair_scope": "numeric_formula_lowering",
                "sites": degenerate_denominators,
            }
        )
    statistic_narrowing = _statistic_integer_narrowing_sites(script, tabular_ir)
    if statistic_narrowing:
        issues.append(
            {
                "code": "unrequested_statistic_integer_narrowing",
                "message": (
                    "Generated code narrows a median/mean/quantile or related statistic to an integer without "
                    "a public dtype, rounding, or truncation request. Preserve the statistic's native precision."
                ),
                "severity": "blocking",
                "repair_scope": "numeric_dtype_preservation",
                "recommendation": (
                    "Remove only the integer cast around the reported statistic. Keep the population, statistic, "
                    "assignment target, and downstream operations unchanged."
                ),
                "sites": statistic_narrowing,
            }
        )
    concat_overlaps = _concat_duplicate_column_sites(script)
    if concat_overlaps:
        issues.append(
            {
                "code": "horizontal_concat_duplicate_column_lifecycle",
                "message": (
                    "A horizontal concat re-adds columns from the same source projection, producing duplicate "
                    "labels or an ambiguous later-column lineage."
                ),
                "severity": "blocking",
                "repair_scope": "concat_column_lifecycle",
                "recommendation": (
                    "Make concat inputs statically disjoint before concatenation. Drop every re-added column from "
                    "the base projection, then concatenate once in the public lifecycle order."
                ),
                "sites": concat_overlaps,
            }
        )
    split_alignment = _split_expand_alignment_sites(script)
    if split_alignment:
        issues.append(
            {
                "code": "split_expand_width_not_guarded",
                "message": (
                    "An expand=True split reads multiple output positions without first padding/reindexing the "
                    "split result, so single-token or blank public rows can fail or misalign assignments."
                ),
                "severity": "blocking",
                "repair_scope": "split_width_alignment",
                "recommendation": (
                    "Materialize the split frame, reindex its columns to range(required_width), then bind output "
                    "columns by position. Preserve fragment text and the public column lifecycle order."
                ),
                "sites": split_alignment,
            }
        )
    pivot_projection = _pivot_projection_sites(script, tabular_ir)
    for code in ("pivot_public_row_index_mismatch", "pivot_row_dimension_dropped_from_projection"):
        sites = [site for site in pivot_projection if site.get("code") == code]
        if not sites:
            continue
        if code == "pivot_public_row_index_mismatch":
            message = "The script lowers an explicit public pivot with a different row-index field."
            recommendation = "Bind pivot index/columns/values to the explicit public pivot contract."
        else:
            message = (
                "The final CSV projection drops the explicit public pivot row dimension by resetting with "
                "drop=True, projecting it away, or writing index=False before materializing it."
            )
            recommendation = (
                "Materialize the public row index with reset_index(), keep it in the final projection, and write "
                "the CSV without an additional pandas index."
            )
        issues.append(
            {
                "code": code,
                "message": message,
                "severity": "blocking",
                "repair_scope": "pivot_output_projection",
                "recommendation": recommendation,
                "sites": sites,
            }
        )
    prior_sort = _prior_sort_preservation_sites(script, tabular_ir)
    if prior_sort:
        advisories.append(
            {
                "code": "prior_sort_preservation_uses_unstable_sort",
                "message": (
                    "A public sort that may need to retain prior/tie order is lowered with pandas' unstable "
                    "default sort. Treat this as advisory until the public profile proves duplicate sort keys."
                ),
                "repair_scope": "sort_lifecycle",
                "recommendation": (
                    "Keep the same sort keys and directions and set kind='mergesort' or kind='stable' on the "
                    "later sort. Do not add an unrelated leading sort."
                ),
                "sites": prior_sort,
            }
        )
    canonical_omissions = _canonical_source_projection_omissions(merges, optimizer_plan)
    if canonical_omissions:
        issues.append(
            {
                "code": "canonical_overlap_source_projected_away",
                "message": (
                    "A merge projects away same-name payload columns from the canonical source recommended by the "
                    "public profile. Preserve both lineages through the merge, then bind the unsuffixed downstream "
                    "column according to the overlap-resolution contract."
                ),
                "severity": "blocking",
                "repair_scope": "overlap_lineage_resolution",
                "sites": canonical_omissions,
            }
        )
    canonical_binding_omissions = _canonical_source_binding_omissions(script, merges, optimizer_plan)
    if canonical_binding_omissions:
        issues.append(
            {
                "code": "canonical_overlap_source_not_bound",
                "message": (
                    "The canonical overlap source survives the merge under a deterministic suffix, but downstream "
                    "code never binds that source to the unsuffixed semantic column requested by the public task."
                ),
                "severity": "blocking",
                "repair_scope": "overlap_lineage_resolution",
                "sites": canonical_binding_omissions,
            }
        )
    execution_route = (
        optimizer_plan.get("execution_route")
        if isinstance(optimizer_plan, dict) and isinstance(optimizer_plan.get("execution_route"), dict)
        else {}
    )
    duckdb_routes = [
        item
        for item in execution_route.get("node_routes") or []
        if isinstance(item, dict) and item.get("engine") == "duckdb_sql"
    ]
    mandatory_duckdb_routes = [item for item in duckdb_routes if item.get("mandatory")]
    uses_duckdb = _script_uses_duckdb(script)
    if mandatory_duckdb_routes and not uses_duckdb:
        issues.append(
            {
                "code": "mandatory_execution_route_not_lowered",
                "message": (
                    "The public-profile router marked high-risk relational nodes for DuckDB SQL, but the generated "
                    "script does not use DuckDB or record a statically verifiable bounded fallback."
                ),
                "severity": "blocking",
                "repair_scope": "physical_execution_route",
                "node_ids": [item.get("node_id") for item in mandatory_duckdb_routes],
            }
        )
    elif duckdb_routes and not uses_duckdb:
        advisories.append(
            {
                "code": "recommended_duckdb_route_not_lowered",
                "message": (
                    "The router recommends DuckDB SQL for relational stages. A pandas fallback is allowed only when "
                    "the script's public cardinality checks prove the materialization bounded."
                ),
                "node_ids": [item.get("node_id") for item in duckdb_routes],
            }
        )
    elif duckdb_routes and uses_duckdb:
        advisories.append(
            {
                "code": "duckdb_execution_route_lowered",
                "message": "Generated code lowers the routed relational stages through DuckDB SQL.",
                "node_ids": [item.get("node_id") for item in duckdb_routes],
            }
        )
    if required and not operation_plan:
        issues.append(
            {
                "code": "missing_model_operation_plan",
                "message": "The final payload omitted the operation plan required to lower the public Tabular IR.",
                "severity": "blocking",
                "repair_scope": "operation_plan",
            }
        )
    lifecycle_gaps = _operation_plan_lifecycle_gaps(operation_plan)
    if lifecycle_gaps:
        advisories.append(
            {
                "code": "model_plan_missing_lifecycle_contract",
                "message": (
                    "Shape-sensitive operation_plan entries should declare output projection, row grain, ordering, "
                    "dtype, and concat/split collision policies before code lowering."
                ),
                "sites": lifecycle_gaps,
            }
        )
    projection_mismatches = _operation_plan_projection_mismatches(operation_plan, optimizer_plan)
    if projection_mismatches:
        issues.append(
            {
                "code": "operation_plan_output_projection_violates_public_schema",
                "message": (
                    "An aggregate/pivot operation_plan entry explicitly drops columns required by the public "
                    "optimizer schema at that node's lifecycle boundary."
                ),
                "severity": "blocking",
                "repair_scope": "aggregate_pivot_output_projection",
                "recommendation": (
                    "Correct only the reported node's output_projection before lowering code. Preserve the public "
                    "row grain and ordered schema; a later explicit project node may narrow it separately."
                ),
                "sites": projection_mismatches,
            }
        )
    critical_ops = {"join", "aggregate", "pivot", "append", "concat_columns"}
    for operation in required:
        if operation in critical_ops and operation not in model_actions:
            issues.append(
                {
                    "code": "model_plan_missing_critical_operator",
                    "message": f"Model operation_plan does not cover required `{operation}` node.",
                    "severity": "blocking",
                    "repair_scope": "operation_plan",
                    "operation": operation,
                }
            )
        elif operation not in model_actions:
            advisories.append(
                {
                    "code": "model_plan_operator_coverage_gap",
                    "message": f"Model operation_plan does not explicitly name `{operation}`.",
                    "operation": operation,
                }
            )
    for operation in critical_ops.intersection(required):
        implemented = operation in observed_actions
        if operation == "join" and "map_values" in observed_actions:
            implemented = True
        if not implemented:
            issues.append(
                {
                    "code": "script_missing_critical_ir_operator",
                    "message": f"Generated script does not contain a lowering for required `{operation}`.",
                    "severity": "blocking",
                    "repair_scope": "code_lowering",
                    "operation": operation,
                }
            )

    join_ir_nodes = [
        node
        for node in (tabular_ir or {}).get("nodes") or []
        if isinstance(node, dict) and "join" in (node.get("operations") or [node.get("primary_operation")])
    ]
    merge_bindings = _bind_merges_to_ir_nodes(script, merges, join_ir_nodes)
    for index, (merge, ir_node) in enumerate(merge_bindings, start=1):
        if ir_node is None:
            continue
        parameters = ir_node.get("parameters") if isinstance(ir_node.get("parameters"), dict) else {}
        binding = parameters.get("join") if isinstance(parameters.get("join"), dict) else {}
        public_left_keys = [str(item) for item in binding.get("public_left_keys") or [] if str(item)]
        public_right_keys = [str(item) for item in binding.get("public_right_keys") or [] if str(item)]
        public_keys = [str(item) for item in binding.get("public_key_pair") or [] if str(item)]
        key_contract_present = bool(public_left_keys and public_right_keys) or len(public_keys) == 2
        obeys_keys = (
            _merge_obeys_public_key_sides(merge, public_left_keys, public_right_keys, helper_lineage)
            if public_left_keys and public_right_keys
            else _merge_obeys_public_keys(merge, public_keys, helper_lineage)
        )
        if key_contract_present and not obeys_keys:
            issues.append(
                {
                    "code": "script_join_keys_violate_public_ir",
                    "message": (
                        f"Join node {ir_node.get('node_id')} requires public keys {public_keys}, but script merge "
                        f"{index} at line {merge.get('line')} uses left_on={merge.get('left_on')} and "
                        f"right_on={merge.get('right_on')}. Resource cost cannot authorize a different key."
                    ),
                    "severity": "blocking",
                    "repair_scope": "join_key_binding",
                    "node_id": ir_node.get("node_id"),
                    "line": merge.get("line"),
                    "expected_public_keys": public_keys,
                    "expected_public_left_keys": public_left_keys,
                    "expected_public_right_keys": public_right_keys,
                    "observed_merge": merge,
                }
            )
        retention = str(binding.get("row_retention") or "unspecified")
        observed_how = str(merge.get("how") or "inner").casefold()
        if retention == "left" and observed_how != "left":
            issues.append(
                {
                    "code": "script_join_type_violates_public_ir",
                    "message": f"Join node {ir_node.get('node_id')} requires left-row retention but script uses how={observed_how}.",
                    "severity": "blocking",
                    "repair_scope": "join_cardinality",
                    "node_id": ir_node.get("node_id"),
                    "line": merge.get("line"),
                }
            )
        if retention == "matched_only" and observed_how not in {"inner", "cross"}:
            issues.append(
                {
                    "code": "script_join_type_violates_public_ir",
                    "message": f"Join node {ir_node.get('node_id')} requires matched-only rows but script uses how={observed_how}.",
                    "severity": "blocking",
                    "repair_scope": "join_cardinality",
                    "node_id": ir_node.get("node_id"),
                    "line": merge.get("line"),
                }
            )
        if retention == "full_outer" and observed_how not in {"outer", "full", "full_outer"}:
            issues.append(
                {
                    "code": "script_join_type_violates_public_ir",
                    "message": f"Join node {ir_node.get('node_id')} is an integrated entity union and requires a full outer join, but script uses how={observed_how}.",
                    "severity": "blocking",
                    "repair_scope": "join_cardinality",
                    "node_id": ir_node.get("node_id"),
                    "line": merge.get("line"),
                }
            )

    optimizer_nodes = {
        str(item.get("node_id") or "").casefold(): item
        for item in (optimizer_plan or {}).get("logical_plan") or []
        if isinstance(item, dict)
    }
    merges_by_node: dict[str, list[dict[str, Any]]] = {}
    for merge, ir_node in merge_bindings:
        if ir_node is None:
            continue
        merges_by_node.setdefault(str(ir_node.get("node_id") or "").casefold(), []).append(merge)
    for node_id, optimizer_node in optimizer_nodes.items():
        physical = (
            optimizer_node.get("physical_plan")
            if isinstance(optimizer_node.get("physical_plan"), dict)
            else {}
        )
        entity_contract = physical.get("entity_resolution_contract")
        if not isinstance(entity_contract, dict):
            continue
        expected_left = [str(item) for item in physical.get("left_keys") or [] if str(item)]
        expected_right = [str(item) for item in physical.get("right_keys") or [] if str(item)]
        if not expected_left or len(expected_left) != len(expected_right):
            continue
        candidates = merges_by_node.get(node_id, [])
        matching = [
            merge
            for merge in candidates
            if _merge_obeys_public_key_sides(merge, expected_left, expected_right, helper_lineage)
        ]
        if not matching:
            issues.append(
                {
                    "code": "entity_resolution_keys_violate_public_optimizer",
                    "message": (
                        f"Entity-resolution node {optimizer_node.get('node_id')} must lower the public-profile joint "
                        f"key contract {expected_left} / {expected_right}, but its observed merges use "
                        f"{[{'left_on': item.get('left_on'), 'right_on': item.get('right_on')} for item in candidates]}."
                    ),
                    "severity": "blocking",
                    "repair_scope": "entity_resolution_key_lowering",
                    "node_id": optimizer_node.get("node_id"),
                    "expected_left_keys": expected_left,
                    "expected_right_keys": expected_right,
                    "observed_merges": candidates,
                }
            )
        else:
            advisories.append(
                {
                    "code": "entity_resolution_joint_key_lowered",
                    "message": "Generated code lowers the public-profile entity key as one joint match contract.",
                    "node_id": optimizer_node.get("node_id"),
                    "expected_left_keys": expected_left,
                    "expected_right_keys": expected_right,
                }
            )

    binding_by_line = {
        int(merge.get("line") or 0): ir_node
        for merge, ir_node in merge_bindings
        if ir_node is not None
    }
    for merge in merges:
        ir_node = binding_by_line.get(int(merge.get("line") or 0))
        if ir_node is not None and _pre_join_aggregation_proves_unique(script, merge, ir_node):
            advisories.append(
                {
                    "code": "raw_cardinality_reduced_by_pre_join_aggregation",
                    "message": "Both join inputs are grouped by the public key before merge, so raw-table duplicate statistics do not apply.",
                    "node_id": ir_node.get("node_id"),
                    "line": merge.get("line"),
                }
            )
            continue
        for candidate in _critical_relationships(optimizer_plan):
            if not _merge_matches_candidate(merge, candidate):
                continue
            if _rejected_raw_candidate_does_not_bind_derived_merge(
                script=script,
                merge=merge,
                candidate=candidate,
                ir_node=ir_node,
            ):
                advisories.append(
                    {
                        "code": "derived_merge_not_bound_to_rejected_raw_candidate",
                        "message": (
                            "The merge operands are derived rule results, so a rejected raw-input candidate "
                            "does not describe the materialized join cardinality."
                        ),
                        "line": merge.get("line"),
                        "candidate": candidate,
                    }
                )
                continue
            validate = str(merge.get("validate") or "").casefold()
            risk = candidate.get("risk") if isinstance(candidate.get("risk"), dict) else {}
            exact_public_binding = any(
                reason in {"exact_public_key_pair", "exact_public_key_pair_reversed"}
                for reason in candidate.get("selection_reasons") or []
            )
            if risk.get("level") == "high" and exact_public_binding:
                advisories.append(
                    {
                        "code": "high_cardinality_exact_public_join",
                        "message": (
                            "The merge uses the exact public key pair and remains semantically binding. "
                            "Project unused payload columns and record the estimated/actual row count to bound memory."
                        ),
                        "line": merge.get("line"),
                        "candidate": candidate,
                    }
                )
                continue
            if validate in {"one_to_one", "1:1", "one_to_many", "1:m", "many_to_one", "m:1"}:
                advisories.append(
                    {
                        "code": "high_risk_merge_protected_by_validate",
                        "message": "A high-risk public key candidate will fail fast through pandas cardinality validation.",
                        "line": merge.get("line"),
                    }
                )
                continue
            issues.append(
                {
                    "code": "unguarded_high_cardinality_merge",
                    "message": (
                        f"Line {merge.get('line')} materializes a {risk.get('level')} many-to-many candidate "
                        f"on {merge.get('left_on')} / {merge.get('right_on')} with estimated "
                        f"{risk.get('estimated_rows')} rows. Rebind the public key or add a fail-fast "
                        "cardinality contract before merge."
                    ),
                    "severity": "blocking",
                    "repair_scope": "join_key_binding_and_physical_plan",
                    "line": merge.get("line"),
                    "candidate": candidate,
                }
            )
            break

    expected_order = [item for item in required if item in {"join", "aggregate", "pivot", "append", "concat_columns", "sort"}]
    observed_order = [item["operation"] for item in observed if item["operation"] in set(expected_order)]
    compressed_observed = []
    for operation in observed_order:
        if not compressed_observed or compressed_observed[-1] != operation:
            compressed_observed.append(operation)
    if expected_order and compressed_observed:
        cursor = 0
        for operation in compressed_observed:
            try:
                cursor = expected_order.index(operation, cursor) + 1
            except ValueError:
                advisories.append(
                    {
                        "code": "script_operation_order_needs_review",
                        "message": "Observed major operator order differs from the public IR; verify dependencies manually.",
                        "expected": expected_order,
                        "observed": compressed_observed,
                    }
                )
                break

    issues, advisories = _downgrade_workbook_static_coverage(
        issues=issues,
        advisories=advisories,
        tabular_ir=tabular_ir,
    )

    hard_issues, repair_issues, shadow_diagnostics = _authorize_plan_issues(
        issues,
        operation_plan_source=operation_plan_source,
    )

    return {
        "schema_version": "dataflow.sdk_plan_conformance.v2",
        "valid": not hard_issues,
        "issues": hard_issues,
        "repair_issues": repair_issues,
        "shadow_diagnostics": shadow_diagnostics,
        "advisories": advisories,
        "required_operations": required,
        "model_plan_operations": model_actions,
        "observed_script_operations": observed,
        "observed_merges": merges,
        "optimizer_plan_sha256": (optimizer_plan or {}).get("plan_sha256") if isinstance(optimizer_plan, dict) else None,
        "policy": {
            "public_only": True,
            "hard_blocks_only_syntax_or_execution_facts": True,
            "model_graph_static_absence_is_shadow": True,
            "deterministic_ir_and_optimizer_findings_are_shadow": True,
            "semantic_rewrites_are_not_applied_by_guard": True,
            "supports_pandas_and_duckdb_sql_lowering": True,
            "workbook_static_coverage_v2": _workbook_guard_v2_enabled(),
            "evidence_authority_v1": True,
            "semantic_static_checks_block_execution": False,
        },
    }


def _authorize_plan_issues(
    issues: list[dict[str, Any]],
    *,
    operation_plan_source: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Lower legacy plan diagnostics through the central evidence policy.

    A syntax error is an executable fact. All other findings in this module
    depend on incomplete static source matching, even when the comparison
    starts from a model proposal, so they remain shadow diagnostics and may
    not force an otherwise successful candidate to regenerate.
    """

    _ = operation_plan_source
    hard: list[dict[str, Any]] = []
    repair: list[dict[str, Any]] = []
    shadow: list[dict[str, Any]] = []
    for issue in issues:
        code = str(issue.get("code") or "plan_conformance_issue")
        if code == "optimizer_script_syntax_error":
            claim = EvidenceClaim(
                code=code,
                source=EvidenceSource.EXECUTION_FACT,
                phase=EvidencePhase.PRE_EXECUTION,
                failed=True,
                directly_observed=True,
                message=str(issue.get("message") or ""),
            )
        else:
            claim = EvidenceClaim(
                code=code,
                # The graph is model-grounded, but claiming that an action is
                # absent still depends on an incomplete static call matcher.
                # The weakest evidence in that comparison controls authority.
                source=EvidenceSource.HEURISTIC_HYPOTHESIS,
                phase=EvidencePhase.PRE_EXECUTION,
                failed=True,
                message=str(issue.get("message") or ""),
            )
        annotated = annotate_issue(issue, claim)
        disposition = annotated["runtime_disposition"]
        if disposition == EvidenceDisposition.HARD_BLOCK.value:
            hard.append(annotated)
        elif disposition == EvidenceDisposition.REPAIR.value:
            repair.append(annotated)
        else:
            shadow.append(annotated)
    return hard, repair, shadow


def _workbook_guard_v2_enabled() -> bool:
    return os.getenv("DF_PROCESSING_SDK_WORKBOOK_GUARD_V2", "1").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
    }


def _downgrade_workbook_static_coverage(
    *,
    issues: list[dict[str, Any]],
    advisories: list[dict[str, Any]],
    tabular_ir: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not _workbook_guard_v2_enabled() or str(
        (tabular_ir or {}).get("modality") or ""
    ).casefold() != "workbook":
        return issues, advisories
    # The model plan remains a binding semantic declaration.  Only the
    # source-code pattern matcher is advisory because equivalent workbook
    # implementations need not use one recognizable library call.
    static_codes = {"script_missing_critical_ir_operator"}
    downgraded = [
        item for item in issues if str(item.get("code") or "") in static_codes
    ]
    remaining = [
        item for item in issues if str(item.get("code") or "") not in static_codes
    ]
    updated_advisories = list(advisories)
    for item in downgraded:
        advisory = dict(item)
        advisory["severity"] = "advisory"
        advisory["runtime_disposition"] = "execute_then_validate_workbook"
        updated_advisories.append(advisory)
    return remaining, updated_advisories


def _merge_obeys_public_keys(
    merge: dict[str, Any],
    public_keys: list[str],
    helper_lineage: dict[str, str] | None = None,
) -> bool:
    helpers = helper_lineage or {}
    expected = [item.casefold() for item in public_keys]
    left = [_resolve_public_key_helper(str(item), helpers) for item in merge.get("left_on") or []]
    right = [_resolve_public_key_helper(str(item), helpers) for item in merge.get("right_on") or []]
    # Two differently named public terms normally bind left to right; script
    # orientation may be reversed when the current result is the other side.
    if len(left) == 1 and len(right) == 1 and {left[0], right[0]} == set(expected):
        return True
    # "based on id and date" commonly declares a same-name composite key on
    # both inputs. Accept that lowering without interpreting id->date as a pair.
    if left == expected and right == expected:
        return True
    return left == list(reversed(expected)) and right == list(reversed(expected))


def _merge_obeys_public_key_sides(
    merge: dict[str, Any],
    public_left_keys: list[str],
    public_right_keys: list[str],
    helper_lineage: dict[str, str] | None = None,
) -> bool:
    helpers = helper_lineage or {}
    left = [_resolve_public_key_helper(str(item), helpers) for item in merge.get("left_on") or []]
    right = [_resolve_public_key_helper(str(item), helpers) for item in merge.get("right_on") or []]
    expected_left = [str(item).casefold() for item in public_left_keys]
    expected_right = [str(item).casefold() for item in public_right_keys]
    return (left == expected_left and right == expected_right) or (
        left == expected_right and right == expected_left
    )


def _bind_merges_to_ir_nodes(
    script: str,
    merges: list[dict[str, Any]],
    join_ir_nodes: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    by_rule = {str(node.get("node_id") or "").casefold(): node for node in join_ir_nodes}
    used: set[str] = set()
    result: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    lines = script.splitlines()
    for merge in merges:
        line_no = int(merge.get("line") or 0)
        rule_id = ""
        for line in reversed(lines[: max(0, line_no)]):
            match = re.search(r"#\s*(?:[-=]+\s*)?rule\s*(\d+)\s*:", line, re.IGNORECASE)
            if not match:
                match = re.search(r"#.*?\brule\s*(\d+)\b", line, re.IGNORECASE)
            if match:
                rule_id = f"rule_{match.group(1)}"
                break
        if rule_id:
            node = by_rule.get(rule_id.casefold())
            if node is not None:
                used.add(rule_id.casefold())
            # A merge used to implement a horizontal concat or another
            # non-join rule must not consume the next join IR node.
            result.append((merge, node))
            continue
        node = next(
            (
                item
                for item in join_ir_nodes
                if str(item.get("node_id") or "").casefold() not in used
            ),
            None,
        )
        if node is not None:
            used.add(str(node.get("node_id") or "").casefold())
        result.append((merge, node))
    return result


def _pre_join_aggregation_proves_unique(script: str, merge: dict[str, Any], ir_node: dict[str, Any]) -> bool:
    parameters = ir_node.get("parameters") if isinstance(ir_node.get("parameters"), dict) else {}
    binding = parameters.get("join") if isinstance(parameters.get("join"), dict) else {}
    keys = [str(item) for item in binding.get("pre_join_group_keys") or [] if str(item)]
    if not keys:
        return False
    observed = {str(item).casefold() for item in (merge.get("left_on") or []) + (merge.get("right_on") or [])}
    if not observed.issubset({item.casefold() for item in keys}):
        return False
    prefix = "\n".join(script.splitlines()[: int(merge.get("line") or 0)])
    return all(
        len(re.findall(rf"groupby\s*\([^)]*['\"]{re.escape(key)}['\"]", prefix, re.IGNORECASE)) >= 2
        for key in keys
    )
