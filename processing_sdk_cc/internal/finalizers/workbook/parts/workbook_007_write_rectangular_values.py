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
