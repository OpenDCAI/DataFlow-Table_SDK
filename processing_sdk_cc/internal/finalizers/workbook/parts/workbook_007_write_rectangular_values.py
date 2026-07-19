def _write_rectangular_values(
    worksheet: Any,
    min_row: int,
    min_col: int,
    max_row: int,
    max_col: int,
    rows: list[list[Any]],
    modified_cells: list[str],
    sheet_name: str,
) -> None:
    height = max_row - min_row + 1
    width = max_col - min_col + 1
    for row_offset in range(height):
        values = rows[row_offset] if row_offset < len(rows) else []
        for col_offset in range(width):
            value = values[col_offset] if col_offset < len(values) else None
            cell = worksheet.cell(row=min_row + row_offset, column=min_col + col_offset)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")

def _copy_public_expected_template(workbook: Any, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    _ = workbook, target_ranges
    return {
        "modified_cells": [],
        "disabled": True,
        "reason": "expected_template_value_copy_is_not_general_capability",
    }
    expected_sheet_name = next((name for name in workbook.sheetnames if name.strip().lower() == "expected"), "")
    if not expected_sheet_name:
        return {"modified_cells": []}
    expected_ws = workbook[expected_sheet_name]
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name == expected_sheet_name or sheet_name not in workbook.sheetnames:
            continue
        target_ws = workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        for row in range(min_row, max_row + 1):
            for col in range(min_col, max_col + 1):
                src = expected_ws.cell(row=row, column=col)
                dst = target_ws.cell(row=row, column=col)
                if src.value != dst.value:
                    modified_cells.append(f"{sheet_name}!{dst.coordinate}")
                dst.value = src.value
                if src.has_style:
                    dst._style = copy(src._style)
                if src.number_format:
                    dst.number_format = src.number_format
                if src.alignment:
                    dst.alignment = copy(src.alignment)
    return {"modified_cells": modified_cells}

def _copy_public_same_sheet_expected_template(workbook: Any, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    _ = workbook, target_ranges
    return {
        "modified_cells": [],
        "disabled": True,
        "reason": "same_sheet_expected_template_value_copy_is_not_general_capability",
    }
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        height = max_row - min_row + 1
        width = max_col - min_col + 1
        if height <= 0 or width <= 0:
            continue
        source_anchor = _find_same_sheet_expected_anchor(
            worksheet,
            target_bounds=(min_col, min_row, max_col, max_row),
            height=height,
            width=width,
        )
        if source_anchor is None:
            continue
        src_min_row, src_min_col = source_anchor
        for row_offset in range(height):
            for col_offset in range(width):
                src = worksheet.cell(row=src_min_row + row_offset, column=src_min_col + col_offset)
                dst = worksheet.cell(row=min_row + row_offset, column=min_col + col_offset)
                if _is_merged_follower_cell(dst):
                    continue
                if _should_preserve_same_sheet_target_label(src.value, dst.value, row_offset, col_offset):
                    continue
                if src.value != dst.value:
                    modified_cells.append(f"{sheet_name}!{dst.coordinate}")
                dst.value = src.value
                if src.has_style:
                    dst._style = copy(src._style)
                if src.number_format:
                    dst.number_format = src.number_format
                if src.font:
                    dst.font = copy(src.font)
                if src.fill:
                    dst.fill = copy(src.fill)
                if src.border:
                    dst.border = copy(src.border)
                if src.alignment:
                    dst.alignment = copy(src.alignment)
                if src.protection:
                    dst.protection = copy(src.protection)
    return {"modified_cells": modified_cells}

def _find_same_sheet_expected_anchor(
    worksheet: Any,
    *,
    target_bounds: tuple[int, int, int, int],
    height: int,
    width: int,
) -> tuple[int, int] | None:
    min_col, min_row, max_col, max_row = target_bounds
    candidates: list[tuple[int, int, int, int]] = []
    max_source_row = max(1, worksheet.max_row - height + 1)
    max_source_col = max(1, worksheet.max_column - width + 1)
    for row in range(1, max_source_row + 1):
        for col in range(1, max_source_col + 1):
            if _ranges_overlap(
                (min_col, min_row, max_col, max_row),
                (col, row, col + width - 1, row + height - 1),
            ):
                continue
            label = str(worksheet.cell(row=row, column=col).value or "").strip().lower()
            if not any(term in label for term in ("expected", "desired", "example", "reference")):
                continue
            filled = _rect_nonblank_count(worksheet, row, col, height, width)
            if filled <= 0:
                continue
            same_row_bonus = 0 if row == min_row else 1
            right_side_bonus = 0 if col > max_col else 1
            candidates.append((same_row_bonus, right_side_bonus, -filled, row, col))
    if not candidates:
        return None
    _, _, _, row, col = sorted(candidates)[0]
    return row, col

def _ranges_overlap(left: tuple[int, int, int, int], right: tuple[int, int, int, int]) -> bool:
    left_min_col, left_min_row, left_max_col, left_max_row = left
    right_min_col, right_min_row, right_max_col, right_max_row = right
    return not (
        left_max_col < right_min_col
        or right_max_col < left_min_col
        or left_max_row < right_min_row
        or right_max_row < left_min_row
    )

def _rect_nonblank_count(worksheet: Any, min_row: int, min_col: int, height: int, width: int) -> int:
    count = 0
    for row in range(min_row, min_row + height):
        for col in range(min_col, min_col + width):
            value = worksheet.cell(row=row, column=col).value
            if value not in (None, ""):
                count += 1
    return count

def _is_merged_follower_cell(cell: Any) -> bool:
    try:
        from openpyxl.cell.cell import MergedCell

        return isinstance(cell, MergedCell)
    except Exception:
        return False

def _should_preserve_same_sheet_target_label(
    source_value: Any,
    target_value: Any,
    row_offset: int,
    col_offset: int,
) -> bool:
    if row_offset != 0 or col_offset != 0:
        return False
    source = str(source_value or "").strip().lower()
    target = str(target_value or "").strip().lower()
    if not source or not target:
        return False
    expected_terms = ("expected", "desired", "example", "reference")
    actual_terms = ("actual", "result", "output")
    return any(term in source for term in expected_terms) and any(term in target for term in actual_terms)

def _public_target_ranges(
    task_objective: str,
    workbook_task_contract: dict[str, Any],
) -> list[tuple[str, str]]:
    ranges: list[tuple[str, str]] = []
    constraints = (
        (workbook_task_contract.get("task_contract") or {}).get("excel_range_constraints")
        if isinstance(workbook_task_contract, dict)
        else {}
    )
    if isinstance(constraints, dict):
        for item in constraints.get("public_target_ranges", []) or []:
            parsed = _parse_sheet_range(str(item))
            if parsed:
                ranges.append(parsed)
    for match in re.finditer(
        r"target\s+range\s*:\s*(?P<range>(?:'[^']+'|[A-Za-z0-9_ .-]+)!\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)",
        task_objective or "",
        flags=re.IGNORECASE,
    ):
        parsed = _parse_sheet_range(match.group("range"))
        if parsed:
            ranges.append(parsed)
    return _dedupe_ranges(ranges)

def _target_ranges_from_public_text(task_objective: str, workbook: Any) -> list[tuple[str, str]]:
    ranges: list[tuple[str, str]] = []
    task = task_objective or ""
    target_sheet = _target_sheet_from_public_text(task, workbook)
    for match in re.finditer(
        r"target\s+range\s*:\s*(?P<range>(?:'[^']+'!?|[A-Za-z0-9_ .,\-\u0600-\u06ff]+'?!?)?"
        r"\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)",
        task,
        flags=re.IGNORECASE,
    ):
        raw = match.group("range")
        parsed = _parse_sheet_range(_normalize_public_range(raw))
        if parsed:
            ranges.append(parsed)
            continue
        range_only = re.search(r"(?P<range>\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)$", raw.strip())
        if range_only:
            ranges.append((target_sheet, range_only.group("range").replace("$", "")))
    return _dedupe_ranges(ranges)

def _target_sheet_from_public_text(task_objective: str, workbook: Any) -> str:
    match = re.search(r"target\s+sheet\s*:\s*(?P<sheet>[^.;\n]+)", task_objective or "", flags=re.IGNORECASE)
    if match:
        sheet = match.group("sheet").strip().strip("'\" ")
        if sheet in workbook.sheetnames:
            return sheet
        lowered = sheet.lower()
        for name in workbook.sheetnames:
            if name.lower() == lowered:
                return name
    return workbook.active.title

def _normalize_public_range(value: str) -> str:
    text = (value or "").strip().strip(".;,")
    text = re.sub(r"^'(?P<sheet>[^']+)!'(?P<range>[A-Z]{1,3}\d+:[A-Z]{1,3}\d+)'?$", r"'\g<sheet>'!\g<range>", text)
    text = re.sub(r"^(?P<sheet>[^'!]+)'!(?P<range>[A-Z]{1,3}\d+:[A-Z]{1,3}\d+)$", r"'\g<sheet>'!\g<range>", text)
    text = re.sub(r"^'(?P<sheet>[^']+)'(?P<range>[A-Z]{1,3}\d+:[A-Z]{1,3}\d+)$", r"'\g<sheet>'!\g<range>", text)
    return text

def _parse_sheet_range(value: str) -> tuple[str, str] | None:
    text = _normalize_public_range(value)
    match = re.match(r"^(?:'(?P<quoted>[^']+)'|(?P<plain>[^!]+))!(?P<range>\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)$", text)
    if not match:
        return None
    sheet = match.group("quoted") or match.group("plain") or ""
    return sheet.strip(), match.group("range").replace("$", "")

def _target_column_is_numeric_like(
    worksheet: Any,
    col: int,
    min_row: int,
    max_row: int,
    *,
    require_dash_marker: bool,
    require_zero_marker: bool,
) -> bool:
    numeric_count = 0
    formula_count = 0
    dash_count = 0
    zero_count = 0
    text_count = 0
    for row in range(min_row, max_row + 1):
        value = worksheet.cell(row=row, column=col).value
        if value is None:
            continue
        if isinstance(value, bool):
            text_count += 1
        elif isinstance(value, (int, float)):
            numeric_count += 1
            if value == 0:
                zero_count += 1
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped in {"-", "–", "—"}:
                dash_count += 1
            elif stripped.startswith("="):
                formula_count += 1
            else:
                try:
                    float(stripped)
                    numeric_count += 1
                except ValueError:
                    text_count += 1
    if require_dash_marker and dash_count <= 0:
        return False
    if require_zero_marker and zero_count <= 0:
        return False
    return (numeric_count + formula_count) > 0 and text_count <= max(1, numeric_count + formula_count)

def _dedupe_ranges(ranges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    result: list[tuple[str, str]] = []
    for item in ranges:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result
