from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries

from claude_agent_sdk import create_sdk_mcp_server, tool

from ..runtime.candidate_probe import CandidateProbeSession
from ..runtime.operation_graph import OperationGraphSession
from ..runtime.workbook_public_profile import compact_sheet_structure
from ..runtime.workbook_streaming import StreamingWorkbook, is_large_workbook_package
from ..runtime.workbook_sheet_roles import SheetRole, formula_shape, normalize_sheet_role_name


_MAX_PREVIEW_ROWS = 80
_MAX_PREVIEW_COLUMNS = 40
_MAX_PREVIEW_CELLS = 1_200
_MAX_CELL_FACTS = 320


def _positive_int(value: Any, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return max(1, int(default))


def _bounded_preview_window(
    *,
    total_rows: int,
    total_columns: int,
    start_row: int = 1,
    start_column: int = 1,
    rows: int = 8,
    columns: int = 12,
) -> dict[str, Any]:
    """Resolve one explicit, cell-budgeted preview window.

    The caller can distinguish a complete small input from a bounded page. In
    particular, requested sizes are never silently clamped: the returned
    window and continuation offsets are part of the result.
    """

    row_start = _positive_int(start_row, 1)
    column_start = _positive_int(start_column, 1)
    requested_rows = _positive_int(rows, 8)
    requested_columns = _positive_int(columns, 12)
    available_rows = max(0, int(total_rows) - row_start + 1)
    available_columns = max(0, int(total_columns) - column_start + 1)
    returned_rows = min(requested_rows, _MAX_PREVIEW_ROWS, available_rows)
    returned_columns = min(
        requested_columns,
        _MAX_PREVIEW_COLUMNS,
        available_columns,
    )
    if not returned_rows or not returned_columns:
        returned_rows = 0
        returned_columns = 0
    if returned_rows and returned_columns:
        returned_rows = min(
            returned_rows,
            max(1, _MAX_PREVIEW_CELLS // returned_columns),
        )
    row_end = row_start + returned_rows - 1
    column_end = column_start + returned_columns - 1
    has_more_rows = bool(returned_rows and row_end < int(total_rows))
    has_more_columns = bool(returned_columns and column_end < int(total_columns))
    request_clamped = (
        requested_rows > _MAX_PREVIEW_ROWS
        or requested_columns > _MAX_PREVIEW_COLUMNS
        or requested_rows * requested_columns > _MAX_PREVIEW_CELLS
    )
    return {
        "requested_start_row": row_start,
        "requested_start_column": column_start,
        "requested_rows": requested_rows,
        "requested_columns": requested_columns,
        "returned_start_row": row_start,
        "returned_start_column": column_start,
        "returned_end_row": row_end if returned_rows else None,
        "returned_end_column": column_end if returned_columns else None,
        "returned_row_count": returned_rows,
        "returned_column_count": returned_columns,
        "returned_cell_count": returned_rows * returned_columns,
        "request_clamped_by_safety_budget": request_clamped,
        "has_more_rows": has_more_rows,
        "has_more_columns": has_more_columns,
        "truncated": request_clamped or has_more_rows or has_more_columns,
        "next_start_row": row_end + 1 if has_more_rows else None,
        "next_start_column": column_end + 1 if has_more_columns else None,
        "safety_budget": {
            "max_rows": _MAX_PREVIEW_ROWS,
            "max_columns": _MAX_PREVIEW_COLUMNS,
            "max_cells": _MAX_PREVIEW_CELLS,
        },
    }


def _bounded_frame_preview(
    frame: pd.DataFrame,
    *,
    start_row: int = 1,
    start_column: int = 1,
    rows: int = 8,
    columns: int | None = None,
) -> dict[str, Any]:
    total_rows, total_columns = frame.shape
    requested_columns = total_columns if columns is None else columns
    window = _bounded_preview_window(
        total_rows=total_rows,
        total_columns=total_columns,
        start_row=start_row,
        start_column=start_column,
        rows=rows,
        columns=max(1, requested_columns),
    )
    row_start = int(window["returned_start_row"]) - 1
    column_start = int(window["returned_start_column"]) - 1
    row_count = int(window["returned_row_count"])
    column_count = int(window["returned_column_count"])
    selected = frame.iloc[
        row_start : row_start + row_count,
        column_start : column_start + column_count,
    ]
    return {
        "rows": int(total_rows),
        "columns": [str(column) for column in selected.columns],
        "total_rows": int(total_rows),
        "total_columns": int(total_columns),
        "preview": selected.astype(str).to_dict(orient="records"),
        "window": window,
    }


def _unrestricted_product_sheet_role(sheet_name: str) -> SheetRole:
    return SheetRole(
        "source",
        normalize_sheet_role_name(sheet_name),
        True,
        "no_explicit_input_transform_policy",
    )


def _formula_text(value: Any) -> str | None:
    """Return a stable formula string for scalar and array-formula cells."""

    if isinstance(value, str):
        return value if value.startswith("=") else None
    text = getattr(value, "text", None)
    return text if isinstance(text, str) and text.startswith("=") else None


def _style_color_signature(color: Any) -> str:
    if color is None:
        return "none"
    if color.type == "rgb" and color.rgb:
        return f"rgb:{str(color.rgb).upper()}"
    if color.type == "indexed" and color.indexed is not None:
        return f"indexed:{int(color.indexed)}"
    if color.type == "theme" and color.theme is not None:
        return f"theme:{int(color.theme)}:{float(color.tint or 0):g}"
    return str(color.type or "none")


def _cell_content_kind(value: Any, formula: str | None) -> str:
    if formula is not None:
        return "cross_sheet_formula" if "!" in formula else "same_sheet_formula"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if value is None:
        return "blank"
    return "text"


def _openpyxl_cell_fact(cell: Any, role: SheetRole) -> dict[str, Any]:
    formula = _formula_text(cell.value)
    fact: dict[str, Any] = {
        "cell": cell.coordinate,
        "content_kind": _cell_content_kind(cell.value, formula),
        "style_id": int(cell.style_id or 0),
        "font_color": _style_color_signature(
            getattr(getattr(cell, "font", None), "color", None)
        ),
        "fill_color": _style_color_signature(
            getattr(getattr(cell, "fill", None), "fgColor", None)
        ),
        "number_format": str(cell.number_format or ""),
    }
    if formula is not None:
        if role.values_accessible:
            fact["formula"] = formula
        else:
            fact["formula_shape"] = formula_shape(formula)
    return fact


def _streaming_sheet_extent(workbook: StreamingWorkbook, sheet_name: str) -> tuple[int, int]:
    dimension = workbook.worksheet_dimension(sheet_name)
    if dimension:
        try:
            _min_column, _min_row, max_column, max_row = range_boundaries(dimension)
            return int(max_row or 0), int(max_column or 0)
        except (TypeError, ValueError):
            pass
    max_row = 0
    max_column = 0
    for cell in workbook.iter_cells(sheet_name):
        max_row = max(max_row, int(cell.row))
        max_column = max(max_column, int(cell.column))
    return max_row, max_column


def _visible_cell_value(value: Any, formula: str | None, role: SheetRole) -> Any:
    if role.values_accessible:
        return formula if formula is not None else (None if value is None else str(value))
    if value is None and formula is None:
        return None
    if formula is not None:
        return {"kind": "formula", "shape": formula_shape(formula)}
    return {"kind": "value_masked"}


def _returned_a1_range(window: dict[str, Any]) -> str | None:
    if not window["returned_row_count"] or not window["returned_column_count"]:
        return None
    return (
        f"{get_column_letter(int(window['returned_start_column']))}"
        f"{int(window['returned_start_row'])}:"
        f"{get_column_letter(int(window['returned_end_column']))}"
        f"{int(window['returned_end_row'])}"
    )


def _resolve_workspace_path(path: str, workspace_root: str | Path) -> Path | None:
    """Resolve public workspace paths, including SDK-style /workspace aliases."""
    if not path:
        return None
    root = Path(workspace_root).resolve()
    raw = str(path).strip()
    normalized = raw.replace("\\", "/")
    alias_relative: str | None = None
    for prefix in ("workspace://", "workspace:/", "/workspace/"):
        if normalized.startswith(prefix):
            alias_relative = normalized[len(prefix) :]
            break
    if normalized == "/workspace" or normalized == "workspace:":
        alias_relative = ""
    if alias_relative is not None:
        candidate = (root / alias_relative).resolve()
    else:
        raw_path = Path(raw)
        candidate = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()
    try:
        candidate.relative_to(root)
    except Exception:
        return None
    return candidate


def safe_workbook_sheet_preview(
    file_path: str | Path,
    sheet_name: str,
    *,
    rows: int = 8,
    cols: int = 12,
    start_row: int = 1,
    start_col: int = 1,
    sheet_role: SheetRole | None = None,
    include_cell_facts: bool = False,
) -> dict[str, Any]:
    """Return one explicit workbook page within a shared inspection budget."""

    path = Path(file_path)
    role = sheet_role or _unrestricted_product_sheet_role(sheet_name)
    if is_large_workbook_package(path):
        with StreamingWorkbook(path) as workbook:
            if sheet_name not in workbook.sheet_names:
                raise KeyError(sheet_name)
            max_row, max_column = _streaming_sheet_extent(workbook, sheet_name)
            window = _bounded_preview_window(
                total_rows=max_row,
                total_columns=max_column,
                start_row=start_row,
                start_column=start_col,
                rows=rows,
                columns=cols,
            )
            returned_rows = int(window["returned_row_count"])
            returned_columns = int(window["returned_column_count"])
            preview: list[list[Any]] = [
                [None for _column in range(returned_columns)]
                for _row in range(returned_rows)
            ]
            cell_facts: list[dict[str, Any]] = []
            cell_facts_truncated = False
            if returned_rows and returned_columns:
                row_start = int(window["returned_start_row"])
                row_end = int(window["returned_end_row"])
                column_start = int(window["returned_start_column"])
                column_end = int(window["returned_end_column"])
                for cell in workbook.iter_cells(sheet_name):
                    if cell.row > row_end:
                        break
                    if not (row_start <= cell.row <= row_end):
                        continue
                    if not (column_start <= cell.column <= column_end):
                        continue
                    preview[cell.row - row_start][cell.column - column_start] = _visible_cell_value(
                        cell.value,
                        cell.formula,
                        role,
                    )
                    if include_cell_facts and cell.semantic_value is not None:
                        if len(cell_facts) >= _MAX_CELL_FACTS:
                            cell_facts_truncated = True
                            continue
                        fact: dict[str, Any] = {
                            "cell": cell.coordinate,
                            "content_kind": _cell_content_kind(
                                cell.value,
                                cell.formula,
                            ),
                            "style_id": int(cell.style_id or 0),
                            "style_detail": "font/fill unavailable in streaming reader",
                        }
                        if cell.formula is not None:
                            if role.values_accessible:
                                fact["formula"] = cell.formula
                            else:
                                fact["formula_shape"] = formula_shape(cell.formula)
                        cell_facts.append(fact)
            result = {
                "sheet": sheet_name,
                "sheet_role": role.role,
                "values_accessible": role.values_accessible,
                "max_row": max_row,
                "max_column": max_column,
                "returned_range": _returned_a1_range(window),
                "preview": preview,
                "window": window,
                "reader": "streaming_ooxml",
            }
            if include_cell_facts:
                result.update(
                    {
                        "cell_facts": cell_facts,
                        "cell_facts_truncated": cell_facts_truncated,
                        "cell_facts_policy": (
                            "sparse nonblank facts for the returned range; values obey sheet-role access"
                        ),
                    }
                )
            return result

    workbook = load_workbook(path, data_only=False, keep_links=False)
    try:
        if sheet_name not in workbook.sheetnames:
            raise KeyError(sheet_name)
        worksheet = workbook[sheet_name]
        max_row = int(worksheet.max_row or 0)
        max_column = int(worksheet.max_column or 0)
        window = _bounded_preview_window(
            total_rows=max_row,
            total_columns=max_column,
            start_row=start_row,
            start_column=start_col,
            rows=rows,
            columns=cols,
        )
        preview: list[list[Any]] = []
        cell_facts: list[dict[str, Any]] = []
        cell_facts_truncated = False
        returned_rows = int(window["returned_row_count"])
        returned_columns = int(window["returned_column_count"])
        if returned_rows and returned_columns:
            for row in worksheet.iter_rows(
                min_row=int(window["returned_start_row"]),
                max_row=int(window["returned_end_row"]),
                min_col=int(window["returned_start_column"]),
                max_col=int(window["returned_end_column"]),
            ):
                values: list[Any] = []
                for cell in row:
                    value = cell.value
                    formula = _formula_text(value)
                    values.append(_visible_cell_value(value, formula, role))
                    if include_cell_facts and value is not None:
                        if len(cell_facts) >= _MAX_CELL_FACTS:
                            cell_facts_truncated = True
                        else:
                            cell_facts.append(_openpyxl_cell_fact(cell, role))
                preview.append(values)
        result = {
            "sheet": sheet_name,
            "sheet_role": role.role,
            "values_accessible": role.values_accessible,
            "max_row": max_row,
            "max_column": max_column,
            "returned_range": _returned_a1_range(window),
            "preview": preview,
            "window": window,
            "reader": "openpyxl",
        }
        if include_cell_facts:
            result.update(
                {
                    "cell_facts": cell_facts,
                    "cell_facts_truncated": cell_facts_truncated,
                    "cell_facts_policy": (
                        "sparse nonblank facts for the returned range; values obey sheet-role access"
                    ),
                }
            )
        return result
    finally:
        workbook.close()


def safe_workbook_summary(
    file_path: str | Path,
    *,
    sheet_role_resolver: Callable[[str], SheetRole] | None = None,
) -> dict[str, Any]:
    """Summarize workbook shapes without materializing large worksheets."""

    path = Path(file_path)
    resolve_role = sheet_role_resolver or _unrestricted_product_sheet_role
    sheets: list[dict[str, Any]] = []
    if is_large_workbook_package(path):
        with StreamingWorkbook(path) as workbook:
            for sheet_name in workbook.sheet_names:
                role = resolve_role(sheet_name)
                max_row, max_column = _streaming_sheet_extent(workbook, sheet_name)
                stats = workbook.sheet_stats(sheet_name)
                sheets.append(
                    {
                        "sheet": sheet_name,
                        "sheet_role": role.role,
                        "values_accessible": role.values_accessible,
                        "max_row": max_row,
                        "max_column": max_column,
                        "dimension": stats.get("worksheet_dimension"),
                        "formula_cells": stats.get("formula_cell_count"),
                        "structure_scan": "streaming_summary",
                    }
                )
        return {"path": path.name, "sheets": sheets, "reader": "streaming_ooxml"}

    workbook = load_workbook(path, data_only=False, keep_links=False)
    try:
        for worksheet in workbook.worksheets:
            role = resolve_role(worksheet.title)
            structure = compact_sheet_structure(worksheet)
            sheets.append(
                {
                    "sheet": worksheet.title,
                    "sheet_role": role.role,
                    "values_accessible": role.values_accessible,
                    "max_row": int(worksheet.max_row or 0),
                    "max_column": int(worksheet.max_column or 0),
                    "dimension": structure.get("worksheet_dimension"),
                    "used_range": structure.get("content_used_range"),
                    "nonempty_cells": structure.get("nonempty_cell_count"),
                    "formula_cells": structure.get("formula_cell_count"),
                    **(
                        {"formula_frontiers": structure["formula_frontiers"]}
                        if structure.get("formula_frontiers")
                        else {}
                    ),
                    **(
                        {"formula_outliers": structure["formula_outliers"]}
                        if structure.get("formula_outliers")
                        else {}
                    ),
                    **(
                        {
                            "font_color_by_content_kind": structure[
                                "font_color_by_content_kind"
                            ]
                        }
                        if structure.get("font_color_by_content_kind")
                        else {}
                    ),
                }
            )
    finally:
        workbook.close()
    return {
        "path": path.name,
        "sheets": sheets,
        "reader": "openpyxl",
        "structure_signal_policy": (
            "formula frontiers and outliers are public structural facts for inspection, not write authorization"
        ),
    }


def safe_workbook_formula_cells(
    file_path: str | Path,
    sheet_name: str,
    *,
    limit: int = 40,
    start_row: int = 1,
    start_col: int = 1,
    sheet_role: SheetRole | None = None,
) -> dict[str, Any]:
    """Return a pageable formula listing with a bounded large-workbook reader."""

    path = Path(file_path)
    role = sheet_role or _unrestricted_product_sheet_role(sheet_name)
    bounded_limit = max(1, min(int(limit), 200))
    row_start = _positive_int(start_row, 1)
    column_start = _positive_int(start_col, 1)
    formulas: list[dict[str, Any]] = []
    next_coordinate: tuple[int, int] | None = None

    def append_formula(
        *,
        row: int,
        column: int,
        coordinate: str,
        formula: str,
        array_range: str | None = None,
    ) -> bool:
        nonlocal next_coordinate
        if row < row_start or (row == row_start and column < column_start):
            return False
        if len(formulas) >= bounded_limit:
            next_coordinate = (row, column)
            return True
        formulas.append(
            {
                "cell": coordinate,
                **({"array_range": array_range} if array_range else {}),
                **(
                    {"formula": formula}
                    if role.values_accessible
                    else {
                        "formula_shape": formula_shape(formula),
                        "value_masked": True,
                    }
                ),
            }
        )
        return False

    if is_large_workbook_package(path):
        with StreamingWorkbook(path) as workbook:
            if sheet_name not in workbook.sheet_names:
                raise KeyError(sheet_name)
            max_row, max_column = _streaming_sheet_extent(workbook, sheet_name)
            for cell in workbook.iter_cells(sheet_name):
                if cell.formula is None:
                    continue
                if append_formula(
                    row=cell.row,
                    column=cell.column,
                    coordinate=cell.coordinate,
                    formula=cell.formula,
                    array_range=(
                        cell.formula_range
                        if cell.formula_type == "array"
                        else None
                    ),
                ):
                    break
        reader = "streaming_ooxml"
    else:
        workbook = load_workbook(path, data_only=False, keep_links=False)
        try:
            if sheet_name not in workbook.sheetnames:
                raise KeyError(sheet_name)
            worksheet = workbook[sheet_name]
            max_row = int(worksheet.max_row or 0)
            max_column = int(worksheet.max_column or 0)
            for row in worksheet.iter_rows(min_row=row_start):
                for cell in row:
                    formula = _formula_text(cell.value)
                    if formula is None:
                        continue
                    if append_formula(
                        row=int(cell.row),
                        column=int(cell.column),
                        coordinate=cell.coordinate,
                        formula=formula,
                        array_range=(
                            str(getattr(cell.value, "ref", "") or "") or None
                        ),
                    ):
                        break
                if next_coordinate is not None:
                    break
        finally:
            workbook.close()
        reader = "openpyxl"

    return {
        "sheet": sheet_name,
        "sheet_role": role.role,
        "values_accessible": role.values_accessible,
        "max_row": max_row,
        "max_column": max_column,
        "formula_cells": formulas,
        "truncated": next_coordinate is not None,
        "next_start_row": next_coordinate[0] if next_coordinate else None,
        "next_start_column": next_coordinate[1] if next_coordinate else None,
        "reader": reader,
    }


def _load_sheet_role_overrides(workspace_root: str | Path) -> dict[tuple[str, str], SheetRole]:
    report_path = Path(workspace_root).resolve().parent / "sheet_role_isolation_report.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    overrides: dict[tuple[str, str], SheetRole] = {}
    for input_report in report.get("inputs") or []:
        if not isinstance(input_report, dict):
            continue
        local_name = str(input_report.get("local_name") or "").casefold()
        for item in input_report.get("sheets") or []:
            if not isinstance(item, dict) or not local_name:
                continue
            sheet_name = str(item.get("sheet") or "")
            if not sheet_name:
                continue
            overrides[(local_name, sheet_name.casefold())] = SheetRole(
                str(item.get("role") or "source"),
                str(item.get("normalized_name") or ""),
                bool(item.get("values_accessible")),
                str(item.get("role_basis") or "staged_sheet_role_report"),
            )
    return overrides


def build_processing_mcp_server(
    workspace_root: str | Path,
    *,
    operation_graph_session: OperationGraphSession | None = None,
    candidate_probe_session: CandidateProbeSession | None = None,
):
    root = Path(workspace_root).resolve()
    sheet_role_overrides = _load_sheet_role_overrides(root)

    def _ok(payload: Any) -> dict[str, Any]:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
        return {"content": [{"type": "text", "text": text}]}

    def _err(message: str) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": f"ERROR: {message}"}], "isError": True}

    def _safe_path(path: str) -> Path | None:
        candidate = _resolve_workspace_path(path, root)
        if candidate is None:
            return None
        return candidate if candidate.exists() else None

    def _sheet_role(file_path: Path, sheet_name: str) -> SheetRole:
        return sheet_role_overrides.get(
            (file_path.name.casefold(), sheet_name.casefold()),
            _unrestricted_product_sheet_role(sheet_name),
        )

    def _observe_workbook_sheet(
        file_path: Path,
        sheet_name: str,
        *,
        max_row: int,
        max_column: int,
    ) -> None:
        if operation_graph_session is None:
            return
        entities = [file_path.name, sheet_name, f"{file_path.name}!{sheet_name}"]
        if max_row > 0 and max_column > 0:
            entities.append(f"{sheet_name}!A1:{get_column_letter(max_column)}{max_row}")
        operation_graph_session.observe_entities(entities)

    @tool(
        "execute_candidate",
        (
            "Execute a complete versioned candidate script in the bounded sandbox and receive "
            "factual output observations. The first execution omits base_candidate_id. A revision must name "
            "the latest candidate_id and give an evidence-grounded revision_reason. A failed candidate may be "
            "fixed once; a candidate with a readable artifact, no proven formula defect, and no factual contradiction with its typed "
            "task_contract.write_targets is terminal and cannot be replaced by an unrelated "
            "semantic variant. A repair replaces its parent only after clearing the objective blocker. "
            "When a failed observation returns allowed_revision_cells, a revision may change only those "
            "cells; operand references are diagnostic evidence, not permission to overwrite source cells. "
            "A successful candidate that replaces existing text with non-text, removes an existing formula, "
            "or clears a nonempty cell requires one same-model decision: revise it, or set "
            "confirm_preservation=true with the exact unchanged script and specific public-task evidence. "
            "That evidence may be supplied once in revision_reason or in the exact typed write_target reasons; "
            "the runtime will not require the same explanation twice. "
            "Exact A1 ranges that your final task_contract declares in preserve_targets are transactional: "
            "a candidate that changes them must restore only the returned allowed_revision_cells. "
            "For workbook writes, declare change_mode on each exact task_contract.write_targets entry. "
            "Declare intended writes with typed write targets. Reconcile every supplied profile search region "
            "by overlapping it with a write target, producing an observed write inside the profile-only region, "
            "or passing an exact-range search_hint_decisions entry of no_change/unresolved with inspected evidence. "
            "The model/profile union is only a mutation boundary, not a request to fill every cell; their "
            "intersection is a consensus locator, not a mandatory write. The runtime compares the resulting "
            "scope and expected edit shape with the actual cell diff; it does not infer the correct business "
            "target. A contradiction returns bounded before/after facts for one same-session review. If the "
            "artifact is intentional but your initial declaration was incomplete, submit the exact unchanged "
            "script with corrected write_targets; declaration-only revision consumes no execution. If the edit "
            "was accidental, revise the script instead. A write supported only by a profile hint, or a nonblank "
            "replacement supported only by your declaration, receives the same single review. "
            "Formula errors already present in the source are nonblocking unless you explicitly adopt exact "
            "cells in formula_error_targets; every adopted source error becomes a checked repair obligation. "
            "When calling this tool before the final JSON, pass the same typed entries in write_targets and "
            "search_hint_decisions, plus formula_error_targets when applicable, "
            "so the current execution receives this feedback immediately. "
            "A high-confidence formula frontier that remains blank is also returned as a local confirmation "
            "risk; fill only its allowed cell or explicitly confirm the exact script from public evidence. "
            "The runtime automatically executes an unprobed final script, so call this tool early only when "
            "its feedback can still inform your solution."
        ),
        {
            "type": "object",
            "properties": {
                "script": {"type": "string"},
                "base_candidate_id": {"type": "string"},
                "revision_reason": {
                    "type": "string",
                    "description": (
                        "Evidence for a revised script or risk confirmation. Optional for an unchanged "
                        "confirmation only when every observed risk is already covered by a substantive "
                        "reason on an exact typed write target."
                    ),
                },
                "confirm_preservation": {"type": "boolean"},
                "confirm_observed_risks": {"type": "boolean"},
                "confirmation_evidence": {
                    "type": "array",
                    "description": (
                        "Required when confirming a scope-divergence risk. Every risk cell must be "
                        "covered by an exact range from a prior inspect_sheet result or an exact A1 "
                        "range quoted from the public task."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "source": {
                                "type": "string",
                                "enum": ["inspect_sheet", "public_task"],
                            },
                            "workbook": {"type": "string"},
                            "sheet": {"type": "string"},
                            "range": {"type": "string"},
                            "quote": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        "required": ["source", "sheet", "range", "reason"],
                    },
                },
                "write_targets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "sheet": {"type": "string"},
                            "range": {"type": "string"},
                            "reason": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["explicit", "candidate"],
                            },
                            "change_mode": {
                                "type": "string",
                                "enum": [
                                    "fill_blank",
                                    "replace",
                                    "format",
                                    "structure",
                                    "create",
                                ],
                            },
                        },
                        "required": ["sheet", "range", "change_mode"],
                    },
                },
                "search_hint_decisions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "sheet": {"type": "string"},
                            "range": {"type": "string"},
                            "decision": {
                                "type": "string",
                                "enum": ["write", "no_change", "unresolved"],
                            },
                            "reason": {"type": "string"},
                        },
                        "required": ["sheet", "range", "decision", "reason"],
                    },
                },
                "formula_error_targets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "sheet": {"type": "string"},
                            "range": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        "required": ["sheet", "range", "reason"],
                    },
                },
            },
            "required": ["script"],
        },
    )
    async def execute_candidate(args: dict[str, Any]) -> dict[str, Any]:
        if candidate_probe_session is None:
            return _err("candidate execution is unavailable in this session")
        try:
            if isinstance(args.get("write_targets"), list):
                candidate_probe_session.configure_write_targets(
                    args.get("write_targets")
                )
            if isinstance(args.get("search_hint_decisions"), list):
                candidate_probe_session.configure_search_hint_decisions(
                    args.get("search_hint_decisions")
                )
            if isinstance(args.get("formula_error_targets"), list):
                candidate_probe_session.configure_formula_error_targets(
                    args.get("formula_error_targets")
                )
            observation = candidate_probe_session.execute(
                str(args.get("script") or ""),
                base_candidate_id=(
                    str(args.get("base_candidate_id") or "").strip() or None
                ),
                revision_reason=str(args.get("revision_reason") or ""),
                confirm_preservation=bool(args.get("confirm_preservation", False)),
                confirm_observed_risks=bool(
                    args.get("confirm_observed_risks", False)
                ),
                confirmation_evidence=args.get("confirmation_evidence"),
            )
        except Exception as exc:
            return _err(f"candidate execution failed: {type(exc).__name__}: {exc}")
        public_observation = dict(observation)
        # Integrity hashes and private probe paths remain in candidate.json
        # for audit/recovery.  They carry no task meaning and do not belong in
        # the model context.
        public_observation.pop("script_sha256", None)
        public_observation.pop("probe_dir", None)
        return _ok(public_observation)

    def _load_table(path: str, sheet: str | None = None) -> pd.DataFrame | None:
        file_path = _safe_path(path)
        if file_path is None:
            return None
        suffix = file_path.suffix.lower()
        try:
            if suffix == ".csv":
                return pd.read_csv(file_path)
            if suffix == ".tsv":
                return pd.read_csv(file_path, sep="\t")
            if suffix in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
                workbook = load_workbook(file_path, data_only=False, read_only=True, keep_links=False)
                try:
                    selected_sheet = sheet or workbook.sheetnames[0]
                    if _sheet_role(file_path, selected_sheet).is_isolated:
                        return pd.DataFrame()
                finally:
                    workbook.close()
                return pd.read_excel(file_path, sheet_name=sheet or 0)
            if suffix == ".xls":
                return pd.read_excel(file_path, sheet_name=sheet or 0)
            if suffix == ".json":
                return pd.read_json(file_path)
            if suffix in {".jsonl", ".ndjson"}:
                return pd.read_json(file_path, lines=True)
            if suffix == ".parquet":
                return pd.read_parquet(file_path)
        except Exception:
            return None
        return None

    def _frame_summary(df: pd.DataFrame, *, head_rows: int = 5) -> dict[str, Any]:
        columns = []
        for column in df.columns:
            series = df[column]
            record: dict[str, Any] = {
                "name": str(column),
                "dtype": str(series.dtype),
                "non_null": int(series.notna().sum()),
                "nulls": int(series.isna().sum()),
                "unique": int(series.nunique(dropna=True)),
            }
            if pd.api.types.is_numeric_dtype(series):
                record["min"] = None if series.isna().all() else float(series.min())
                record["max"] = None if series.isna().all() else float(series.max())
            columns.append(record)
        return {
            "rows": int(len(df)),
            "columns": columns,
            "head": df.head(head_rows).astype(str).to_dict(orient="records"),
        }

    @tool(
        "submit_operation_graph",
        (
            "Submit a typed operation graph when a materially ambiguous, multi-stage, or high-risk task benefits "
            "from explicit planning. Every node must cite an exact public-task excerpt or state what remains "
            "unresolved. Straightforward tasks may finish without this tool."
        ),
        {"graph": dict},
    )
    async def submit_operation_graph(args: dict[str, Any]) -> dict[str, Any]:
        if operation_graph_session is None:
            return _err("operation graph submission is unavailable in this inspection-only session")
        raw_graph = args.get("graph")
        if not isinstance(raw_graph, dict):
            return _err("graph must be a JSON object")
        try:
            validation = operation_graph_session.submit(raw_graph)
        except Exception as exc:
            return _err(f"invalid operation graph: {type(exc).__name__}: {exc}")
        return _ok(
            {
                "accepted_as_proposal": validation.accepted_as_proposal,
                "structurally_valid": validation.structurally_valid,
                "grounded": validation.grounded,
                "confirmed_target_ids": validation.confirmed_target_ids,
                "candidate_target_ids": validation.candidate_target_ids,
                "issues": [issue.model_dump(mode="json") for issue in validation.issues],
                "instruction": (
                    "Repair structural errors before code. Grounding issues are unresolved semantics, not proof "
                    "that the eventual implementation is wrong."
                ),
            }
        )

    @tool(
        "list_input_files",
        "List copied public inputs available inside the SDK workspace.",
        {},
    )
    async def list_input_files(args: dict[str, Any]) -> dict[str, Any]:
        del args
        records = []
        for file_path in sorted(root.iterdir()):
            if file_path.is_file():
                records.append(
                    {
                        "name": file_path.name,
                        "suffix": file_path.suffix.lower(),
                        "size_bytes": file_path.stat().st_size,
                    }
                )
        return _ok({"workspace_root": str(root), "files": records})

    @tool(
        "describe_tabular_input",
        "Describe a tabular input file with schema, null counts, unique counts, and a short head preview.",
        {"path": str, "sheet": str},
    )
    async def describe_tabular_input(args: dict[str, Any]) -> dict[str, Any]:
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        return _ok(_frame_summary(df))

    @tool(
        "preview_rows",
        (
            "Preview an explicit page from a tabular input. Small tables can be returned in one call; "
            "large results include exact returned-window and continuation offsets instead of silently "
            "clamping the request. start_row and start_column are 1-based."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "sheet": {"type": "string"},
                "rows": {"type": "integer", "minimum": 1},
                "cols": {"type": "integer", "minimum": 1},
                "start_row": {"type": "integer", "minimum": 1},
                "start_column": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
    )
    async def preview_rows(args: dict[str, Any]) -> dict[str, Any]:
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        return _ok(
            _bounded_frame_preview(
                df,
                start_row=_positive_int(args.get("start_row"), 1),
                start_column=_positive_int(args.get("start_column"), 1),
                rows=_positive_int(args.get("rows"), 8),
                columns=(
                    _positive_int(args.get("cols"), len(df.columns) or 1)
                    if args.get("cols") is not None
                    else None
                ),
            )
        )

    @tool(
        "column_stats",
        "Return lightweight statistics for one column.",
        {"path": str, "column": str, "sheet": str},
    )
    async def column_stats(args: dict[str, Any]) -> dict[str, Any]:
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        column = str(args.get("column") or "")
        if column not in df.columns:
            return _err(f"missing column: {column}")
        series = df[column]
        payload: dict[str, Any] = {
            "column": column,
            "dtype": str(series.dtype),
            "rows": int(len(series)),
            "non_null": int(series.notna().sum()),
            "nulls": int(series.isna().sum()),
            "unique": int(series.nunique(dropna=True)),
            "sample_values": [str(value) for value in series.dropna().head(8).tolist()],
        }
        if pd.api.types.is_numeric_dtype(series):
            numeric = pd.to_numeric(series, errors="coerce")
            payload.update(
                {
                    "min": None if numeric.isna().all() else float(numeric.min()),
                    "max": None if numeric.isna().all() else float(numeric.max()),
                    "mean": None if numeric.isna().all() else float(numeric.mean()),
                    "std": None if numeric.isna().all() else float(numeric.std()),
                }
            )
        return _ok(payload)

    @tool(
        "value_counts",
        "Return top-k value counts for one column.",
        {"path": str, "column": str, "sheet": str, "top_k": int},
    )
    async def value_counts(args: dict[str, Any]) -> dict[str, Any]:
        top_k = max(1, min(int(args.get("top_k") or 20), 50))
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        column = str(args.get("column") or "")
        if column not in df.columns:
            return _err(f"missing column: {column}")
        counts = df[column].value_counts(dropna=False).head(top_k)
        return _ok(
            {
                "column": column,
                "rows": [{"value": str(key), "count": int(value)} for key, value in counts.items()],
            }
        )

    @tool(
        "infer_join_keys",
        "Infer likely exact join keys across two tabular inputs using column-name overlap and distinct-value overlap.",
        {"left_path": str, "right_path": str},
    )
    async def infer_join_keys(args: dict[str, Any]) -> dict[str, Any]:
        left = _load_table(str(args.get("left_path") or ""))
        right = _load_table(str(args.get("right_path") or ""))
        if left is None or right is None:
            return _err("cannot load one or both tabular inputs")
        candidates = []
        right_columns = {str(column).strip().lower(): str(column) for column in right.columns}
        for left_column in left.columns:
            left_name = str(left_column)
            normalized = left_name.strip().lower()
            if normalized not in right_columns:
                continue
            right_name = right_columns[normalized]
            left_values = set(left[left_column].dropna().astype(str).head(500).tolist())
            right_values = set(right[right_name].dropna().astype(str).head(500).tolist())
            overlap = len(left_values & right_values)
            score = 1.0 if overlap else 0.5
            candidates.append(
                {
                    "left_column": left_name,
                    "right_column": right_name,
                    "overlap_count": overlap,
                    "score": score,
                }
            )
        candidates.sort(key=lambda item: (-float(item["score"]), -int(item["overlap_count"]), item["left_column"]))
        return _ok({"candidates": candidates[:10]})

    @tool(
        "inspect_workbook",
        (
            "Inspect every workbook sheet through one compact factual map: shape, used range, formula counts, "
            "font-color distributions by content kind, and bounded formula-frontier/outlier signals. Structural "
            "signals are advisory and must be checked against the public task before editing."
        ),
        {"path": str},
    )
    async def inspect_workbook(args: dict[str, Any]) -> dict[str, Any]:
        file_path = _safe_path(str(args.get("path") or ""))
        if file_path is None or file_path.suffix.lower() not in {".xlsx", ".xlsm", ".xls"}:
            return _err(f"not a workbook input: {args.get('path')}")
        try:
            summary = safe_workbook_summary(
                file_path,
                sheet_role_resolver=lambda sheet_name: _sheet_role(file_path, sheet_name),
            )
        except Exception as exc:
            return _err(f"cannot inspect workbook: {type(exc).__name__}: {exc}")
        for sheet in summary["sheets"]:
            _observe_workbook_sheet(
                file_path,
                str(sheet["sheet"]),
                max_row=int(sheet["max_row"]),
                max_column=int(sheet["max_column"]),
            )
        return _ok(summary)

    @tool(
        "inspect_sheet",
        (
            "Inspect an explicit workbook-sheet page. Small sheets can be returned in one call; large "
            "sheets include the exact returned A1 range and continuation offsets instead of silently "
            "clamping the request. start_row and start_col are 1-based. Set include_cell_facts=true for "
            "sparse formula-scope, style-id, font-color, fill-color, and number-format facts when a style "
            "or formatting task requires them."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "sheet": {"type": "string"},
                "rows": {"type": "integer", "minimum": 1},
                "cols": {"type": "integer", "minimum": 1},
                    "start_row": {"type": "integer", "minimum": 1},
                    "start_col": {"type": "integer", "minimum": 1},
                    "include_cell_facts": {"type": "boolean"},
            },
            "required": ["path", "sheet"],
        },
    )
    async def inspect_sheet(args: dict[str, Any]) -> dict[str, Any]:
        file_path = _safe_path(str(args.get("path") or ""))
        if file_path is None:
            return _err(f"missing workbook input: {args.get('path')}")
        sheet_name = str(args.get("sheet") or "")
        try:
            preview = safe_workbook_sheet_preview(
                file_path,
                sheet_name,
                rows=_positive_int(args.get("rows"), 8),
                cols=_positive_int(args.get("cols"), 12),
                start_row=_positive_int(args.get("start_row"), 1),
                start_col=_positive_int(args.get("start_col"), 1),
                sheet_role=_sheet_role(file_path, sheet_name),
                include_cell_facts=bool(args.get("include_cell_facts", False)),
            )
        except KeyError:
            return _err(f"missing sheet: {sheet_name}")
        except Exception as exc:
            return _err(f"cannot inspect sheet: {type(exc).__name__}: {exc}")
        _observe_workbook_sheet(
            file_path,
            sheet_name,
            max_row=int(preview.get("max_row") or 0),
            max_column=int(preview.get("max_column") or 0),
        )
        if candidate_probe_session is not None:
            candidate_probe_session.record_sheet_inspection(
                workbook=file_path.name,
                sheet=sheet_name,
                returned_range=str(preview.get("returned_range") or ""),
            )
        return _ok(preview)

    @tool(
        "formula_cells",
        (
            "List a bounded page of formula-bearing cells from a workbook sheet. "
            "Use next_start_row and next_start_col to continue when truncated."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "sheet": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "start_row": {"type": "integer", "minimum": 1},
                "start_col": {"type": "integer", "minimum": 1},
            },
            "required": ["path", "sheet"],
        },
    )
    async def formula_cells(args: dict[str, Any]) -> dict[str, Any]:
        file_path = _safe_path(str(args.get("path") or ""))
        if file_path is None:
            return _err(f"missing workbook input: {args.get('path')}")
        sheet_name = str(args.get("sheet") or "")
        limit = max(1, min(int(args.get("limit") or 40), 200))
        role = _sheet_role(file_path, sheet_name)
        try:
            payload = safe_workbook_formula_cells(
                file_path,
                sheet_name,
                limit=limit,
                start_row=_positive_int(args.get("start_row"), 1),
                start_col=_positive_int(args.get("start_col"), 1),
                sheet_role=role,
            )
        except KeyError:
            return _err(f"missing sheet: {sheet_name}")
        except Exception as exc:
            return _err(f"cannot list formulas: {type(exc).__name__}: {exc}")
        _observe_workbook_sheet(
            file_path,
            sheet_name,
            max_row=int(payload["max_row"]),
            max_column=int(payload["max_column"]),
        )
        return _ok(payload)

    return create_sdk_mcp_server(
        name="table_processing",
        tools=[
            submit_operation_graph,
            execute_candidate,
            list_input_files,
            describe_tabular_input,
            preview_rows,
            column_stats,
            value_counts,
            infer_join_keys,
            inspect_workbook,
            inspect_sheet,
            formula_cells,
        ],
    )
