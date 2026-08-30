from __future__ import annotations

import ast
import re
from typing import Any


FUTURE_INTENT_PATTERNS: tuple[str, ...] = (
    "let me profile",
    "let me inspect",
    "i will inspect",
    "i will profile",
    "i'll inspect",
    "i'll profile",
    "i'll work through",
    "i will work through",
    "before writing the script",
    "before synthesizing the script",
    "need to inspect",
    "first profile",
    "first inspect",
)

PYTHON_SCRIPT_STRUCTURE_PATTERNS: tuple[str, ...] = (
    "import ",
    "from ",
    "def ",
    "argparse",
    "pd.read_csv",
    "read_excel",
    "load_workbook",
    "to_csv",
    "save(",
    "if __name__",
)


def looks_like_future_intent_output(text: str) -> bool:
    """Return true for short plan-only prose that should have been a script."""
    normalized = " ".join(str(text or "").strip().lower().split())
    if not normalized:
        return False
    has_future_intent = any(pattern in normalized for pattern in FUTURE_INTENT_PATTERNS)
    if not has_future_intent:
        return False
    has_script_structure = any(pattern in normalized for pattern in PYTHON_SCRIPT_STRUCTURE_PATTERNS)
    if has_script_structure:
        return False
    return len(normalized) <= 1200


