"""Static conformance and resource checks between plans and generated code."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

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

    return {
        "schema_version": "dataflow.sdk_plan_conformance.v1",
        "valid": not issues,
        "issues": issues,
        "advisories": advisories,
        "required_operations": required,
        "model_plan_operations": model_actions,
        "observed_script_operations": observed,
        "observed_merges": merges,
        "optimizer_plan_sha256": (optimizer_plan or {}).get("plan_sha256") if isinstance(optimizer_plan, dict) else None,
        "policy": {
            "public_only": True,
            "blocks_resource_explosion_before_execution": True,
            "semantic_rewrites_are_not_applied_by_guard": True,
            "supports_pandas_and_duckdb_sql_lowering": True,
        },
    }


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
