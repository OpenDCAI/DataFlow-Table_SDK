"""Bounded public-only workbook structure profiling.

The profile is intentionally structural. It helps a code-generating agent bind
the smallest plausible write region without exposing evaluation artifacts or
turning inferred blank regions into authoritative targets.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
from collections import Counter, defaultdict, deque
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterable

from openpyxl import load_workbook
from openpyxl.formula.translate import Translator
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.utils.cell import column_index_from_string

from .intent_classification import public_directive_text
from .workbook_streaming import StreamingWorkbook, is_large_workbook_package


DEFAULT_WORKBOOK_PROFILE_TOKEN_LIMIT = 6000
_MAX_PROFILED_CELLS_PER_SHEET = 50_000
_MAX_CANDIDATE_CELLS_PER_SHEET = 4_000
_MAX_TASK_RANGE_CELLS = 2_500
_MAX_SHEETS = 32
_MAX_FORMULA_PATTERNS = 8
_MAX_TARGET_CANDIDATES = 8
_MAX_DETAIL_ITEMS = 12
_MAX_FORMULA_PATTERN_SPAN = 5_000
_MAX_FORMULA_GAP_V2 = 3
_MAX_ESTIMATED_BYTES_PER_TOKEN = 3
_MAX_TASK_LABEL_ANCHORS = 16
_MAX_LABEL_REFERENCE_DEPTH = 32
_MAX_COMPACT_FRONTIER_GROUPS = 3
_MAX_COMPACT_OUTLIERS = 12

_LABEL_STOP_WORDS = frozenset(
    {
        "a",
        "all",
        "an",
        "and",
        "as",
        "at",
        "by",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
    }
)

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
_TASK_RANGE_RE_V2 = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:(?P<sheet>'[^']+'|[A-Za-z0-9_.-]+)!)?"
    r"(?P<start>\$?[A-Z]{1,3}\$?[1-9][0-9]*)"
    r"(?:\s*:\s*(?P<end>\$?[A-Z]{1,3}\$?[1-9][0-9]*))?"
    r"(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_LABEL_REFERENCE_RE = re.compile(
    r"^=\+?(?:(?:'(?P<quoted_sheet>(?:[^']|'')+)'|"
    r"(?P<plain_sheet>[A-Za-z0-9_ .,&\-]+))!)?"
    r"\$?(?P<column>[A-Z]{1,3})\$?(?P<row>[1-9][0-9]*)$",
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


def _formula_text_value(cell: Any) -> str | None:
    value = cell.value
    if isinstance(value, str):
        return value if value.startswith("=") else None
    text = getattr(value, "text", None)
    return text if isinstance(text, str) and text.startswith("=") else None


def _is_formula(cell: Any) -> bool:
    return cell.data_type == "f" or _formula_text_value(cell) is not None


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


def _font_color_signature(cell: Any) -> str:
    color = getattr(getattr(cell, "font", None), "color", None)
    if color is None:
        return "none"
    if color.type == "rgb" and color.rgb:
        return f"rgb:{str(color.rgb).upper()}"
    if color.type == "indexed" and color.indexed is not None:
        return f"indexed:{int(color.indexed)}"
    if color.type == "theme" and color.theme is not None:
        return f"theme:{int(color.theme)}:{float(color.tint or 0):g}"
    return str(color.type or "none")


def _cell_content_kind(cell: Any) -> str:
    formula = _formula_text_value(cell)
    if formula is not None:
        return "cross_sheet_formula" if "!" in formula else "same_sheet_formula"
    value = cell.value
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if value is None:
        return "blank"
    return "text"


def _translated_formula(cell: Any, target_coordinate: str) -> str | None:
    formula = _formula_text_value(cell)
    if formula is None:
        return None
    try:
        return str(
            Translator(formula, origin=cell.coordinate).translate_formula(
                target_coordinate
            )
        )
    except Exception:
        return None


def _formula_frontier_candidates(
    worksheet: Any,
    formula_cells: list[Any],
) -> list[dict[str, Any]]:
    """Return repeated, style-backed formula frontiers as advisory facts.

    A single formula followed by a blank is weak evidence.  A frontier is
    exposed only when each row has a three-cell translated formula run, the
    next blank cell has the same non-default style, and either another row
    shares the frontier or the target column already contains downstream
    content.  The model still decides whether the task asks to extend it.
    """

    by_row: dict[int, list[Any]] = defaultdict(list)
    for cell in formula_cells:
        if _formula_text_value(cell) is not None:
            by_row[int(cell.row)].append(cell)

    frontier_by_column: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row, row_cells in by_row.items():
        ordered = sorted(row_cells, key=lambda cell: int(cell.column))
        runs: list[list[Any]] = []
        current: list[Any] = []
        current_shape = ""
        for cell in ordered:
            formula = _formula_text_value(cell)
            if formula is None:
                continue
            shape = _formula_shape(
                formula,
                row=int(cell.row),
                column=int(cell.column),
            )
            if (
                current
                and int(cell.column) == int(current[-1].column) + 1
                and shape == current_shape
                and int(cell.style_id or 0) == int(current[-1].style_id or 0)
            ):
                current.append(cell)
                continue
            if current:
                runs.append(current)
            current = [cell]
            current_shape = shape
        if current:
            runs.append(current)

        for run in runs:
            if len(run) < 3:
                continue
            source = run[-1]
            target_column = int(source.column) + 1
            if target_column > int(worksheet.max_column or 0):
                continue
            target = worksheet._cells.get((row, target_column))
            if target is None:
                continue
            if target.value is not None or not _gap_style_matches(target, run):
                continue
            translated = _translated_formula(source, target.coordinate)
            if not translated or "#REF!" in translated.upper():
                continue
            frontier_by_column[target_column].append(
                {
                    "cell": target.coordinate,
                    "source": source.coordinate,
                    "translated_formula": _short_text(translated, 180),
                    "run_length": len(run),
                }
            )

    result: list[dict[str, Any]] = []
    for target_column, candidates in sorted(frontier_by_column.items()):
        downstream_nonempty = sum(
            1
            for (row, column), cell in worksheet._cells.items()
            if column == target_column and cell.value is not None
        )
        if len(candidates) < 2 and downstream_nonempty < 1:
            continue
        evidence = [
            "three_plus_contiguous_translated_formulas",
            "same_nondefault_style_at_blank_frontier",
        ]
        if len(candidates) >= 2:
            evidence.append("same_frontier_column_in_multiple_rows")
        if downstream_nonempty:
            evidence.append("target_column_has_downstream_content")
        result.append(
            {
                "axis": "fill_right",
                "target_column": get_column_letter(target_column),
                "candidate_count": len(candidates),
                "candidate_cells": [
                    item["cell"] for item in candidates[:_MAX_COMPACT_OUTLIERS]
                ],
                "examples": candidates[:2],
                "evidence": evidence,
                "status": "advisory",
            }
        )
    result.sort(
        key=lambda item: (
            -int(item["candidate_count"]),
            str(item["target_column"]),
        )
    )
    return result[:_MAX_COMPACT_FRONTIER_GROUPS]


def _formula_outlier_candidates(
    worksheet: Any,
    formula_cells: list[Any],
) -> list[dict[str, Any]]:
    """Find cells contradicted by agreeing translated formulas on both sides."""

    by_row: dict[int, dict[int, Any]] = defaultdict(dict)
    for cell in formula_cells:
        by_row[int(cell.row)][int(cell.column)] = cell
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row, cells in sorted(by_row.items()):
        for left_column, left in sorted(cells.items()):
            right = cells.get(left_column + 2)
            if right is None:
                continue
            target = worksheet._cells.get((row, left_column + 1))
            if target is None:
                continue
            if not _gap_style_matches(target, (left, right)):
                continue
            translated_left = _translated_formula(left, target.coordinate)
            translated_right = _translated_formula(right, target.coordinate)
            if (
                not translated_left
                or not translated_right
                or translated_left.casefold() != translated_right.casefold()
            ):
                continue
            current = _formula_text_value(target)
            if current is not None and current.casefold() == translated_left.casefold():
                continue
            if target.coordinate in seen:
                continue
            seen.add(target.coordinate)
            result.append(
                {
                    "cell": target.coordinate,
                    "left": left.coordinate,
                    "right": right.coordinate,
                    "translated_formula": _short_text(translated_left, 180),
                    "observed_kind": _cell_content_kind(target),
                    "evidence": "two_sided_formula_translation_consensus",
                    "status": "advisory",
                }
            )
            if len(result) >= _MAX_COMPACT_OUTLIERS:
                return result
    return result


def _font_semantics_summary(cells: list[Any]) -> dict[str, list[dict[str, Any]]]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for cell in cells:
        if cell.value is None:
            continue
        kind = _cell_content_kind(cell)
        if kind not in {"cross_sheet_formula", "same_sheet_formula", "number"}:
            continue
        counts[kind][_font_color_signature(cell)] += 1
    return {
        kind: [
            {"font_color": color, "cell_count": count}
            for color, count in color_counts.most_common(4)
        ]
        for kind, color_counts in sorted(counts.items())
        if color_counts
    }


def compact_sheet_structure(
    worksheet: Any,
    *,
    cells: list[Any] | None = None,
    include_diagnostics: bool = True,
) -> dict[str, Any]:
    """Build a bounded, semantics-free sheet map reusable by profile and tools."""

    materialized = list(cells) if cells is not None else list(
        islice(worksheet._cells.values(), _MAX_PROFILED_CELLS_PER_SHEET)
    )
    content_bounds = _cell_bounds(materialized, require_value=True)
    formula_cells = [cell for cell in materialized if _is_formula(cell)]
    result: dict[str, Any] = {
        "worksheet_dimension": str(worksheet.calculate_dimension()),
        "content_used_range": (
            _range_from_bounds(*content_bounds) if content_bounds else None
        ),
        "nonempty_cell_count": sum(
            1 for cell in materialized if cell.value is not None
        ),
        "formula_cell_count": len(formula_cells),
        "cell_scan_truncated": len(worksheet._cells) > len(materialized),
    }
    if include_diagnostics:
        frontiers = _formula_frontier_candidates(worksheet, formula_cells)
        outliers = _formula_outlier_candidates(worksheet, formula_cells)
        font_summary = _font_semantics_summary(materialized)
        if frontiers:
            result["formula_frontiers"] = frontiers
        if outliers:
            result["formula_outliers"] = outliers
        if font_summary:
            result["font_color_by_content_kind"] = font_summary
    return result


def _task_ranges(task_objective: str, sheet_names: list[str], active_sheet: str) -> dict[str, list[str]]:
    by_sheet: dict[str, list[str]] = defaultdict(list)
    sheet_lookup = {name.casefold(): name for name in sheet_names}
    pattern = _TASK_RANGE_RE_V2 if _workbook_profile_v2_enabled() else _TASK_RANGE_RE
    for match in pattern.finditer(public_directive_text(task_objective or "")):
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
        formula = _formula_text_value(cell)
        if formula is None:
            continue
        grouped[_formula_shape(formula, row=cell.row, column=cell.column)].append(cell)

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
                "example_formula": _short_text(_formula_text_value(cells[0]), 180),
                "normalized_shape": shape,
            }
        )
    patterns.sort(key=lambda item: (-len(item["gap_cells"]), -int(item["formula_count"]), item["range"]))
    return patterns[:_MAX_FORMULA_PATTERNS]


def _formula_patterns_v2(worksheet: Any, formula_cells: list[Any]) -> list[dict[str, Any]]:
    """Describe local formula runs without bridging literals or style boundaries."""

    patterns: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for axis in ("row", "column"):
        grouped: dict[tuple[int, str], list[Any]] = defaultdict(list)
        for cell in formula_cells:
            fixed = int(cell.row if axis == "row" else cell.column)
            formula = _formula_text_value(cell)
            if formula is None:
                continue
            shape = _formula_shape(
                formula, row=int(cell.row), column=int(cell.column)
            )
            grouped[(fixed, shape)].append(cell)

        for (fixed, shape), anchors in grouped.items():
            anchors.sort(
                key=lambda cell: int(cell.column if axis == "row" else cell.row)
            )
            for cluster in _local_formula_clusters(worksheet, anchors, axis=axis):
                if len(cluster) < 2:
                    continue
                positions = [
                    int(cell.column if axis == "row" else cell.row)
                    for cell in cluster
                ]
                span = positions[-1] - positions[0] + 1
                scan_truncated = span > _MAX_FORMULA_PATTERN_SPAN
                gaps: list[str] = []
                if not scan_truncated:
                    for position in range(positions[0], positions[-1] + 1):
                        cell = worksheet.cell(
                            row=fixed if axis == "row" else position,
                            column=position if axis == "row" else fixed,
                        )
                        if cell.value is None and _gap_style_matches(cell, cluster):
                            gaps.append(cell.coordinate)
                bounds = _cell_bounds(cluster)
                if bounds is None:
                    continue
                cell_range = _range_from_bounds(*bounds)
                key = (axis, cell_range, shape)
                if key in seen:
                    continue
                seen.add(key)
                patterns.append(
                    {
                        "range": cell_range,
                        "axis": "fill_right" if axis == "row" else "fill_down",
                        "formula_count": len(cluster),
                        "gap_cells": gaps[:12],
                        "gap_scan_truncated": scan_truncated,
                        "gap_style_verified": True,
                        "anchor_style_id": int(cluster[0].style_id),
                        "anchor": cluster[0].coordinate,
                        "example_formula": _short_text(
                            _formula_text_value(cluster[0]), 180
                        ),
                        "normalized_shape": shape,
                    }
                )

    patterns.sort(
        key=lambda item: (
            -len(item["gap_cells"]),
            -int(item["formula_count"]),
            item["range"],
        )
    )
    return patterns[:_MAX_FORMULA_PATTERNS]


def _local_formula_clusters(
    worksheet: Any,
    anchors: list[Any],
    *,
    axis: str,
) -> list[list[Any]]:
    clusters: list[list[Any]] = []
    current: list[Any] = []
    for anchor in anchors:
        if not current:
            current = [anchor]
            continue
        previous = current[-1]
        previous_position = int(
            previous.column if axis == "row" else previous.row
        )
        position = int(anchor.column if axis == "row" else anchor.row)
        gap = position - previous_position - 1
        compatible = gap <= _MAX_FORMULA_GAP_V2
        if compatible and gap > 0:
            between = [
                worksheet.cell(
                    row=int(anchor.row) if axis == "row" else item,
                    column=item if axis == "row" else int(anchor.column),
                )
                for item in range(previous_position + 1, position)
            ]
            compatible = all(
                cell.value is None and _gap_style_matches(cell, (previous, anchor))
                for cell in between
            )
        if compatible:
            current.append(anchor)
        else:
            clusters.append(current)
            current = [anchor]
    if current:
        clusters.append(current)
    return clusters


def _gap_style_matches(cell: Any, anchors: Iterable[Any]) -> bool:
    styles = {int(anchor.style_id) for anchor in anchors}
    return len(styles) == 1 and next(iter(styles), 0) != 0 and int(cell.style_id) in styles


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
    formula_pattern_builder: Callable[
        [Any, list[Any]], list[dict[str, Any]]
    ] = _formula_patterns,
) -> dict[str, Any]:
    instantiated_count = len(worksheet._cells)
    cells: list[Any] = []
    for index, cell in enumerate(worksheet._cells.values()):
        if index >= _MAX_PROFILED_CELLS_PER_SHEET:
            break
        cells.append(cell)
    compact_structure = compact_sheet_structure(worksheet, cells=cells)

    content_bounds = _cell_bounds(cells, require_value=True)
    style_bounds = _cell_bounds((cell for cell in cells if cell.has_style))
    formula_cells = [cell for cell in cells if _is_formula(cell)]
    nonempty_count = sum(1 for cell in cells if cell.value is not None)
    styled_cells = [cell for cell in cells if cell.has_style]
    styled_blank_cells = [cell for cell in styled_cells if cell.value is None]
    fill_counts = Counter(filter(None, (_fill_key(cell) for cell in cells)))
    style_counts = Counter(int(cell.style_id) for cell in styled_cells)
    patterns = formula_pattern_builder(worksheet, formula_cells)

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
        "formula_frontiers": compact_structure.get("formula_frontiers", []),
        "formula_outliers": compact_structure.get("formula_outliers", []),
        "font_color_by_content_kind": compact_structure.get(
            "font_color_by_content_kind", {}
        ),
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


def _instruction_mentions_sheet(instruction: str, sheet_name: str) -> bool:
    """Match common public prose such as ``in the Forecast sheet``."""

    task = public_directive_text(instruction or "")
    name = str(sheet_name or "").strip()
    if not task or not name:
        return False
    escaped = re.escape(name)
    if re.search(rf"(?:'|\")\s*{escaped}\s*(?:'|\")\s*!?", task, flags=re.IGNORECASE):
        return True
    if re.search(
        rf"(?<![\w])(?:the\s+)?{escaped}\s+(?:(?:work)?sheet|tab)\b",
        task,
        flags=re.IGNORECASE,
    ):
        return True
    target = _canonical_sheet_name(name)
    return any(
        _canonical_sheet_name(match.group("sheet")) == target
        for match in re.finditer(
            r"\b(?:in|from|on|within|to)\s+(?:the\s+)?"
            r"(?P<sheet>[^,.;\n]{1,80}?)(?=\s*[,.;\n]|$)",
            task,
            flags=re.IGNORECASE,
        )
    )


def _canonical_sheet_name(value: str) -> str:
    text = _normalize_label_text(value)
    tokens = [_canonical_label_token(token) for token in text.split()]
    if tokens and tokens[-1] in {"sheet", "worksheet"}:
        tokens.pop()
    return " ".join(tokens)


def _task_label_anchors_v2(worksheet: Any, task_objective: str) -> list[dict[str, Any]]:
    """Expose public cell labels that are independently named by the task."""

    semantic_targets = _workbook_target_hypotheses_enabled()
    scoped_task = (
        _sheet_scoped_task_text(task_objective, worksheet.title)
        if semantic_targets
        else task_objective
    )
    task_normalized = _normalize_label_text(scoped_task)
    task_tokens = {_canonical_label_token(token) for token in task_normalized.split()}
    candidates: list[tuple[int, int, int, dict[str, Any]]] = []
    cells = list(
        islice(
            getattr(worksheet, "_cells", {}).values(),
            _MAX_PROFILED_CELLS_PER_SHEET,
        )
    )
    for cell in cells:
        formula_label_source = ""
        if _is_formula(cell):
            resolved = _resolve_formula_linked_label(worksheet, cell)
            if resolved is None:
                continue
            value, formula_label_source = resolved
        else:
            value = cell.value
            if not isinstance(value, str):
                continue
        label = " ".join(value.replace("\r", " ").replace("\n", " ").split())
        if not 2 <= len(label) <= 80:
            continue
        normalized = _normalize_label_text(label)
        if not normalized or re.fullmatch(r"(?:fy)?20\d{2}[aep]?", normalized):
            continue
        informative = [
            _canonical_label_token(token)
            for token in normalized.split()
            if token not in _LABEL_STOP_WORDS
            and len(token) >= 3
            and any(character.isalpha() for character in token)
        ]
        if not informative:
            continue
        metric_phrase = normalized.rstrip(" %") if semantic_targets else normalized
        phrase_match = any(
            f" {candidate} " in f" {task_normalized} "
            for candidate in {normalized, metric_phrase}
            if candidate
        )
        token_match = all(token in task_tokens for token in informative) and (
            len(informative) >= 2 or len(informative[0]) >= 4
        )
        if not phrase_match and not token_match:
            continue
        adjacent = [
            worksheet.cell(row=cell.row, column=cell.column + offset)
            for offset in range(1, 4)
        ]
        evidence = [
            "exact_public_task_phrase" if phrase_match else "all_label_terms_in_public_task"
        ]
        if formula_label_source:
            evidence.extend(
                [
                    "formula_linked_public_label",
                    f"label_source:{formula_label_source}",
                ]
            )
        if any(item.value is None and int(item.style_id or 0) != 0 for item in adjacent):
            evidence.append("styled_blank_to_right")
        if any(_is_formula(item) for item in adjacent):
            evidence.append("formula_to_right")
        source_only = bool(
            semantic_targets and _task_label_is_source_parameter(scoped_task, label)
        )
        write_ranges, formula_seeds = (
            ([], [])
            if source_only or not semantic_targets
            else _label_row_write_hypotheses(
                worksheet,
                cell,
                resolved_label=label,
            )
        )
        if source_only:
            evidence.append("public_task_source_parameter")
        if write_ranges:
            evidence.append("candidate_write_range_from_public_style_band")
        score = (
            100 * int(phrase_match)
            + 80 * int(bool(write_ranges))
            + 8 * len(informative)
            + min(len(normalized), 40)
            + 4 * int(int(cell.style_id or 0) != 0)
        )
        anchor = {
            "cell": cell.coordinate,
            "label": _short_text(label, 80),
            "evidence": evidence,
        }
        if write_ranges:
            # These ranges are deliberately hypotheses, not a binding write
            # set. They come only from a task-named public label followed by
            # styled blank cells, and still require direct inspection before
            # mutation.
            anchor["candidate_write_ranges"] = write_ranges
        if formula_seeds:
            anchor["adjacent_formula_seeds"] = formula_seeds
        candidates.append(
            (
                score,
                int(cell.row),
                int(cell.column),
                anchor,
            )
        )
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [item[3] for item in candidates[:_MAX_TASK_LABEL_ANCHORS]]


def _resolve_formula_linked_label(
    worksheet: Any,
    cell: Any,
    *,
    visited: frozenset[tuple[str, str]] = frozenset(),
    depth: int = 0,
) -> tuple[str, str] | None:
    """Resolve only exact A1-reference formulas to public text labels."""

    if depth >= _MAX_LABEL_REFERENCE_DEPTH:
        return None
    key = (str(worksheet.title), str(cell.coordinate))
    if key in visited:
        return None
    value = cell.value
    if isinstance(value, str) and not _is_formula(cell):
        return value, f"{worksheet.title}!{cell.coordinate}"
    match = _LABEL_REFERENCE_RE.fullmatch(str(value or "").strip())
    if not match:
        return None
    sheet_name = match.group("quoted_sheet") or match.group("plain_sheet")
    if sheet_name:
        sheet_name = sheet_name.replace("''", "'").strip()
        if sheet_name not in worksheet.parent.sheetnames:
            return None
        source_sheet = worksheet.parent[sheet_name]
    else:
        source_sheet = worksheet
    source = source_sheet[f"{match.group('column').upper()}{match.group('row')}"]
    return _resolve_formula_linked_label(
        source_sheet,
        source,
        visited=visited | {key},
        depth=depth + 1,
    )


def _sheet_scoped_task_text(task_objective: str, sheet_name: str) -> str:
    """Return only public instruction sections assigned to ``sheet_name``."""

    text = public_directive_text(task_objective or "")
    if not text or not sheet_name:
        return text
    section_pattern = re.compile(
        r"(?:^|[.\n])\s*(?:in|on|within)\s+(?:the\s+)?"
        r"(?P<sheet>[^.\n]{1,100}?)\s+(?:work)?sheet\b",
        flags=re.IGNORECASE,
    )
    sections = list(section_pattern.finditer(text))
    normalized_sheet = _normalize_label_text(sheet_name)
    selected: list[str] = []
    for index, match in enumerate(sections):
        if _canonical_sheet_name(match.group("sheet")) != _canonical_sheet_name(normalized_sheet):
            continue
        start = match.start()
        end = sections[index + 1].start() if index + 1 < len(sections) else len(text)
        selected.append(text[start:end].strip())
    return " ".join(selected) if selected else text


def _workbook_target_hypotheses_enabled() -> bool:
    return os.getenv("DF_PROCESSING_SDK_WORKBOOK_TARGET_HYPOTHESES_V1", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
    } or os.getenv("DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
    }


def _task_label_is_source_parameter(task_text: str, label: str) -> bool:
    words = [re.escape(word) for word in _normalize_label_text(label).split() if word != "%"]
    if not words:
        return False
    phrase = r"\s+".join(words)
    return bool(
        re.search(
            rf"\b(?:pre[- ]?defined|existing|given|stated)\b[^.\n]{{0,24}}\b{phrase}\b",
            _normalize_label_text(task_text),
            flags=re.IGNORECASE,
        )
    )


def _label_row_write_hypotheses(
    worksheet: Any,
    label_cell: Any,
    *,
    resolved_label: str = "",
) -> tuple[list[str], list[str]]:
    """Infer narrow, non-binding blank bands beside a public task label.

    The inference is intentionally structural: it uses no evaluator or gold
    workbook and never treats the result as an authorized write set. Numeric
    formats and same-row formula continuity are strong template signals for a
    row that is meant to be completed, while default/general blank spacers are
    excluded.
    """

    max_column = min(int(getattr(worksheet, "max_column", 0) or 0), label_cell.column + 80)
    candidate_columns: list[int] = []
    for column in range(label_cell.column + 1, max_column + 1):
        cell = worksheet.cell(row=label_cell.row, column=column)
        if cell.value is not None or int(cell.style_id or 0) == 0:
            continue
        number_format = str(cell.number_format or "General").strip().casefold()
        non_general_format = number_format not in {"", "general"}
        has_public_header = _column_has_public_header(
            worksheet,
            label_row=label_cell.row,
            column=column,
        )
        same_row_formula = any(
            _is_formula(worksheet.cell(row=label_cell.row, column=neighbor))
            and _style_band_compatible(cell, worksheet.cell(row=label_cell.row, column=neighbor))
            for neighbor in range(max(label_cell.column + 1, column - 2), min(max_column, column + 2) + 1)
            if neighbor != column
        )
        if has_public_header and (non_general_format or same_row_formula):
            candidate_columns.append(column)

    ranges = [
        _column_run_a1(label_cell.row, start, end)
        for start, end in _contiguous_column_runs(candidate_columns)
    ][:4]
    if not ranges:
        return [], []

    seeds: list[str] = []
    for start, end in _contiguous_column_runs(candidate_columns):
        for column in range(max(label_cell.column + 1, start - 3), min(max_column, end + 3) + 1):
            cell = worksheet.cell(row=label_cell.row, column=column)
            if _is_formula(cell):
                seeds.append(cell.coordinate)
        if len(seeds) >= 4:
            break
    return ranges, list(dict.fromkeys(seeds))[:4]


def _column_has_public_header(worksheet: Any, *, label_row: int, column: int) -> bool:
    for row in range(max(1, label_row - 12), label_row):
        if worksheet.cell(row=row, column=column).value not in (None, ""):
            return True
    return False


def _style_band_compatible(left: Any, right: Any) -> bool:
    return bool(
        int(left.style_id or 0) == int(right.style_id or 0)
        or str(left.number_format or "General") == str(right.number_format or "General")
    )


def _contiguous_column_runs(columns: list[int]) -> list[tuple[int, int]]:
    if not columns:
        return []
    ordered = sorted(set(columns))
    runs: list[tuple[int, int]] = []
    start = previous = ordered[0]
    for column in ordered[1:]:
        if column != previous + 1:
            runs.append((start, previous))
            start = column
        previous = column
    runs.append((start, previous))
    return runs


def _column_run_a1(row: int, start: int, end: int) -> str:
    first = f"{get_column_letter(start)}{row}"
    last = f"{get_column_letter(end)}{row}"
    return first if first == last else f"{first}:{last}"


def _normalize_label_text(value: Any) -> str:
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(value or ""))
    return re.sub(r"[^a-z0-9%]+", " ", text.casefold()).strip()


def _canonical_label_token(value: str) -> str:
    """Apply a bounded English inflection rule, never a business vocabulary."""

    token = str(value or "").casefold()
    if len(token) <= 3:
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith(("sses", "xes", "zes", "ches", "shes")):
        return token[:-2]
    if token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


def _trim_profile_v2(
    profile: dict[str, Any],
    *,
    max_tokens: int,
) -> dict[str, Any]:
    """Use a documented token estimate and retain publicly named sheets."""

    max_bytes = max(2_400, int(max_tokens) * _MAX_ESTIMATED_BYTES_PER_TOKEN)
    result = copy.deepcopy(profile)
    result["profile_budget"] = {
        "requested_max_tokens": int(max_tokens),
        "estimated_max_utf8_bytes": max_bytes,
        "accounting": "offline estimate at 3 UTF-8 bytes/token",
        "truncated": False,
        "serialized_utf8_bytes": 0,
        "estimated_tokens": 0,
        "hard_cap_satisfied": False,
    }

    def size() -> int:
        return _serialized_bytes(result)

    def over_budget() -> bool:
        return size() > max_bytes

    trimmed = False
    optional_lists = (
        ("adjacent_formula_patterns", 1),
        ("candidate_target_regions", 2),
        ("task_label_anchors", 4),
        ("formula_frontiers", 0),
        ("formula_outliers", 0),
        ("named_ranges", 2),
    )
    while over_budget():
        changed = False
        for sheet in result.get("sheets") or []:
            for field, minimum in optional_lists:
                values = sheet.get(field)
                if isinstance(values, list) and len(values) > minimum:
                    values.pop()
                    changed = trimmed = True
            for container_name, fields in (
                ("layout_summary", ("merged_ranges", "tables")),
                ("style_summary", ("dominant_style_ids", "highlight_fills")),
            ):
                container = sheet.get(container_name) or {}
                for field in fields:
                    values = container.get(field)
                    if isinstance(values, list) and len(values) > 2:
                        values.pop()
                        changed = trimmed = True
        names = result.get("workbook_named_ranges")
        if isinstance(names, list) and len(names) > 2:
            names.pop()
            changed = trimmed = True
        if not changed:
            break

    sheets = result.get("sheets") or []
    while over_budget() and len(sheets) > 1:
        active = str(result.get("active_sheet") or "")

        def retention_priority(sheet: dict[str, Any]) -> tuple[int, int]:
            candidates = sheet.get("candidate_target_regions") or []
            explicit = any(
                "task_text_range" in (candidate.get("evidence") or [])
                for candidate in candidates
                if isinstance(candidate, dict)
            )
            formula_gap = any(
                "formula_pattern_gap" in (candidate.get("evidence") or [])
                for candidate in candidates
                if isinstance(candidate, dict)
            )
            score = (
                64 * int(bool(sheet.get("task_sheet_mentioned")))
                + 32 * int(explicit)
                + 8 * int(formula_gap)
                + 4 * int(bool(candidates))
                + 2 * int(sheet.get("sheet") == active)
                + int(int(sheet.get("formula_cell_count") or 0) > 0)
            )
            return score, -int(sheet.get("sheet_index") or 0)

        remove_index = min(
            range(len(sheets)),
            key=lambda index: retention_priority(sheets[index]),
        )
        sheets.pop(remove_index)
        result["omitted_sheet_count"] = int(
            result.get("omitted_sheet_count") or 0
        ) + 1
        trimmed = True

    if over_budget():
        for sheet in sheets:
            for field in (
                "adjacent_formula_patterns",
                "candidate_target_regions",
                "task_label_anchors",
                "formula_frontiers",
                "formula_outliers",
                "font_color_by_content_kind",
                "named_ranges",
            ):
                sheet.pop(field, None)
            for container_name in ("style_summary", "layout_summary"):
                container = sheet.get(container_name) or {}
                for field in (
                    "dominant_style_ids",
                    "highlight_fills",
                    "merged_ranges",
                    "tables",
                ):
                    container.pop(field, None)
        result["workbook_named_ranges"] = []
        trimmed = True

    if over_budget():
        result["sheets"] = [
            {
                "sheet": sheet.get("sheet"),
                "sheet_index": sheet.get("sheet_index"),
                "task_sheet_mentioned": sheet.get("task_sheet_mentioned"),
                "content_used_range": sheet.get("content_used_range"),
                "formula_cell_count": sheet.get("formula_cell_count"),
                "preservation_baseline": sheet.get("preservation_baseline"),
            }
            for sheet in sorted(
                sheets,
                key=lambda item: (
                    not bool(item.get("task_sheet_mentioned")),
                    int(item.get("sheet_index") or 0),
                ),
            )[:2]
        ]
        result["preservation_contract"] = result.get(
            "preservation_contract", []
        )[:3]
        trimmed = True

    budget = result["profile_budget"]
    budget["truncated"] = bool(result.get("omitted_sheet_count") or trimmed)
    for _ in range(12):
        serialized = size()
        previous = (
            budget["serialized_utf8_bytes"],
            budget["estimated_tokens"],
            budget["hard_cap_satisfied"],
        )
        budget["serialized_utf8_bytes"] = serialized
        budget["estimated_tokens"] = math.ceil(
            serialized / _MAX_ESTIMATED_BYTES_PER_TOKEN
        )
        budget["hard_cap_satisfied"] = serialized <= max_bytes
        current = (
            budget["serialized_utf8_bytes"],
            budget["estimated_tokens"],
            budget["hard_cap_satisfied"],
        )
        if current == previous:
            break
    # The accounting fields contribute to their own serialized size. At the
    # exact boundary, the final digit update can add a few bytes after all
    # optional profile content has already been trimmed. Drop only the
    # explanatory accounting string and converge once more; evidence stays
    # unchanged and the declared hard cap remains truthful.
    if size() > max_bytes:
        budget.pop("accounting", None)
        for _ in range(12):
            serialized = size()
            previous = (
                budget["serialized_utf8_bytes"],
                budget["estimated_tokens"],
                budget["hard_cap_satisfied"],
            )
            budget["serialized_utf8_bytes"] = serialized
            budget["estimated_tokens"] = math.ceil(
                serialized / _MAX_ESTIMATED_BYTES_PER_TOKEN
            )
            budget["hard_cap_satisfied"] = serialized <= max_bytes
            current = (
                budget["serialized_utf8_bytes"],
                budget["estimated_tokens"],
                budget["hard_cap_satisfied"],
            )
            if current == previous:
                break
    return result


def _compact_catalog_sheet(
    *,
    sheet_index: int,
    sheet_name: str,
    sheet_profile: dict[str, Any] | None,
    task_sheet_mentioned: bool,
) -> dict[str, Any]:
    """Keep one cheap fact record for every sheet even when details are trimmed."""

    item: dict[str, Any] = {
        "sheet_index": sheet_index,
        "sheet": _short_text(sheet_name, 80),
    }
    if task_sheet_mentioned:
        item["task_sheet_mentioned"] = True
    if not sheet_profile:
        return item
    item.update(
        {
            "dimension": sheet_profile.get("worksheet_dimension"),
            "used_range": sheet_profile.get("content_used_range"),
            "nonempty_cells": sheet_profile.get("nonempty_cell_count"),
            "formula_cells": sheet_profile.get("formula_cell_count"),
        }
    )
    frontiers = sheet_profile.get("formula_frontiers") or []
    if frontiers:
        frontier = frontiers[0]
        item["formula_frontier"] = {
            "target_column": frontier.get("target_column"),
            "candidate_count": frontier.get("candidate_count"),
            "candidate_cells": list(frontier.get("candidate_cells") or [])[:8],
            "example": (list(frontier.get("examples") or [])[:1] or [None])[0],
            "status": "advisory",
        }
    outliers = sheet_profile.get("formula_outliers") or []
    if outliers:
        item["formula_outliers"] = [
            {
                "cell": outlier.get("cell"),
                "translated_formula": outlier.get("translated_formula"),
                "observed_kind": outlier.get("observed_kind"),
                "status": "advisory",
            }
            for outlier in outliers[:4]
        ]
    font_summary = sheet_profile.get("font_color_by_content_kind") or {}
    if font_summary:
        item["font_colors"] = {
            kind: list(values)[:3]
            for kind, values in font_summary.items()
            if isinstance(values, list)
        }
    return item


def _profile_workbook_v2(
    path: Path,
    *,
    task_objective: str,
    max_tokens: int,
) -> dict[str, Any]:
    """Profile a workbook with complete sheet discovery and local gap evidence."""

    if is_large_workbook_package(path):
        return _profile_workbook_v2_streaming(
            path,
            task_objective=task_objective,
            max_tokens=max_tokens,
        )

    from .workbook_sheet_roles import task_explicitly_mentions_sheet

    keep_vba = path.suffix.lower() in {".xlsm", ".xltm"}
    workbook = None
    try:
        workbook = load_workbook(
            path,
            data_only=False,
            read_only=False,
            keep_vba=keep_vba,
            keep_links=False,
        )
        sheet_names = list(workbook.sheetnames)
        active_sheet = workbook.active.title
        active_task = public_directive_text(task_objective)
        task_ranges = _task_ranges(task_objective, sheet_names, active_sheet)
        mentioned = {
            name
            for name in sheet_names
            if task_explicitly_mentions_sheet(active_task, name)
            or _instruction_mentions_sheet(active_task, name)
        }
        workbook_names, names_by_sheet = _defined_name_summaries(workbook)
        indexed_sheets = list(enumerate(workbook.worksheets, start=1))
        selected_sheets = sorted(
            indexed_sheets,
            key=lambda item: (
                0 if task_ranges.get(item[1].title) else 1,
                0 if item[1].title in mentioned else 1,
                0 if item[1].title == active_sheet else 1,
                item[0],
            ),
        )[:_MAX_SHEETS]
        selected_sheets.sort(key=lambda item: item[0])
        sheets = []
        for sheet_index, worksheet in selected_sheets:
            sheet = _sheet_profile(
                worksheet,
                sheet_index=sheet_index,
                task_ranges=task_ranges.get(worksheet.title, []),
                named_ranges=names_by_sheet.get(worksheet.title, []),
                formula_pattern_builder=_formula_patterns_v2,
            )
            sheet["task_sheet_mentioned"] = worksheet.title in mentioned
            label_anchors = (
                _task_label_anchors_v2(worksheet, task_objective)
                if not mentioned or worksheet.title in mentioned
                else []
            )
            if label_anchors:
                sheet["task_label_anchors"] = label_anchors
            sheets.append(sheet)

        profile_by_name = {
            str(sheet.get("sheet") or ""): sheet for sheet in sheets
        }

        profile = {
            "schema_version": "dataflow.sdk_public_workbook_profile.v2",
            "path": str(path),
            "workbook_type": path.suffix.lower(),
            "sheet_count": len(sheet_names),
            "active_sheet": _short_text(active_sheet, 80),
            "sheet_catalog": [
                _compact_catalog_sheet(
                    sheet_index=index,
                    sheet_name=name,
                    sheet_profile=profile_by_name.get(name),
                    task_sheet_mentioned=name in mentioned,
                )
                for index, name in enumerate(sheet_names, start=1)
            ],
            "task_mentioned_sheets": sorted(mentioned, key=sheet_names.index),
            "sheets": sheets,
            "omitted_sheet_count": max(0, len(sheet_names) - len(selected_sheets)),
            "workbook_named_ranges": workbook_names,
            "target_candidate_policy": {
                "status": "hypotheses_only",
                "priority": [
                    "explicit task-text range",
                    "task-mentioned sheet with local label/formula evidence",
                    "cell label independently named by the public task",
                    "style-matched gap inside one contiguous adjacent-formula run",
                    "highlighted or styled blank region adjacent to content",
                ],
                "requirement": "verify the chosen sheet and range against public task text before writing",
            },
            "preservation_contract": [
                "declare the exact write set and its public evidence before mutation",
                "prefer the smallest supported target region and fill isolated formula gaps locally",
                "preserve formulas, values, styles, merges, tables, names, dimensions, and sheet order outside the write set",
                "never bridge a literal cell, unstyled spacer, or style boundary when inferring a formula run",
                "translate an adjacent formula template so relative and absolute references and outer guards are preserved",
            ],
            "profile_policy": {
                "source": "public_workbook_and_task_text_only",
                "candidate_regions_are_binding": False,
                "sheet_catalog_is_complete_fact_map": True,
                "formula_frontiers_and_outliers_are_binding": False,
                "workbook_profile_v2": True,
            },
        }
        return _trim_profile_v2(profile, max_tokens=max_tokens)
    except Exception as exc:
        return {
            "schema_version": "dataflow.sdk_public_workbook_profile.v2",
            "path": str(path),
            "read_error": _short_text(f"{type(exc).__name__}: {exc}", 240),
            "profile_policy": {
                "source": "public_workbook_and_task_text_only",
                "workbook_profile_v2": True,
            },
        }
    finally:
        if workbook is not None:
            workbook.close()


def _profile_workbook_v2_streaming(
    path: Path,
    *,
    task_objective: str,
    max_tokens: int,
) -> dict[str, Any]:
    """Profile multi-million-cell templates without materializing styled blanks."""

    from .workbook_sheet_roles import task_explicitly_mentions_sheet

    try:
        with StreamingWorkbook(path) as workbook:
            sheet_names = list(workbook.sheet_names)
            active_sheet = workbook.active_sheet
            active_task = public_directive_text(task_objective)
            task_ranges = _task_ranges(task_objective, sheet_names, active_sheet)
            mentioned = {
                name
                for name in sheet_names
                if task_explicitly_mentions_sheet(active_task, name)
                or _instruction_mentions_sheet(active_task, name)
            }
            indexed = list(enumerate(sheet_names, start=1))
            selected = sorted(
                indexed,
                key=lambda item: (
                    0 if task_ranges.get(item[1]) else 1,
                    0 if item[1] in mentioned else 1,
                    0 if item[1] == active_sheet else 1,
                    item[0],
                ),
            )[:_MAX_SHEETS]
            selected.sort(key=lambda item: item[0])
            sheets: list[dict[str, Any]] = []
            for sheet_index, sheet_name in selected:
                stats = workbook.sheet_stats(sheet_name)
                label_anchors = (
                    _streaming_task_label_anchors(workbook, sheet_name, task_objective)
                    if sheet_name in mentioned
                    else []
                )
                candidates = [
                    {
                        "range": a1_range,
                        "confidence": "high",
                        "evidence": ["task_text_range"],
                        "inspection_truncated": True,
                    }
                    for a1_range in task_ranges.get(sheet_name, [])
                ]
                for anchor in label_anchors:
                    for a1_range in anchor.get("candidate_write_ranges") or []:
                        candidates.append(
                            {
                                "range": a1_range,
                                "confidence": (
                                    "high" if anchor.get("adjacent_formula_seeds") else "medium"
                                ),
                                "evidence": [
                                    "public_task_named_label",
                                    "streaming_style_band",
                                ],
                                "inspection_truncated": False,
                            }
                        )
                sheets.append(
                    {
                        "sheet": sheet_name,
                        "sheet_index": sheet_index,
                        "state": "visible",
                        "worksheet_dimension": stats.get("worksheet_dimension"),
                        "content_used_range": stats.get("worksheet_dimension"),
                        "style_used_range": stats.get("worksheet_dimension"),
                        "profiled_instantiated_cells": 0,
                        "instantiated_cell_count": stats.get("instantiated_cell_count"),
                        "cell_scan_truncated": True,
                        "nonempty_cell_count": None,
                        "formula_cell_count": stats.get("formula_cell_count"),
                        "formula_density": None,
                        "style_summary": {
                            "streaming_scan": True,
                            "styled_cell_count": None,
                            "styled_blank_cell_count": None,
                        },
                        "layout_summary": {
                            "merged_range_count": stats.get("merged_range_count"),
                            "merged_ranges": stats.get("merged_ranges") or [],
                            "table_count": None,
                            "tables": [],
                        },
                        "named_ranges": [],
                        "adjacent_formula_patterns": [],
                        "task_label_anchors": label_anchors,
                        "candidate_target_regions": candidates,
                        "preservation_baseline": {
                            "instantiated_cells": stats.get("instantiated_cell_count"),
                            "formula_cells": stats.get("formula_cell_count"),
                            "merged_ranges": stats.get("merged_range_count"),
                        },
                        "task_sheet_mentioned": sheet_name in mentioned,
                        "streaming_large_workbook_profile": True,
                    }
                )
            profile_by_name = {
                str(sheet.get("sheet") or ""): sheet for sheet in sheets
            }
            profile = {
                "schema_version": "dataflow.sdk_public_workbook_profile.v2",
                "path": str(path),
                "workbook_type": path.suffix.lower(),
                "sheet_count": len(sheet_names),
                "active_sheet": active_sheet,
                "sheet_catalog": [
                    _compact_catalog_sheet(
                        sheet_index=index,
                        sheet_name=name,
                        sheet_profile=profile_by_name.get(name),
                        task_sheet_mentioned=name in mentioned,
                    )
                    for index, name in indexed
                ],
                "task_mentioned_sheets": sorted(mentioned, key=sheet_names.index),
                "sheets": sheets,
                "omitted_sheet_count": max(0, len(sheet_names) - len(selected)),
                "workbook_named_ranges": [],
                "target_candidate_policy": {
                    "status": "explicit_ranges_only_for_streaming_large_workbook",
                    "requirement": "bind inferred targets by direct public inspection before mutation",
                },
                "preservation_contract": [
                    "declare the exact public write set before mutation",
                    "preserve package structure and every cell outside the write set",
                    "use streaming validation for multi-million-cell templates",
                ],
                "profile_policy": {
                    "source": "public_workbook_and_task_text_only",
                    "candidate_regions_are_binding": False,
                    "sheet_catalog_is_complete_fact_map": True,
                    "formula_frontiers_and_outliers_are_binding": False,
                    "workbook_profile_v2": True,
                    "streaming_large_workbook_profile": True,
                    "worksheet_xml_bytes": workbook.worksheet_xml_bytes,
                    "styled_blank_cells_materialized": False,
                },
            }
            return _trim_profile_v2(profile, max_tokens=max_tokens)
    except Exception as exc:
        return {
            "schema_version": "dataflow.sdk_public_workbook_profile.v2",
            "path": str(path),
            "read_error": _short_text(f"{type(exc).__name__}: {exc}", 240),
            "profile_policy": {
                "source": "public_workbook_and_task_text_only",
                "workbook_profile_v2": True,
                "streaming_large_workbook_profile": True,
            },
        }


def _streaming_task_label_anchors(
    workbook: StreamingWorkbook,
    sheet_name: str,
    task_objective: str,
) -> list[dict[str, Any]]:
    scoped_task = _sheet_scoped_task_text(task_objective, sheet_name)
    task_normalized = _normalize_label_text(scoped_task)
    task_tokens = {_canonical_label_token(token) for token in task_normalized.split()}
    candidates: list[tuple[int, int, int, dict[str, Any]]] = []
    row_number = 0
    row_cells: dict[int, Any] = {}
    last_nonempty: dict[int, int] = {}

    def process_row() -> None:
        if not row_cells:
            return
        for cell in row_cells.values():
            if not isinstance(cell.value, str):
                continue
            label = " ".join(cell.value.replace("\r", " ").replace("\n", " ").split())
            if not 2 <= len(label) <= 80:
                continue
            normalized = _normalize_label_text(label)
            if not normalized:
                continue
            informative = [
                _canonical_label_token(token)
                for token in normalized.split()
                if token not in _LABEL_STOP_WORDS
                and len(token) >= 3
                and any(character.isalpha() for character in token)
            ]
            if not informative:
                continue
            metric_phrase = normalized.rstrip(" %")
            phrase_match = any(
                f" {value} " in f" {task_normalized} "
                for value in {normalized, metric_phrase}
                if value
            )
            token_match = all(token in task_tokens for token in informative) and (
                len(informative) >= 2 or len(informative[0]) >= 4
            )
            if not phrase_match and not token_match:
                continue
            source_only = _task_label_is_source_parameter(scoped_task, label)
            ranges, seeds = (
                ([], [])
                if source_only
                else _streaming_label_row_write_hypotheses(
                    workbook,
                    row_cells,
                    label_column=cell.column,
                    row=cell.row,
                    last_nonempty=last_nonempty,
                )
            )
            evidence = [
                "exact_public_task_phrase" if phrase_match else "all_label_terms_in_public_task"
            ]
            if cell.formula:
                evidence.append("formula_cached_public_label")
            if source_only:
                evidence.append("public_task_source_parameter")
            if ranges:
                evidence.append("candidate_write_range_from_public_style_band")
            anchor = {
                "cell": cell.coordinate,
                "label": label,
                "evidence": evidence,
            }
            if ranges:
                anchor["candidate_write_ranges"] = ranges
            if seeds:
                anchor["adjacent_formula_seeds"] = seeds
            score = (
                100 * int(phrase_match)
                + 80 * int(bool(ranges))
                + 8 * len(informative)
                + min(len(normalized), 40)
                + 4 * int(bool(cell.style_id))
            )
            candidates.append((score, cell.row, cell.column, anchor))

    for cell in workbook.iter_cells(sheet_name):
        if row_cells and cell.row != row_number:
            process_row()
            for prior in row_cells.values():
                if prior.semantic_value not in (None, ""):
                    last_nonempty[prior.column] = prior.row
            row_cells = {}
        row_number = cell.row
        row_cells[cell.column] = cell
    process_row()
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [item[3] for item in candidates[:_MAX_TASK_LABEL_ANCHORS]]


def _streaming_label_row_write_hypotheses(
    workbook: StreamingWorkbook,
    row_cells: dict[int, Any],
    *,
    label_column: int,
    row: int,
    last_nonempty: dict[int, int],
) -> tuple[list[str], list[str]]:
    max_column = min(max(row_cells, default=label_column), label_column + 80)
    candidates: list[int] = []
    for column in range(label_column + 1, max_column + 1):
        cell = row_cells.get(column)
        if cell is None or cell.semantic_value not in (None, "") or not cell.style_id:
            continue
        has_header = 0 < row - int(last_nonempty.get(column, -10_000)) <= 12
        number_format = workbook.number_format(cell.style_id).strip().casefold()
        same_row_formula = any(
            neighbor is not None
            and bool(neighbor.formula)
            and (
                neighbor.style_id == cell.style_id
                or workbook.number_format(neighbor.style_id) == workbook.number_format(cell.style_id)
            )
            for neighbor_column in range(max(label_column + 1, column - 2), min(max_column, column + 2) + 1)
            if neighbor_column != column
            for neighbor in [row_cells.get(neighbor_column)]
        )
        if has_header and (number_format not in {"", "general"} or same_row_formula):
            candidates.append(column)
    runs = _contiguous_column_runs(candidates)
    ranges = [_column_run_a1(row, start, end) for start, end in runs[:4]]
    seeds: list[str] = []
    for start, end in runs:
        for column in range(max(label_column + 1, start - 3), min(max_column, end + 3) + 1):
            cell = row_cells.get(column)
            if cell is not None and cell.formula:
                seeds.append(cell.coordinate)
        if len(seeds) >= 4:
            break
    return ranges, list(dict.fromkeys(seeds))[:4]


def _workbook_profile_v2_enabled() -> bool:
    return os.getenv("DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2", "1").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
    } or os.getenv("DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1", "1").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
    }


def profile_workbook(
    path: Path,
    *,
    task_objective: str = "",
    max_tokens: int = DEFAULT_WORKBOOK_PROFILE_TOKEN_LIMIT,
) -> dict[str, Any]:
    """Build a bounded profile from a public workbook and public task text."""

    if _workbook_profile_v2_enabled():
        return _profile_workbook_v2(
            path,
            task_objective=task_objective,
            max_tokens=max_tokens,
        )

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
