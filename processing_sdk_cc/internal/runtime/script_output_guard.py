from __future__ import annotations

import ast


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


def data_only_workbook_save_issues(text: str) -> list[dict[str, str]]:
    """Reject saving a workbook handle opened with formula caches only."""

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

    destructive_handles = sorted(data_only_handles & saved_handles)
    if not destructive_handles:
        return []
    return [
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
    ]


def _is_load_workbook_call(function: ast.expr) -> bool:
    if isinstance(function, ast.Name):
        return function.id == "load_workbook"
    return isinstance(function, ast.Attribute) and function.attr == "load_workbook"
