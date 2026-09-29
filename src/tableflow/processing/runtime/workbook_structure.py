"""Explicit, replayable whole-row/column edits on private input copies.

Excel owns reference relocation. This module does not infer task intent, repair
formulas, or grant generated Python access to COM. Prepared inputs exist for one
execution only; a revision starts again from the original input and its plan.
"""
from __future__ import annotations

import ast
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .excel_recalculation import find_microsoft_excel, _run_recalculation_batch_worker


PLAN_NAME = "TABLEFLOW_STRUCTURE_EDITS"


class StructurePlanError(ValueError):
    """Invalid model-authored static declaration, before native execution."""


class StructureExecutionError(RuntimeError):
    def __init__(self, result):
        super().__init__(f"Native structure edit failed; original input unchanged: {result}")
        self.execution_event = result.get("execution_event")


def uses_workbook_api(tree):
    """Recognize the SDK import, not the task's business semantics."""
    return any((isinstance(node, ast.ImportFrom) and node.module == 'tableflow_workbook')
               or (isinstance(node, ast.Import) and any(a.name == 'tableflow_workbook' for a in node.names))
               for node in ast.walk(tree))


def relocate_cell_id(cell_id: str, edits, *, reverse: bool = False):
    """Map cell identity through executed whole-axis edits; None means no ancestor.

    This maps position only, never formula meaning. Operations use the coordinates
    of the workbook at that step, so inverse mapping must reverse their order.
    """
    from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter

    sheet, coordinate = cell_id.rsplit("!", 1)
    row, column = coordinate_to_tuple(coordinate.replace("$", ""))
    for edit in reversed(edits) if reverse else edits:
        if edit["sheet"] != sheet:
            continue
        value = row if edit["axis"] == "row" else column
        index, count = edit["index"], edit["count"]
        insert = (edit["action"] == "insert") != reverse
        if insert:
            if value >= index:
                value += count
        else:
            if index <= value < index + count:
                return None
            if value >= index + count:
                value -= count
        if edit["axis"] == "row":
            row = value
        else:
            column = value
    return f"{sheet}!{get_column_letter(column)}{row}"


def validate_structure_plan(plan):
    if not isinstance(plan, dict):
        raise StructurePlanError(f"{PLAN_NAME} must be a literal filename-to-operations dictionary")
    seen = set()
    for name, edits in plan.items():
        if (not isinstance(name, str) or not name or name in {".", ".."}
                or any(c in name for c in '/\\:')
                or Path(name).suffix.lower() not in {".xlsx", ".xlsm"}
                or name.casefold() in seen):
            raise StructurePlanError(f"Invalid or duplicate workbook filename: {name!r}")
        seen.add(name.casefold())
        if not isinstance(edits, list) or not edits:
            raise StructurePlanError("Each workbook requires a nonempty ordered list of operations")
        for edit in edits:
            if not isinstance(edit, dict) or set(edit) != {"sheet", "axis", "action", "index", "count"}:
                raise StructurePlanError("An operation requires exactly sheet, axis, action, index, count")
            if not isinstance(edit["sheet"], str) or not edit["sheet"]:
                raise StructurePlanError("sheet must be an exact worksheet name")
            if (not isinstance(edit["axis"], str) or not isinstance(edit["action"], str)
                    or edit["axis"] not in {"row", "column"} or edit["action"] not in {"insert", "delete"}):
                raise StructurePlanError("axis must be row/column; action must be insert/delete")
            limit = 1048576 if edit["axis"] == "row" else 16384
            if (type(edit["index"]) is not int or type(edit["count"]) is not int
                    or edit["index"] < 1 or edit["count"] < 1
                    or edit["index"] + edit["count"] - 1 > limit):
                raise StructurePlanError("Structural coordinates must be positive integers within Excel bounds")
    return plan


def structure_plan_from_script(script: str):
    tree = ast.parse(script)
    declarations = [node for node in tree.body if
                    (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == PLAN_NAME
                                                         for t in node.targets))
                    or (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                        and node.target.id == PLAN_NAME)]
    if not declarations:
        return {}
    if len(declarations) != 1:
        raise StructurePlanError(f"Declare {PLAN_NAME} once, as a top-level literal")
    for statement in tree.body:
        if statement is not declarations[0] and any(
            isinstance(node, ast.Name) and node.id == PLAN_NAME for node in ast.walk(statement)
        ):
            raise StructurePlanError(f"{PLAN_NAME} is static metadata, not a runtime variable")
    try:
        plan = ast.literal_eval(declarations[0].value)
    except (ValueError, TypeError) as exc:
        raise StructurePlanError(f"{PLAN_NAME} must be static and replayable, not computed") from exc
    plan = validate_structure_plan(plan)
    if plan and uses_workbook_api(tree):
        raise StructurePlanError('Do not combine legacy structure preparation with workbook sessions')
    return plan


@contextmanager
def prepared_structure_inputs(input_root: Path, plan, *, timeout_sec: int):
    """Publish a complete prepared workspace only after every edit succeeds."""
    validate_structure_plan(plan)
    if not plan:
        yield input_root
        return
    for path in input_root.rglob("*"):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError("Structural preparation does not follow input links")
    for name in plan:
        if not (input_root / name).is_file():
            raise StructurePlanError(f"Structural input file does not exist: {name}")
    executable = find_microsoft_excel()
    if os.name != "nt" or executable is None:
        raise RuntimeError("Native structural editing requires Microsoft Excel; no unsafe fallback was used")
    # Short isolated paths also avoid Excel's lower path limit. Keep filenames
    # and the workspace layout; links are not refreshed and macros are disabled.
    with tempfile.TemporaryDirectory(prefix="tf-struct-") as temporary:
        prepared = Path(temporary) / "in"
        shutil.copytree(input_root, prepared)
        result = _run_recalculation_batch_worker(
            [prepared / name for name in plan], executable,
            per_workbook_timeout_sec=max(30, timeout_sec),
            queue_timeout_sec=max(600, timeout_sec), calculation_method="automatic",
            structure_plan=plan,
        )
        if not result.get("ok") or result.get("processed") != len(plan):
            raise StructureExecutionError(result)
        yield prepared
