"""Bounded public-only workbook structure profiling.

The profile is intentionally structural. It helps a code-generating agent bind
the smallest plausible write region without exposing evaluation artifacts or
turning inferred blank regions into authoritative targets.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter, defaultdict, deque
from itertools import islice
from pathlib import Path
from typing import Any, Iterable

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.utils.cell import column_index_from_string


DEFAULT_WORKBOOK_PROFILE_TOKEN_LIMIT = 6000
_MAX_PROFILED_CELLS_PER_SHEET = 50_000
_MAX_CANDIDATE_CELLS_PER_SHEET = 4_000
_MAX_TASK_RANGE_CELLS = 2_500
_MAX_SHEETS = 32
_MAX_FORMULA_PATTERNS = 8
_MAX_TARGET_CANDIDATES = 8
_MAX_DETAIL_ITEMS = 12
_MAX_FORMULA_PATTERN_SPAN = 5_000

_A1_REFERENCE_RE = re.compile(
    r"(?P<sheet>(?:'[^']+'|[A-Za-z0-9_.-]+)!)?"
    r"(?P<col_abs>\$?)(?P<col>[A-Z]{1,3})(?P<row_abs>\$?)(?P<row>[1-9][0-9]*)",
    re.IGNORECASE,
)
_TASK_RANGE_RE = re.compile(
    r"(?:(?P<sheet>'[^']+'|[A-Za-z0-9_.-]+)!)?"
    r"(?P<start>\$?[A-Z]{1,3}\$?[1-9][0-9]*)"
    r"(?:\s*:\s*(?P<end>\$?[A-Z]{1,3}\$?[1-9][0-9]*))?",
    re.IGNORECASE,
)


def _short_text(value: Any, limit: int = 120) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _serialized_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))


def _range_from_bounds(min_row: int, min_col: int, max_row: int, max_col: int) -> str:
    start = f"{get_column_letter(min_col)}{min_row}"
    end = f"{get_column_letter(max_col)}{max_row}"
    return start if start == end else f"{start}:{end}"


def _cell_bounds(cells: Iterable[Any], *, require_value: bool = False) -> tuple[int, int, int, int] | None:
    coordinates = [
        (int(cell.row), int(cell.column))
        for cell in cells
        if not require_value or cell.value is not None
    ]
    if not coordinates:
        return None
    rows = [row for row, _ in coordinates]
    columns = [column for _, column in coordinates]
    return min(rows), min(columns), max(rows), max(columns)


def _fill_key(cell: Any) -> str | None:
    fill = cell.fill
    if not fill or not fill.fill_type:
        return None
    color = fill.fgColor
    if color is None:
        return str(fill.fill_type)
    if color.type == "rgb" and color.rgb:
        value = str(color.rgb)
    elif color.type == "indexed" and color.indexed is not None:
        value = f"indexed:{color.indexed}"
    elif color.type == "theme" and color.theme is not None:
        value = f"theme:{color.theme}:{color.tint or 0}"
    else:
        value = str(color.type or "unknown")
    return f"{fill.fill_type}:{value}"


def _is_formula(cell: Any) -> bool:
    return cell.data_type == "f" or (isinstance(cell.value, str) and cell.value.startswith("="))


def _formula_shape(formula: str, *, row: int, column: int) -> str:
    """Normalize A1 references into relative/absolute reference shapes."""

    def replace(match: re.Match[str]) -> str:
        sheet = match.group("sheet") or ""
        target_column = column_index_from_string(match.group("col").upper())
        target_row = int(match.group("row"))
        column_shape = (
            f"C{target_column}"
            if match.group("col_abs")
            else f"C[{target_column - column:+d}]"
        )
        row_shape = f"R{target_row}" if match.group("row_abs") else f"R[{target_row - row:+d}]"
        return f"{sheet}{row_shape}{column_shape}"

    return _short_text(_A1_REFERENCE_RE.sub(replace, formula), 220)


def _task_ranges(task_objective: str, sheet_names: list[str], active_sheet: str) -> dict[str, list[str]]:
    by_sheet: dict[str, list[str]] = defaultdict(list)
    sheet_lookup = {name.casefold(): name for name in sheet_names}
    for match in _TASK_RANGE_RE.finditer(task_objective or ""):
        raw_sheet = (match.group("sheet") or "").strip()
        if raw_sheet:
            normalized_sheet = raw_sheet.strip("'").casefold()
            sheet = sheet_lookup.get(normalized_sheet)
            if sheet is None:
                continue
        else:
            sheet = active_sheet
        start = match.group("start").replace("$", "").upper()
        end = (match.group("end") or start).replace("$", "").upper()
        value = start if end == start else f"{start}:{end}"
        if value not in by_sheet[sheet]:
            by_sheet[sheet].append(value)
    return by_sheet


def _defined_name_summaries(workbook: Any) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    workbook_names: list[dict[str, Any]] = []
    names_by_sheet: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for name, definition in islice(workbook.defined_names.items(), 128):
        item = {
            "name": _short_text(name, 80),
            "definition": _short_text(getattr(definition, "attr_text", ""), 140),
            "hidden": bool(getattr(definition, "hidden", False)),
        }
        workbook_names.append(item)
        try:
            destinations = list(definition.destinations)
        except (AttributeError, TypeError, ValueError):
            destinations = []
        for sheet_name, coordinate in destinations[:8]:
            names_by_sheet[str(sheet_name)].append(
                {"name": item["name"], "range": _short_text(coordinate, 100)}
            )
    return workbook_names[:_MAX_DETAIL_ITEMS], names_by_sheet


def _formula_patterns(worksheet: Any, formula_cells: list[Any]) -> list[dict[str, Any]]:
    grouped: dict[str, list[Any]] = defaultdict(list)
    for cell in formula_cells:
        grouped[_formula_shape(str(cell.value), row=cell.row, column=cell.column)].append(cell)

    patterns: list[dict[str, Any]] = []
    for shape, cells in grouped.items():
        cells.sort(key=lambda cell: (cell.row, cell.column))
        rows = {cell.row for cell in cells}
        columns = {cell.column for cell in cells}
        if len(columns) == 1:
            axis = "fill_down"
            fixed = next(iter(columns))
            positions = sorted(rows)
            gap_scan_truncated = positions[-1] - positions[0] + 1 > _MAX_FORMULA_PATTERN_SPAN
            gap_coordinates = [] if gap_scan_truncated else [
                f"{get_column_letter(fixed)}{position}"
                for position in range(positions[0], positions[-1] + 1)
                if worksheet.cell(position, fixed).value is None
            ]
        elif len(rows) == 1:
            axis = "fill_right"
            fixed = next(iter(rows))
            positions = sorted(columns)
            gap_scan_truncated = positions[-1] - positions[0] + 1 > _MAX_FORMULA_PATTERN_SPAN
            gap_coordinates = [] if gap_scan_truncated else [
                f"{get_column_letter(position)}{fixed}"
                for position in range(positions[0], positions[-1] + 1)
                if worksheet.cell(fixed, position).value is None
            ]
        else:
            axis = "two_dimensional"
            gap_coordinates = []
            gap_scan_truncated = False
        bounds = _cell_bounds(cells)
        if bounds is None:
            continue
        patterns.append(
            {
                "range": _range_from_bounds(*bounds),
                "axis": axis,
                "formula_count": len(cells),
                "gap_cells": gap_coordinates[:12],
                "gap_scan_truncated": gap_scan_truncated,
                "anchor": cells[0].coordinate,
                "example_formula": _short_text(cells[0].value, 180),
                "normalized_shape": shape,
            }
        )
    patterns.sort(key=lambda item: (-len(item["gap_cells"]), -int(item["formula_count"]), item["range"]))
    return patterns[:_MAX_FORMULA_PATTERNS]


def _task_range_candidate(worksheet: Any, cell_range: str) -> dict[str, Any] | None:
    try:
        min_col, min_row, max_col, max_row = range_boundaries(cell_range)
    except (TypeError, ValueError):
        return None
    area = (max_row - min_row + 1) * (max_col - min_col + 1)
    if area > _MAX_TASK_RANGE_CELLS:
        return {
            "range": cell_range,
            "confidence": "high",
            "evidence": ["task_text_range"],
            "cell_count": area,
            "inspection_truncated": True,
        }
    cells = [
        worksheet.cell(row=row, column=column)
        for row in range(min_row, max_row + 1)
        for column in range(min_col, max_col + 1)
    ]
    blank = [cell for cell in cells if cell.value is None]
    formulas = [cell for cell in cells if _is_formula(cell)]
    highlighted = [cell for cell in blank if _fill_key(cell)]
    return {
        "range": cell_range,
        "confidence": "high",
        "evidence": ["task_text_range"],
        "cell_count": area,
        "blank_cell_count": len(blank),
        "blank_ratio": round(len(blank) / area, 4) if area else 0.0,
        "existing_formula_count": len(formulas),
        "styled_blank_count": sum(1 for cell in blank if cell.has_style),
        "highlighted_blank_count": len(highlighted),
    }


def _candidate_blank_cells(worksheet: Any, cells: list[Any], formula_patterns: list[dict[str, Any]]) -> dict[tuple[int, int], set[str]]:
    candidates: dict[tuple[int, int], set[str]] = defaultdict(set)
    cell_map = {(cell.row, cell.column): cell for cell in cells}

    for cell in cells:
        if cell.value is not None:
            continue
        fill = _fill_key(cell)
        if fill:
            candidates[(cell.row, cell.column)].add("highlighted_blank")
        if not cell.has_style:
            continue
        neighbors = [
            cell_map.get((cell.row - 1, cell.column)),
            cell_map.get((cell.row + 1, cell.column)),
            cell_map.get((cell.row, cell.column - 1)),
            cell_map.get((cell.row, cell.column + 1)),
        ]
        if any(neighbor is not None and neighbor.value is not None for neighbor in neighbors):
            candidates[(cell.row, cell.column)].add("styled_blank_adjacent_to_content")
        if any(neighbor is not None and _is_formula(neighbor) for neighbor in neighbors):
            candidates[(cell.row, cell.column)].add("adjacent_formula")

    for pattern in formula_patterns:
        for coordinate in pattern.get("gap_cells") or []:
            cell = worksheet[coordinate]
            if cell.value is None:
                candidates[(cell.row, cell.column)].add("formula_pattern_gap")
                if cell.has_style:
                    candidates[(cell.row, cell.column)].add("styled_blank")

    ranked = sorted(
        candidates.items(),
        key=lambda item: (
            -int("formula_pattern_gap" in item[1]),
            -int("adjacent_formula" in item[1]),
            -int("highlighted_blank" in item[1]),
            item[0],
        ),
    )[:_MAX_CANDIDATE_CELLS_PER_SHEET]
    return dict(ranked)


def _blank_components(worksheet: Any, candidates: dict[tuple[int, int], set[str]]) -> list[dict[str, Any]]:
    remaining = set(candidates)
    components: list[dict[str, Any]] = []
    while remaining:
        start = min(remaining)
        remaining.remove(start)
        queue: deque[tuple[int, int]] = deque([start])
        component: list[tuple[int, int]] = []
        while queue:
            row, column = queue.popleft()
            component.append((row, column))
            for neighbor in ((row - 1, column), (row + 1, column), (row, column - 1), (row, column + 1)):
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    queue.append(neighbor)
        rows = [row for row, _ in component]
        columns = [column for _, column in component]
        min_row, max_row = min(rows), max(rows)
        min_col, max_col = min(columns), max(columns)
        area = (max_row - min_row + 1) * (max_col - min_col + 1)
        evidence = sorted({reason for coordinate in component for reason in candidates[coordinate]})
        adjacent_formulas: list[str] = []
        for row, column in component:
            for neighbor in ((row - 1, column), (row + 1, column), (row, column - 1), (row, column + 1)):
                if neighbor[0] < 1 or neighbor[1] < 1:
                    continue
                cell = worksheet.cell(row=neighbor[0], column=neighbor[1])
                if _is_formula(cell) and cell.coordinate not in adjacent_formulas:
                    adjacent_formulas.append(cell.coordinate)
        confidence = "high" if "formula_pattern_gap" in evidence else "medium"
        components.append(
            {
                "range": _range_from_bounds(min_row, min_col, max_row, max_col),
                "confidence": confidence,
                "evidence": evidence,
                "blank_cell_count": len(component),
                "rectangle_cell_count": area,
                "candidate_density": round(len(component) / area, 4) if area else 0.0,
                "adjacent_formula_cells": adjacent_formulas[:6],
            }
        )
    weight = {
        "formula_pattern_gap": 8,
        "adjacent_formula": 4,
        "highlighted_blank": 3,
        "styled_blank_adjacent_to_content": 1,
    }
    components.sort(
        key=lambda item: (
            -sum(weight.get(reason, 0) for reason in item["evidence"]),
            -float(item["candidate_density"]),
            int(item["rectangle_cell_count"]),
            item["range"],
        )
    )
    return components[:_MAX_TARGET_CANDIDATES]


def _sheet_profile(
    worksheet: Any,
    *,
    sheet_index: int,
    task_ranges: list[str],
    named_ranges: list[dict[str, Any]],
) -> dict[str, Any]:
    instantiated_count = len(worksheet._cells)
    cells: list[Any] = []
    for index, cell in enumerate(worksheet._cells.values()):
        if index >= _MAX_PROFILED_CELLS_PER_SHEET:
            break
        cells.append(cell)

    content_bounds = _cell_bounds(cells, require_value=True)
    style_bounds = _cell_bounds((cell for cell in cells if cell.has_style))
    formula_cells = [cell for cell in cells if _is_formula(cell)]
    nonempty_count = sum(1 for cell in cells if cell.value is not None)
    styled_cells = [cell for cell in cells if cell.has_style]
    styled_blank_cells = [cell for cell in styled_cells if cell.value is None]
    fill_counts = Counter(filter(None, (_fill_key(cell) for cell in cells)))
    style_counts = Counter(int(cell.style_id) for cell in styled_cells)
    patterns = _formula_patterns(worksheet, formula_cells)

    explicit_candidates = [
        candidate
        for cell_range in task_ranges
        if (candidate := _task_range_candidate(worksheet, cell_range)) is not None
    ]
    blank_candidates = _blank_components(
        worksheet,
        _candidate_blank_cells(worksheet, cells, patterns),
    )
    target_candidates = explicit_candidates + [
        candidate
        for candidate in blank_candidates
        if candidate["range"] not in {item["range"] for item in explicit_candidates}
    ]

    tables = [
        {"name": _short_text(table.name, 80), "range": _short_text(table.ref, 80)}
        for table in islice(worksheet.tables.values(), _MAX_DETAIL_ITEMS)
    ]
    merged_ranges = [
        str(cell_range)
        for cell_range in islice(worksheet.merged_cells.ranges, _MAX_DETAIL_ITEMS)
    ]
    return {
        "sheet": _short_text(worksheet.title, 80),
        "sheet_index": sheet_index,
        "state": str(worksheet.sheet_state),
        "worksheet_dimension": str(worksheet.calculate_dimension()),
        "content_used_range": _range_from_bounds(*content_bounds) if content_bounds else None,
        "style_used_range": _range_from_bounds(*style_bounds) if style_bounds else None,
        "profiled_instantiated_cells": len(cells),
        "instantiated_cell_count": instantiated_count,
        "cell_scan_truncated": instantiated_count > len(cells),
        "nonempty_cell_count": nonempty_count,
        "formula_cell_count": len(formula_cells),
        "formula_density": round(len(formula_cells) / nonempty_count, 4) if nonempty_count else 0.0,
        "style_summary": {
            "styled_cell_count": len(styled_cells),
            "styled_blank_cell_count": len(styled_blank_cells),
            "highlighted_cell_count": sum(fill_counts.values()),
            "dominant_style_ids": [
                {"style_id": style_id, "cell_count": count}
                for style_id, count in style_counts.most_common(6)
            ],
            "highlight_fills": [
                {"fill": fill, "cell_count": count}
                for fill, count in fill_counts.most_common(6)
            ],
        },
        "layout_summary": {
            "freeze_panes": str(worksheet.freeze_panes) if worksheet.freeze_panes else None,
            "merged_range_count": len(worksheet.merged_cells.ranges),
            "merged_ranges": merged_ranges,
            "table_count": len(worksheet.tables),
            "tables": tables,
            "hidden_row_count": sum(1 for dimension in worksheet.row_dimensions.values() if dimension.hidden),
            "hidden_column_count": sum(1 for dimension in worksheet.column_dimensions.values() if dimension.hidden),
        },
        "named_ranges": named_ranges[:_MAX_DETAIL_ITEMS],
        "adjacent_formula_patterns": patterns,
        "candidate_target_regions": target_candidates[:_MAX_TARGET_CANDIDATES],
        "preservation_baseline": {
            "nonempty_cells": nonempty_count,
            "formula_cells": len(formula_cells),
            "merged_ranges": len(worksheet.merged_cells.ranges),
            "tables": len(worksheet.tables),
        },
    }


def _trim_profile_to_budget(profile: dict[str, Any], max_tokens: int) -> dict[str, Any]:
    """Fit JSON to a conservative token cap using UTF-8 bytes as the upper bound."""

    max_bytes = max(1200, int(max_tokens))
    result = copy.deepcopy(profile)
    result["profile_budget"] = {
        "max_tokens": max_bytes,
        "accounting": "serialized UTF-8 bytes; a conservative upper bound on tokenizer tokens",
        "truncated": False,
        "serialized_utf8_bytes": 0,
    }

    def over_budget() -> bool:
        return _serialized_bytes(result) > max_bytes

    optional_lists = (
        ("adjacent_formula_patterns", 1),
        ("candidate_target_regions", 2),
        ("named_ranges", 2),
    )
    trimmed = False
    while over_budget():
        changed = False
        for sheet in result.get("sheets") or []:
            for field, minimum in optional_lists:
                values = sheet.get(field)
                if isinstance(values, list) and len(values) > minimum:
                    values.pop()
                    changed = True
                    trimmed = True
            layout = sheet.get("layout_summary") or {}
            for field in ("merged_ranges", "tables"):
                values = layout.get(field)
                if isinstance(values, list) and len(values) > 2:
                    values.pop()
                    changed = True
                    trimmed = True
            style = sheet.get("style_summary") or {}
            for field in ("dominant_style_ids", "highlight_fills"):
                values = style.get(field)
                if isinstance(values, list) and len(values) > 2:
                    values.pop()
                    changed = True
                    trimmed = True
        names = result.get("workbook_named_ranges")
        if isinstance(names, list) and len(names) > 2:
            names.pop()
            changed = True
            trimmed = True
        if not changed:
            break

    sheets = result.get("sheets") or []
    while over_budget() and len(sheets) > 1:
        active_sheet = str(result.get("active_sheet") or "")

        def retention_priority(sheet: dict[str, Any]) -> tuple[int, int]:
            candidates = sheet.get("candidate_target_regions") or []
            has_explicit_target = any(
                "task_text_range" in (candidate.get("evidence") or [])
                for candidate in candidates
                if isinstance(candidate, dict)
            )
            has_formula_gap = any(
                candidate.get("confidence") == "high"
                and "formula_pattern_gap" in (candidate.get("evidence") or [])
                for candidate in candidates
                if isinstance(candidate, dict)
            )
            score = (
                16 * int(has_explicit_target)
                + 8 * int(has_formula_gap)
                + 4 * int(bool(candidates))
                + 2 * int(sheet.get("sheet") == active_sheet)
                + int(int(sheet.get("formula_cell_count") or 0) > 0)
            )
            return score, -int(sheet.get("sheet_index") or 0)

        remove_index = min(range(len(sheets)), key=lambda index: retention_priority(sheets[index]))
        sheets.pop(remove_index)
        result["omitted_sheet_count"] = int(result.get("omitted_sheet_count") or 0) + 1
        trimmed = True

    if over_budget():
        trimmed = True
        for sheet in sheets:
            sheet.pop("adjacent_formula_patterns", None)
            sheet.pop("candidate_target_regions", None)
            sheet.pop("named_ranges", None)
            style = sheet.get("style_summary") or {}
            style.pop("dominant_style_ids", None)
            style.pop("highlight_fills", None)
            layout = sheet.get("layout_summary") or {}
            layout.pop("merged_ranges", None)
            layout.pop("tables", None)
        result["workbook_named_ranges"] = []

    if over_budget():
        trimmed = True
        result["sheets"] = [
            {
                "sheet": sheet.get("sheet"),
                "content_used_range": sheet.get("content_used_range"),
                "formula_cell_count": sheet.get("formula_cell_count"),
                "preservation_baseline": sheet.get("preservation_baseline"),
            }
            for sheet in sheets[:1]
        ]
        result["preservation_contract"] = result.get("preservation_contract", [])[:2]

    result["profile_budget"]["truncated"] = bool(result.get("omitted_sheet_count") or trimmed)
    for _ in range(3):
        result["profile_budget"]["serialized_utf8_bytes"] = _serialized_bytes(result)
    # Updating the byte count can add a few digits. Remove optional policy text
    # before violating the declared hard cap.
    if _serialized_bytes(result) > max_bytes:
        result["profile_budget"].pop("accounting", None)
        for _ in range(3):
            result["profile_budget"]["serialized_utf8_bytes"] = _serialized_bytes(result)
    return result


def profile_workbook(
    path: Path,
    *,
    task_objective: str = "",
    max_tokens: int = DEFAULT_WORKBOOK_PROFILE_TOKEN_LIMIT,
) -> dict[str, Any]:
    """Build a bounded profile from a public workbook and public task text."""

    keep_vba = path.suffix.lower() in {".xlsm", ".xltm"}
    try:
        workbook = load_workbook(
            path,
            data_only=False,
            read_only=False,
            keep_vba=keep_vba,
            keep_links=False,
        )
    except Exception as exc:
        return {
            "schema_version": "dataflow.sdk_public_workbook_profile.v1",
            "path": str(path),
            "read_error": _short_text(f"{type(exc).__name__}: {exc}", 240),
            "profile_policy": {"source": "public_workbook_and_task_text_only"},
        }

    sheet_names = list(workbook.sheetnames)
    task_ranges = _task_ranges(task_objective, sheet_names, workbook.active.title)
    workbook_names, names_by_sheet = _defined_name_summaries(workbook)
    indexed_sheets = list(enumerate(workbook.worksheets, start=1))
    selected_sheets = sorted(
        indexed_sheets,
        key=lambda item: (
            0 if task_ranges.get(item[1].title) else 1,
            0 if item[1].title == workbook.active.title else 1,
            item[0],
        ),
    )[:_MAX_SHEETS]
    selected_sheets.sort(key=lambda item: item[0])
    profile = {
        "schema_version": "dataflow.sdk_public_workbook_profile.v1",
        "path": str(path),
        "workbook_type": path.suffix.lower(),
        "sheet_count": len(sheet_names),
        "active_sheet": _short_text(workbook.active.title, 80),
        "sheets": [
            _sheet_profile(
                worksheet,
                sheet_index=sheet_index,
                task_ranges=task_ranges.get(worksheet.title, []),
                named_ranges=names_by_sheet.get(worksheet.title, []),
            )
            for sheet_index, worksheet in selected_sheets
        ],
        "omitted_sheet_count": max(0, len(sheet_names) - len(selected_sheets)),
        "workbook_named_ranges": workbook_names,
        "target_candidate_policy": {
            "status": "hypotheses_only",
            "priority": [
                "explicit task-text range",
                "gap inside a repeated adjacent-formula pattern",
                "highlighted or styled blank region adjacent to content",
            ],
            "requirement": "verify the chosen sheet and range against public task text before writing",
        },
        "preservation_contract": [
            "declare the exact write set and its public evidence before mutation",
            "prefer the smallest supported target region and fill isolated formula gaps locally",
            "preserve formulas, values, styles, merges, tables, names, dimensions, and sheet order outside the write set",
            "snapshot target and non-target formula counts before editing and verify no unplanned broad overwrite occurred",
            "translate an adjacent formula template so relative and absolute references and outer guards are preserved",
        ],
        "profile_policy": {
            "source": "public_workbook_and_task_text_only",
            "candidate_regions_are_binding": False,
        },
    }
    return _trim_profile_to_budget(profile, max_tokens)