def data_only_workbook_save_issues(
    text: str,
    *,
    task_objective: str = "",
    tabular_ir: dict[str, Any] | None = None,
    workbook_task_contract: dict[str, Any] | None = None,
    authorized_write_targets: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Reject statically provable workbook-wide destructive write patterns."""

    try:
        tree = ast.parse(str(text or ""))
    except SyntaxError:
        return []

    data_only_handles: set[str] = set()
    saved_handles: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not isinstance(value, ast.Call) or not _is_load_workbook_call(value.func):
                continue
            data_only = next(
                (
                    keyword.value
                    for keyword in value.keywords
                    if keyword.arg == "data_only"
                ),
                None,
            )
            if not isinstance(data_only, ast.Constant) or data_only.value is not True:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    data_only_handles.add(target.id)
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "save" or not isinstance(node.func.value, ast.Name):
            continue
        saved_handles.add(node.func.value.id)

    issues: list[dict[str, str]] = []
    destructive_handles = sorted(data_only_handles & saved_handles)
    if destructive_handles:
        issues.append(
            {
                "code": "data_only_workbook_saved",
                "message": (
                    "A workbook opened with data_only=True is later saved. This replaces formulas with "
                    "cached values across the workbook. Open the editable workbook with data_only=False; "
                    "use a separate read-only data_only handle only when cached values are needed."
                ),
                "severity": "blocking",
                "repair_scope": "workbook_formula_preservation",
                "detected_handles": ",".join(destructive_handles),
            }
        )
    issues.extend(
        _existing_worksheet_full_clear_issues(
            tree,
            task_objective=task_objective,
            tabular_ir=tabular_ir or {},
            workbook_task_contract=workbook_task_contract or {},
            authorized_write_targets=authorized_write_targets or [],
        )
    )
    return issues


def _existing_worksheet_full_clear_issues(
    tree: ast.AST,
    *,
    task_objective: str,
    tabular_ir: dict[str, Any],
    workbook_task_contract: dict[str, Any],
    authorized_write_targets: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Block clearing an existing sheet wholesale and then rebuilding it from values."""

    workbook_handles: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names = [target.id for target in targets if isinstance(target, ast.Name)]
        if isinstance(value, ast.Call) and _is_load_workbook_call(value.func):
            workbook_handles.update(names)

    worksheet_origins: dict[str, list[tuple[int, bool, str]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        is_existing = (
            isinstance(value, ast.Subscript)
            and isinstance(value.value, ast.Name)
            and value.value.id in workbook_handles
        )
        sheet_name = _subscript_sheet_name(value) if is_existing else ""
        for target in targets:
            if isinstance(target, ast.Name):
                worksheet_origins.setdefault(target.id, []).append(
                    (getattr(node, "lineno", 0), is_existing, sheet_name)
                )

    destructive_calls: list[tuple[str, str, int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        receiver = node.func.value
        if not isinstance(receiver, ast.Name):
            continue
        line = getattr(node, "lineno", 0)
        origin = _worksheet_origin_at_line(worksheet_origins, receiver.id, line)
        if not origin[0]:
            continue
        dimension = {
            "delete_rows": "max_row",
            "delete_cols": "max_column",
        }.get(node.func.attr)
        if dimension is None or not _is_full_dimension_delete(node, receiver.id, dimension):
            continue
        destructive_calls.append((receiver.id, node.func.attr, line, origin[1]))

    rewritten = [
        item
        for item in destructive_calls
        if _has_later_worksheet_write(tree, worksheet_name=item[0], after_line=item[2])
    ]
    public_scope = _public_workbook_mutation_scope(
        task_objective=task_objective,
        tabular_ir=tabular_ir,
        workbook_task_contract=workbook_task_contract,
        authorized_write_targets=authorized_write_targets,
    )
    blocked = [item for item in rewritten if not _scope_allows_full_rewrite(public_scope, item[3])]
    if not blocked:
        return []
    evidence = ",".join(
        f"{handle}.{operation}:{line}"
        for handle, operation, line, _ in sorted(blocked, key=lambda item: item[2])
    )
    target_sheets = sorted({item[3] for item in blocked if item[3]})
    return [
        {
            "code": "existing_worksheet_full_clear_before_rewrite",
            "message": (
                "An existing worksheet is cleared from its first row or column through its full used "
                "extent and then repopulated. This over-wide rewrite can discard formulas, styles, "
                "merged cells, tables, validations, and workbook objects outside the requested edit. "
                "Update the bounded target range, or insert/delete only the explicitly requested rows "
                "or columns while preserving unaffected worksheet structure."
            ),
            "severity": "blocking",
            "repair_scope": "workbook_bounded_mutation",
            "detected_operations": evidence,
            "detected_target_sheets": ",".join(target_sheets),
            "public_scope_mode": str(public_scope.get("mode") or "unresolved"),
        }
    ]


def _worksheet_origin_at_line(
    origins: dict[str, list[tuple[int, bool, str]]],
    worksheet_name: str,
    line: int,
) -> tuple[bool, str]:
    prior = [item for item in origins.get(worksheet_name, []) if item[0] < line]
    if not prior:
        return False, ""
    _, is_existing, sheet_name = max(prior, key=lambda item: item[0])
    return is_existing, sheet_name


def _subscript_sheet_name(value: ast.expr) -> str:
    if not isinstance(value, ast.Subscript):
        return ""
    key = value.slice
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value.strip()
    return ""


def _public_workbook_mutation_scope(
    *,
    task_objective: str,
    tabular_ir: dict[str, Any],
    workbook_task_contract: dict[str, Any],
    authorized_write_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    del task_objective, tabular_ir
    scopes = [*_declared_contract_scopes(workbook_task_contract)]
    target_sheets = _public_target_sheets(workbook_task_contract)
    for target in authorized_write_targets or []:
        if not isinstance(target, dict):
            continue
        if str(target.get("state") or "").casefold() not in {"explicit", "confirmed"}:
            continue
        kind = str(target.get("kind") or "").casefold()
        sheet = str(target.get("sheet") or "").strip()
        coordinate_range = str(target.get("range") or "").strip()
        if kind == "file" and not sheet and not coordinate_range:
            return {"mode": "global_workbook", "target_sheets": sorted(target_sheets)}
        if kind == "sheet" and sheet and not coordinate_range:
            target_sheets.add(sheet)
            scopes.append({"mode": "global_sheets", "target_sheets": [sheet]})
    for scope in scopes:
        target_sheets.update(_strings(scope.get("target_sheets")))
        if _normalize_scope_mode(scope.get("mode")) == "global_workbook":
            return {"mode": "global_workbook", "target_sheets": sorted(target_sheets)}

    has_global_sheets = any(
        _normalize_scope_mode(scope.get("mode")) == "global_sheets" for scope in scopes
    )
    if has_global_sheets and target_sheets:
        return {"mode": "global_sheets", "target_sheets": sorted(target_sheets)}
    return {}


def _declared_contract_scopes(contract: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for source in _contract_sources(contract):
        raw = source.get("workbook_mutation_scope") or source.get("mutation_scope")
        if isinstance(raw, str):
            result.append({"mode": raw})
        elif isinstance(raw, dict):
            result.append(dict(raw))
    return result


def _declared_ir_scopes(tabular_ir: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(tabular_ir, dict):
        return []
    result: list[dict[str, Any]] = []
    direct = tabular_ir.get("workbook_mutation_scope")
    if isinstance(direct, dict):
        result.append(dict(direct))
    for node in tabular_ir.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
        raw = parameters.get("workbook_mutation_scope")
        if isinstance(raw, dict):
            result.append(dict(raw))
    return result


def _contract_sources(contract: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(contract, dict):
        return []
    result = [contract]
    nested = contract.get("task_contract")
    if isinstance(nested, dict):
        result.append(nested)
    for source in list(result):
        constraints = source.get("excel_range_constraints")
        if isinstance(constraints, dict):
            result.append(constraints)
    return result


def _public_target_sheets(contract: dict[str, Any]) -> set[str]:
    result: set[str] = set()
    for source in _contract_sources(contract):
        result.update(_strings(source.get("target_sheets")))
        result.update(_strings(source.get("public_target_sheets")))
        for key in ("target_ranges", "public_target_ranges"):
            for value in _strings(source.get(key)):
                if "!" in value:
                    result.add(value.split("!", 1)[0].strip().strip("'\""))
    return {_normalize_sheet_name(item) for item in result if _normalize_sheet_name(item)}


def _strings(value: Any) -> set[str]:
    if isinstance(value, str):
        return {_normalize_sheet_name(value)} if _normalize_sheet_name(value) else set()
    if isinstance(value, (list, tuple, set)):
        return {
            normalized
            for item in value
            if (normalized := _normalize_sheet_name(item))
        }
    return set()


def _explicit_task_scope(task_objective: str) -> str:
    text = str(task_objective or "")
    if (
        re.search(r"\b(?:entire|whole)\s+workbook\b", text, re.IGNORECASE)
        or re.search(r"\b(?:all|every)\s+(?:worksheets?|sheets?)\b", text, re.IGNORECASE)
        or re.search(r"\b(?:throughout|across)\s+(?:the\s+)?workbook\b", text, re.IGNORECASE)
    ):
        return "global_workbook"
    if (
        re.search(r"\b(?:entire|whole)\s+(?:worksheet|sheet)\b", text, re.IGNORECASE)
        or re.search(
            r"\b(?:entire|whole)\s+['\"][^'\"\r\n]{1,80}['\"]\s+(?:worksheet|sheet)\b",
            text,
            re.IGNORECASE,
        )
        or re.search(
            r"\b(?:replace|rebuild|recreate)\s+(?:the\s+)?(?:entire|whole)\s+"
            r"['\"][^'\"\r\n]{1,80}['\"]\s+(?:worksheet|sheet)\b",
            text,
            re.IGNORECASE,
        )
        or re.search(
            r"\b(?:replace|rebuild|recreate)\s+(?:the\s+)?"
            r"['\"][^'\"\r\n]{1,80}['\"]\s+(?:worksheet|sheet)\b",
            text,
            re.IGNORECASE,
        )
        or re.search(r"\b(?:worksheet|sheet)\b[^.\n]{0,100}\b(?:entirely|completely)\b", text, re.IGNORECASE)
    ):
        return "global_sheets"
    return ""


def _task_target_sheets(task_objective: str) -> set[str]:
    text = str(task_objective or "")
    result = {
        _normalize_sheet_name(match.group("sheet"))
        for match in re.finditer(
            r"(?P<quote>['\"])(?P<sheet>[^'\"!\r\n]{1,80})(?P=quote)\s*(?:worksheet|sheet|tab)\b",
            text,
            re.IGNORECASE,
        )
    }
    result.update(
        _normalize_sheet_name(match.group("sheet"))
        for match in re.finditer(
            r"\b(?:worksheet|sheet|tab)\s+(?:named|called)\s+(?P<quote>['\"])(?P<sheet>[^'\"!\r\n]{1,80})(?P=quote)",
            text,
            re.IGNORECASE,
        )
    )
    return {item for item in result if item}


def _normalize_scope_mode(value: Any) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return {
        "global": "global_workbook",
        "whole_workbook": "global_workbook",
        "entire_workbook": "global_workbook",
        "sheet": "global_sheets",
        "whole_sheet": "global_sheets",
        "entire_sheet": "global_sheets",
    }.get(normalized, normalized)


def _normalize_sheet_name(value: Any) -> str:
    return str(value or "").strip().strip("'\"").casefold()


def _scope_allows_full_rewrite(scope: dict[str, Any], sheet_name: str) -> bool:
    mode = _normalize_scope_mode(scope.get("mode"))
    if mode == "global_workbook":
        return True
    if mode != "global_sheets" or not sheet_name:
        return False
    return _normalize_sheet_name(sheet_name) in _strings(scope.get("target_sheets"))


def _is_full_dimension_delete(call: ast.Call, worksheet_name: str, dimension: str) -> bool:
    start = call.args[0] if call.args else _keyword_value(call, "idx")
    amount = call.args[1] if len(call.args) > 1 else _keyword_value(call, "amount")
    return _is_constant_one(start) and _is_worksheet_dimension(amount, worksheet_name, dimension)


def _keyword_value(call: ast.Call, name: str) -> ast.expr | None:
    return next((keyword.value for keyword in call.keywords if keyword.arg == name), None)


def _is_constant_one(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == 1


def _is_worksheet_dimension(node: ast.expr | None, worksheet_name: str, dimension: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == dimension
        and isinstance(node.value, ast.Name)
        and node.value.id == worksheet_name
    )


def _has_later_worksheet_write(tree: ast.AST, *, worksheet_name: str, after_line: int) -> bool:
    for node in ast.walk(tree):
        if getattr(node, "lineno", 0) <= after_line:
            continue
        if isinstance(node, ast.Call) and _is_worksheet_write_call(node, worksheet_name):
            return True
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(_is_worksheet_assignment(target, worksheet_name) for target in targets):
                return True
    return False


def _is_worksheet_write_call(call: ast.Call, worksheet_name: str) -> bool:
    if not isinstance(call.func, ast.Attribute):
        return False
    receiver = call.func.value
    if isinstance(receiver, ast.Name) and receiver.id == worksheet_name:
        if call.func.attr == "append":
            return True
        if call.func.attr == "cell":
            return len(call.args) >= 3 or any(keyword.arg == "value" for keyword in call.keywords)
    return False


def _is_worksheet_assignment(target: ast.expr, worksheet_name: str) -> bool:
    if isinstance(target, ast.Subscript):
        return isinstance(target.value, ast.Name) and target.value.id == worksheet_name
    if isinstance(target, ast.Attribute) and target.attr == "value":
        return (
            isinstance(target.value, ast.Call)
            and isinstance(target.value.func, ast.Attribute)
            and isinstance(target.value.func.value, ast.Name)
            and target.value.func.value.id == worksheet_name
            and target.value.func.attr == "cell"
        )
    return False


def _is_load_workbook_call(function: ast.expr) -> bool:
    if isinstance(function, ast.Name):
        return function.id == "load_workbook"
    return isinstance(function, ast.Attribute) and function.attr == "load_workbook"
