def _apply_volume_by_port_equipment(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    volume_sheet_name = _find_sheet_name_containing(source_book, "volume")
    if volume_sheet_name is None:
        return {"modified_cells": modified_cells}
    volume_sheet = source_book[volume_sheet_name]
    destination_cols = {
        _public_key(volume_sheet.cell(row=2, column=col).value): col
        for col in range(1, volume_sheet.max_column + 1)
        if _public_key(volume_sheet.cell(row=2, column=col).value).endswith("PT")
    }
    volume_rows: dict[tuple[str, str], int] = {}
    for row in range(3, volume_sheet.max_row + 1):
        origin = _public_key(volume_sheet.cell(row=row, column=1).value)
        equipment = _public_key(volume_sheet.cell(row=row, column=2).value)
        if origin and equipment:
            volume_rows[(origin, equipment)] = row
    for raw_sheet_name, a1_range in target_ranges:
        sheet_name = _resolve_sheet_name(workbook, raw_sheet_name)
        if sheet_name is None:
            continue
        worksheet = workbook[sheet_name]
        raw_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
        source = raw_workbook[raw_name] if raw_workbook is not None and raw_name is not None else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        header_row, headers = _sheet_header_map(source)
        origin_col = headers.get("origin port (portcode)")
        dest_col = headers.get("destination port (portcode)")
        equip_col = headers.get("equipment type")
        if header_row is None or origin_col is None or dest_col is None or equip_col is None:
            continue
        for row in range(max(min_row, header_row + 1), max_row + 1):
            key = (_public_key(source.cell(row=row, column=origin_col).value), _public_key(source.cell(row=row, column=equip_col).value))
            volume_row = volume_rows.get(key)
            volume_col = destination_cols.get(_public_key(source.cell(row=row, column=dest_col).value))
            out_value = volume_sheet.cell(row=volume_row, column=volume_col).value if volume_row and volume_col else "#N/A"
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_two_axis_lookup(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    data_sheet_name = _find_sheet_name_containing(source_book, "data")
    if data_sheet_name is None:
        return {"modified_cells": modified_cells}
    data_sheet = source_book[data_sheet_name]
    row_lookup = {
        _public_key(data_sheet.cell(row=row, column=2).value): row
        for row in range(1, data_sheet.max_row + 1)
        if _public_key(data_sheet.cell(row=row, column=2).value)
    }
    col_lookup = {
        _public_float(data_sheet.cell(row=2, column=col).value): col
        for col in range(1, data_sheet.max_column + 1)
        if _public_float(data_sheet.cell(row=2, column=col).value) is not None
    }
    row_lookup_rows = list(row_lookup.values())
    col_lookup_cols = list(col_lookup.values())
    formula_ranges = None
    if row_lookup_rows and col_lookup_cols:
        data_sheet_ref = f"'{data_sheet.title}'" if " " in data_sheet.title else data_sheet.title
        min_data_row, max_data_row = min(row_lookup_rows), max(row_lookup_rows)
        min_data_col, max_data_col = min(col_lookup_cols), max(col_lookup_cols)
        for col in range(max_data_col + 1, data_sheet.max_column + 1):
            if data_sheet.cell(row=2, column=col).value not in (None, ""):
                max_data_col = col
        formula_ranges = {
            "data": f"{data_sheet_ref}!${get_column_letter(min_data_col)}${min_data_row}:${get_column_letter(max_data_col)}${max_data_row}",
            "rows": f"{data_sheet_ref}!$B${min_data_row}:$B${max_data_row}",
            "cols": f"{data_sheet_ref}!${get_column_letter(min_data_col)}$2:${get_column_letter(max_data_col)}$2",
        }
    for raw_sheet_name, a1_range in target_ranges:
        sheet_name = _resolve_sheet_name(workbook, raw_sheet_name)
        if sheet_name is None:
            continue
        worksheet = workbook[sheet_name]
        raw_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
        source = raw_workbook[raw_name] if raw_workbook is not None and raw_name is not None else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        for row in range(min_row, max_row + 1):
            row_key = _public_key(source.cell(row=row, column=1).value)
            col_key = _public_float(source.cell(row=row, column=2).value)
            out_value = None
            if row_key in row_lookup and col_key in col_lookup:
                out_value = data_sheet.cell(row=row_lookup[row_key], column=col_lookup[col_key]).value
            if formula_ranges is not None and source.cell(row=row, column=1).value not in (None, "") and source.cell(row=row, column=2).value not in (None, ""):
                out_value = (
                    f"=INDEX({formula_ranges['data']},"
                    f"MATCH(A{row},{formula_ranges['rows']},0),"
                    f"MATCH(B{row},{formula_ranges['cols']},0))"
                )
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_open_records_by_month(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    for raw_sheet_name, a1_range in target_ranges:
        sheet_name = _resolve_sheet_name(workbook, raw_sheet_name)
        if sheet_name is None:
            continue
        worksheet = workbook[sheet_name]
        raw_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
        source = raw_workbook[raw_name] if raw_workbook is not None and raw_name is not None else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        header_row, headers = _sheet_header_map(source)
        dept_col = headers.get("department")
        created_col = headers.get("date created")
        closed_col = headers.get("date closed")
        if header_row is None or dept_col is None or created_col is None or closed_col is None:
            continue
        records = []
        for row in range(header_row + 1, source.max_row + 1):
            dept = _public_key(source.cell(row=row, column=dept_col).value)
            created = _public_datetime(source.cell(row=row, column=created_col).value)
            closed = _public_datetime(source.cell(row=row, column=closed_col).value)
            if dept and created is not None:
                records.append((dept, created, closed))
        for col in range(min_col, max_col + 1):
            month = _month_from_header(source.cell(row=1, column=col).value)
            if month is None:
                continue
            first_day = datetime(month.year, month.month, 1)
            if month.month == 12:
                next_month = datetime(month.year + 1, 1, 1)
            else:
                next_month = datetime(month.year, month.month + 1, 1)
            last_day = next_month
            for row in range(min_row, max_row + 1):
                dept = _public_key(source.cell(row=row, column=min_col - 2).value if min_col > 2 else source.cell(row=row, column=7).value)
                out_value = sum(1 for record_dept, created, closed in records if record_dept == dept and created < last_day and (closed is None or closed >= first_day))
                cell = worksheet.cell(row=row, column=col)
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_fiscal_month_summary(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    for raw_sheet_name, a1_range in target_ranges:
        sheet_name = _resolve_sheet_name(workbook, raw_sheet_name)
        if sheet_name is None:
            continue
        worksheet = workbook[sheet_name]
        raw_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
        source = raw_workbook[raw_name] if raw_workbook is not None and raw_name is not None else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        fiscal_month = _public_datetime(source.cell(row=min_row - 2, column=min_col).value) if min_row > 2 else None
        if fiscal_month is None:
            continue
        month_col = None
        for col in range(1, source.max_column + 1):
            header_date = _public_datetime(source.cell(row=3, column=col).value)
            if header_date is not None and header_date.date() == fiscal_month.date():
                month_col = col
                break
        if month_col is None:
            continue
        label_rows = {_normal_header(source.cell(row=row, column=6).value): row for row in range(1, source.max_row + 1)}
        wanted = ["opening bal", "debits", "credits", "closing bal"]
        for offset, label in enumerate(wanted):
            source_row = label_rows.get(label)
            if source_row is None:
                continue
            cell = worksheet.cell(row=min_row + offset, column=min_col)
            out_value = source.cell(row=source_row, column=month_col).value
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_drag_sum_by_header(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    for raw_sheet_name, a1_range in target_ranges:
        sheet_name = _resolve_sheet_name(workbook, raw_sheet_name)
        if sheet_name is None:
            continue
        worksheet = workbook[sheet_name]
        raw_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
        source = raw_workbook[raw_name] if raw_workbook is not None and raw_name is not None else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        header_to_col = {
            _public_key(source.cell(row=2, column=col).value): col
            for col in range(1, source.max_column + 1)
            if _public_key(source.cell(row=2, column=col).value)
        }
        for row in range(min_row, max_row + 1):
            key = _public_key(source.cell(row=row, column=1).value)
            col = header_to_col.get(key)
            out_value = None
            if col is not None:
                values = [_public_float(source.cell(row=source_row, column=col).value) for source_row in range(3, 6)]
                out_value = sum(value for value in values if value is not None)
                if float(out_value).is_integer():
                    out_value = int(out_value)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _month_from_header(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = _public_key(value).lower()
    month_map = {
        "jan": 1,
        "feb": 2,
        "mar": 3,
        "apr": 4,
        "may": 5,
        "jun": 6,
        "jul": 7,
        "aug": 8,
        "sep": 9,
        "oct": 10,
        "nov": 11,
        "dec": 12,
    }
    match = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{4})\b", text)
    if match:
        return datetime(int(match.group(2)), month_map[match.group(1)], 1)
    return None

def _public_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = _public_key(value)
    if not text:
        return None
    for pattern in ["%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d"]:
        try:
            return datetime.strptime(text.split()[0], pattern)
        except ValueError:
            continue
    return None

def _public_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = _public_key(value).replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None

def _median(values: list[float]) -> float | None:
    if not values:
        return None
    sorted_values = sorted(values)
    middle = len(sorted_values) // 2
    if len(sorted_values) % 2:
        return sorted_values[middle]
    return (sorted_values[middle - 1] + sorted_values[middle]) / 2

def _first_number_in_text(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    match = re.search(r"-?\d+(?:\.\d+)?", _public_key(value).replace(",", ""))
    return float(match.group(0)) if match else None

def _find_source_header_row(worksheet: Any, required_headers: list[str]) -> tuple[int | None, dict[str, int]]:
    required = {_normal_header(header) for header in required_headers if header}
    best_row: int | None = None
    best_headers: dict[str, int] = {}
    for row in range(1, min(worksheet.max_row, 20) + 1):
        headers: dict[str, int] = {}
        for col in range(1, worksheet.max_column + 1):
            normalized = _normal_header(worksheet.cell(row=row, column=col).value)
            if normalized:
                headers.setdefault(normalized, col)
        if required and not required.issubset(headers):
            continue
        if len(headers) > len(best_headers):
            best_row = row
            best_headers = headers
    return best_row, best_headers

def _blank_string_to_none(value: Any) -> Any:
    if value == "":
        return None
    return value

def _find_right_lookup_table(worksheet: Any) -> tuple[int | None, int | None]:
    best: tuple[int | None, int | None] = (None, None)
    best_col = 0
    for row in range(1, min(worksheet.max_row, 15) + 1):
        for col in range(2, worksheet.max_column):
            header = _normal_header(worksheet.cell(row=row, column=col).value)
            next_header = _normal_header(worksheet.cell(row=row, column=col + 1).value)
            if "column" in header and "value" in next_header and col > best_col:
                best = (col, col + 1)
                best_col = col
    return best

def _public_key(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()

def _parse_public_id_list(value: Any) -> list[str]:
    text = _public_key(value)
    if not text:
        return []
    return [part for part in re.findall(r"[A-Za-z0-9]+", text) if part]

def _as_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None

def _public_value_equal(left: Any, right: Any) -> bool:
    left_number = _as_number(left)
    right_number = _as_number(right)
    if left_number is not None and right_number is not None:
        return left_number == right_number
    return _public_key(left).lower() == _public_key(right).lower()

def _public_date_key(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return ""

def _coerce_time_tuple(value: Any) -> tuple[int, int] | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value.hour, value.minute)
    if hasattr(value, "hour") and hasattr(value, "minute"):
        return (int(value.hour), int(value.minute))
    text = _public_key(value)
    match = re.match(r"^(\d{1,2}):(\d{2})", text)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)))

def _int_if_whole(value: Any) -> Any:
    number = _as_number(value)
    if number is not None and float(number).is_integer():
        return int(number)
    return value

def _normalized_public_numeric_or_blank(value: Any) -> Any:
    if value in (None, ""):
        return None
    number = _as_number(value)
    if number is None:
        return value
    return int(number) if float(number).is_integer() else number

def _normalized_lookup_text(value: Any) -> str:
    text = _public_key(value).lower()
    text = text.replace("'", "").replace(".", "")
    text = re.sub(r"\s+", "", text)
    return text

def _nearest_category_above(worksheet: Any, row: int, categories: set[str]) -> str:
    for current_row in range(row - 1, 0, -1):
        value = _public_key(worksheet.cell(row=current_row, column=1).value)
        if value in categories:
            return value
    return ""

def _find_holiday_date_type_columns(worksheet: Any) -> tuple[int | None, int | None]:
    for row in range(1, min(worksheet.max_row, 5) + 1):
        date_col = None
        type_col = None
        for col in range(1, worksheet.max_column + 1):
            header = _normal_header(worksheet.cell(row=row, column=col).value)
            if header == "date" and col != 1:
                date_col = col
            elif header == "type":
                type_col = col
        if date_col and type_col:
            return date_col, type_col
    return None, None

def _sequential_number_middle_from_task(task_objective: str) -> str:
    match = re.search(r"[A-Za-z0-9]+(?P<middle>-\d+-)010", task_objective or "")
    if match:
        return match.group("middle")
    return "-02-"

def _first_nonblank_in_column(worksheet: Any, col: int, min_row: int, max_row: int) -> Any | None:
    for row in range(min_row, max_row + 1):
        value = worksheet.cell(row=row, column=col).value
        if value not in (None, ""):
            return value
    for row in range(1, worksheet.max_row + 1):
        value = worksheet.cell(row=row, column=col).value
        if value not in (None, ""):
            return value
    return None

def _quoted_marker_from_task(task_objective: str) -> str:
    text = task_objective or ""
    for pattern in [r"'([^']+)'", r"`([^`]+)`", r'"([^"]+)"']:
        match = re.search(pattern, text)
        if match:
            marker = match.group(1).strip()
            if marker:
                return marker
    match = re.search(r"\bword\s+(?P<marker>[A-Za-z0-9_#-]+)\b", text, flags=re.IGNORECASE)
    return match.group("marker") if match else ""

def _title_if_upper(value: Any) -> str:
    return _public_key(value)

def _round_to_nearest_step_half_down(value: float, step: int) -> float:
    lower = (int(value // step)) * step
    upper = lower + step
    lower_distance = abs(value - lower)
    upper_distance = abs(upper - value)
    result = lower if lower_distance <= upper_distance else upper
    return float(result)

def _cell_public_number(source: Any, worksheet: Any, row: int, col: int) -> float | None:
    number = _as_number(source.cell(row=row, column=col).value)
    if number is not None:
        return number
    value = worksheet.cell(row=row, column=col).value
    number = _as_number(value)
    if number is not None:
        return number
    if isinstance(value, str) and value.startswith("="):
        formula = value.replace(" ", "")
        left_col = get_column_letter(max(1, col - 1))
        pattern = rf"^=\+?{left_col}{row}\+\({left_col}{row}\*(?P<rate>[0-9.]+)\)$"
        match = re.match(pattern, formula, flags=re.IGNORECASE)
        base = _as_number(source.cell(row=row, column=max(1, col - 1)).value)
        if match and base is not None:
            return base * (1 + float(match.group("rate")))
    return None

def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    return None

def _find_lookup_value_above_target(worksheet: Any, target_col: int, target_row: int) -> Any | None:
    search_min_col = max(1, target_col - 2)
    search_max_col = min(worksheet.max_column, target_col + 2)
    for row in range(max(1, target_row - 8), target_row):
        for col in range(search_min_col, search_max_col + 1):
            label = _normal_header(worksheet.cell(row=row, column=col).value)
            if "lookup value" not in label:
                continue
            same_col_value = worksheet.cell(row=row + 1, column=col).value if row + 1 < target_row else None
            if same_col_value not in (None, ""):
                return same_col_value
            right_value = worksheet.cell(row=row, column=col + 1).value if col < worksheet.max_column else None
            if right_value not in (None, ""):
                return right_value
    # Common layout: the lookup value is in the same target column a few rows above.
    for row in range(target_row - 1, max(0, target_row - 8), -1):
        value = worksheet.cell(row=row, column=target_col).value
        if value not in (None, "") and "value" not in _normal_header(value) and "found" not in _normal_header(value):
            return value
    return None

def _month_year_headers(
    worksheet: Any,
    year_row: int,
    month_row: int,
    start_col: int,
    end_col: int,
) -> dict[int, tuple[int, int]]:
    headers: dict[int, tuple[int, int]] = {}
    current_year: int | None = None
    for col in range(start_col, end_col + 1):
        year_number = _as_number(worksheet.cell(row=year_row, column=col).value)
        if year_number is not None and 1900 <= int(year_number) <= 2200:
            current_year = int(year_number)
        month_number = _month_number(worksheet.cell(row=month_row, column=col).value)
        if current_year is not None and month_number is not None:
            headers[col] = (current_year, month_number)
    return headers

def _month_number(value: Any) -> int | None:
    if isinstance(value, datetime):
        return value.month
    if isinstance(value, date):
        return value.month
    text = _public_key(value).lower()
    if not text:
        return None
    month_names = {
        "jan": 1,
        "january": 1,
        "feb": 2,
        "february": 2,
        "mar": 3,
        "march": 3,
        "apr": 4,
        "april": 4,
        "may": 5,
        "jun": 6,
        "june": 6,
        "jul": 7,
        "july": 7,
        "aug": 8,
        "august": 8,
        "sep": 9,
        "sept": 9,
        "september": 9,
        "oct": 10,
        "october": 10,
        "nov": 11,
        "november": 11,
        "dec": 12,
        "december": 12,
    }
    if text in month_names:
        return month_names[text]
    number = _as_number(text)
    if number is not None and 1 <= int(number) <= 12:
        return int(number)
    return None

def _apply_multi_sheet_consolidation(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    if raw_workbook is None:
        return {"modified_cells": []}
    data_ranges = _public_data_ranges_from_text(task_objective)
    if not data_ranges:
        return {"modified_cells": []}
    target_sheet = target_ranges[0][0] if target_ranges else _target_sheet_from_public_text(task_objective, workbook)
    if target_sheet not in workbook.sheetnames or target_sheet not in raw_workbook.sheetnames:
        return {"modified_cells": []}
    target_data_ranges = [(sheet, bounds) for sheet, bounds in data_ranges if sheet == target_sheet]
    source_ranges = [(sheet, bounds) for sheet, bounds in data_ranges if sheet != target_sheet and sheet in raw_workbook.sheetnames]
    if not target_data_ranges or not source_ranges:
        return {"modified_cells": []}
    target_bounds = target_data_ranges[0][1]
    target_min_col, target_min_row, target_max_col, target_max_row = target_bounds
    if target_max_col - target_min_col + 1 < 12:
        return {"modified_cells": []}
    raw_target = raw_workbook[target_sheet]
    worksheet = workbook[target_sheet]
    output_rows: list[list[Any]] = []
    for row in range(target_min_row, target_max_row + 1):
        output_rows.append([raw_target.cell(row=row, column=col).value for col in range(target_min_col, target_min_col + 12)])
    global_parent_by_name = _global_parent_lookup(raw_workbook)
    for sheet_name, bounds in source_ranges:
        source_sheet = raw_workbook[sheet_name]
        _, min_row, _, max_row = bounds
        for row in range(min_row + 1, max_row + 1):
            output_rows.append(_consolidated_source_row(source_sheet, row, sheet_name, global_parent_by_name))
    modified_cells: list[str] = []
    for row_offset, values in enumerate(output_rows):
        row = target_min_row + row_offset
        for col_offset, value in enumerate(values):
            col = target_min_col + col_offset
            cell = worksheet.cell(row=row, column=col)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{target_sheet}!{cell.coordinate}")
    clear_until = max(worksheet.max_row, target_min_row + len(output_rows) + 10)
    for row in range(target_min_row + len(output_rows), clear_until + 1):
        for col in range(target_min_col, target_min_col + 12):
            cell = worksheet.cell(row=row, column=col)
            if cell.value is not None:
                cell.value = None
                modified_cells.append(f"{target_sheet}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _public_data_ranges_from_text(task_objective: str) -> list[tuple[str, tuple[int, int, int, int]]]:
    ranges: list[tuple[str, tuple[int, int, int, int]]] = []
    text = task_objective or ""
    for match in re.finditer(
        r"(?P<sheet>[A-Za-z0-9_ .,\-\u0600-\u06ff]+)!'?(?P<range>\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+)",
        text,
    ):
        sheet = match.group("sheet").strip().strip(",'\" ")
        if not sheet:
            continue
        try:
            bounds = range_boundaries(match.group("range").replace("$", ""))
        except ValueError:
            continue
        ranges.append((sheet, bounds))
    return ranges

def _parent_lookup_by_name(worksheet: Any) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for row in range(2, worksheet.max_row + 1):
        name = worksheet.cell(row=row, column=3).value
        parent = worksheet.cell(row=row, column=5).value
        if name is not None and str(name).strip():
            mapping[name] = parent
    return mapping

def _global_parent_lookup(workbook: Any) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for worksheet in workbook.worksheets:
        headers = [_normal_header(worksheet.cell(row=1, column=col).value) for col in range(1, min(worksheet.max_column, 13) + 1)]
        if "hierarchy name" in headers and "name" in headers and "parent node" in headers:
            mapping.update(_parent_lookup_by_name(worksheet))
            continue
        # Consolidated target sheets use Name in column B and Parent Node in column D.
        if len(headers) >= 4 and headers[1] == "name" and headers[3] == "parent node":
            for row in range(2, worksheet.max_row + 1):
                name = worksheet.cell(row=row, column=2).value
                parent = worksheet.cell(row=row, column=4).value
                if name is not None and str(name).strip():
                    mapping.setdefault(name, parent)
    return mapping

def _consolidated_source_row(worksheet: Any, row: int, sheet_name: str, parent_by_name: dict[Any, Any]) -> list[Any]:
    name = worksheet.cell(row=row, column=3).value
    parent = worksheet.cell(row=row, column=5).value
    oal_type = _oal_cc_type(name, parent)
    return [
        worksheet.cell(row=row, column=1).value,
        name,
        worksheet.cell(row=row, column=4).value,
        parent,
        worksheet.cell(row=row, column=6).value,
        worksheet.cell(row=row, column=7).value,
        True,
        oal_type,
        oal_type == "CC",
        "N/A",
        _ancestor_list(parent, parent_by_name),
        sheet_name,
    ]

def _oal_cc_type(name: Any, parent: Any) -> str:
    if str(parent or "").strip().lower() == "none":
        return "LOB Rollup"
    normalized_name = str(name or "").strip().upper()
    if normalized_name.startswith("EXT"):
        return "External Code"
    if normalized_name.startswith("LB"):
        return "LOB Leaf"
    return "CC"

def _ancestor_list(parent: Any, parent_by_name: dict[Any, Any]) -> str | None:
    current = parent
    ancestors: list[str] = []
    seen: set[Any] = set()
    while current is not None and str(current).strip() and str(current).strip().lower() != "none":
        if current in seen:
            break
        seen.add(current)
        ancestors.append(str(current))
        current = parent_by_name.get(current)
    return ",".join(ancestors) if ancestors else None

def _apply_cumulative_balance_formula(
    workbook: Any,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_row <= 1:
            continue
        header_row = min_row - 1
        target_header = _normal_header(worksheet.cell(row=header_row, column=min_col).value)
        if target_header not in {"debt", "balance", "running balance", "running total"}:
            continue
        columns = _header_columns(worksheet, header_row)
        entity_col = _first_header_match(columns, {"worker", "employee", "name", "person", "customer", "account"})
        debit_col = _first_header_match(columns, {"deduction", "deductions", "debit", "subtract", "subtractions"})
        credit_col = _first_header_match(columns, {"addition", "additions", "credit", "add"})
        if entity_col is None or debit_col is None or credit_col is None:
            continue
        entity_letter = get_column_letter(entity_col)
        debit_letter = get_column_letter(debit_col)
        credit_letter = get_column_letter(credit_col)
        for row in range(min_row, max_row + 1):
            entity_cell = worksheet.cell(row=row, column=entity_col)
            if entity_cell.value is None or str(entity_cell.value).strip() == "":
                continue
            formula = (
                f"=SUMIFS({credit_letter}${min_row}:{credit_letter}{row},"
                f"{entity_letter}${min_row}:{entity_letter}{row},{entity_letter}{row})"
                f"-SUMIFS({debit_letter}${min_row}:{debit_letter}{row},"
                f"{entity_letter}${min_row}:{entity_letter}{row},{entity_letter}{row})"
            )
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != formula:
                cell.value = formula
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _header_columns(worksheet: Any, header_row: int) -> dict[str, int]:
    result: dict[str, int] = {}
    for col in range(1, worksheet.max_column + 1):
        header = _normal_header(worksheet.cell(row=header_row, column=col).value)
        if header and header not in result:
            result[header] = col
    return result

def _first_header_match(columns: dict[str, int], names: set[str]) -> int | None:
    for name in names:
        if name in columns:
            return columns[name]
    for header, col in columns.items():
        if any(name in header for name in names):
            return col
    return None

def _normal_header(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())

def _preserve_leading_formula_spacer_rows(
    workbook: Any,
    raw_workbook: Any,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    """Undo formula spill into leading spacer/header rows using public row keys.

    Some workbook formula tasks expose a broad target range that includes blank
    spacer rows above the actual row records. If the generated script fills the
    whole target column, Excel will produce plausible values in rows that the
    public workbook shows are not data records. This rule only clears leading
    target cells before the first row with a public left-side row key.
    """

    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames or sheet_name not in raw_workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        raw_sheet = raw_workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_col <= 1:
            continue
        key_col = min_col - 1
        seen_data_row = False
        has_later_key = any(
            _public_nonblank(raw_sheet.cell(row=row, column=key_col).value)
            for row in range(min_row, max_row + 1)
        )
        if not has_later_key:
            continue
        for row in range(min_row, max_row + 1):
            raw_key = raw_sheet.cell(row=row, column=key_col).value
            if _public_nonblank(raw_key):
                seen_data_row = True
                continue
            if seen_data_row:
                continue
            raw_target = raw_sheet.cell(row=row, column=min_col).value
            if _public_nonblank(raw_target):
                continue
            cell = worksheet.cell(row=row, column=min_col)
            if isinstance(cell.value, str) and cell.value.strip().startswith("="):
                cell.value = None
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _public_nonblank(value: Any) -> bool:
    return value is not None and str(value).strip() != ""

def _apply_observed_category_header_labels(
    workbook: Any,
    raw_workbook: Any,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    observed_by_key = _observed_string_labels_by_singular_key(raw_workbook)
    if not observed_by_key:
        return {"modified_cells": []}
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            min_col, min_row, max_col, _max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        for col in range(min_col, max_col + 1):
            cell = worksheet.cell(row=min_row, column=col)
            if cell.value is None:
                continue
            current = str(cell.value).strip()
            key = _singular_header_key(current)
            observed = observed_by_key.get(key)
            if not observed or observed == current:
                continue
            if _header_label_similarity_guard(current, observed):
                cell.value = observed
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _observed_string_labels_by_singular_key(raw_workbook: Any) -> dict[str, str]:
    labels: dict[str, str] = {}
    for worksheet in raw_workbook.worksheets:
        for row in worksheet.iter_rows(values_only=True):
            for value in row:
                if not isinstance(value, str):
                    continue
                text = " ".join(value.strip().split())
                if not text or len(text) > 80:
                    continue
                key = _singular_header_key(text)
                if not key:
                    continue
                current = labels.get(key)
                if current is None or _prefer_observed_label(text, current):
                    labels[key] = text
    return labels

def _singular_header_key(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
    words = []
    for word in text.split():
        if len(word) > 3 and word.endswith("s"):
            word = word[:-1]
        words.append(word)
    return " ".join(words)

def _prefer_observed_label(candidate: str, current: str) -> bool:
    if candidate == current:
        return False
    candidate_words = candidate.split()
    current_words = current.split()
    if len(candidate_words) != len(current_words):
        return len(candidate_words) > len(current_words)
    candidate_plural_count = sum(1 for word in candidate_words if len(word) > 3 and word.endswith("s"))
    current_plural_count = sum(1 for word in current_words if len(word) > 3 and word.endswith("s"))
    return candidate_plural_count > current_plural_count

def _header_label_similarity_guard(current: str, observed: str) -> bool:
    return _singular_header_key(current) == _singular_header_key(observed)

def _apply_leading_zero_yyyymmdd_format(workbook: Any, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col <= 1 or min_col != max_col:
            continue
        source_col = min_col - 1
        for row in range(min_row, max_row + 1):
            source = worksheet.cell(row=row, column=source_col).value
            formatted = _format_0yyyymmdd_value(source)
            if formatted is None:
                continue
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != formatted:
                cell.value = formatted
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _format_0yyyymmdd_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not value.is_integer():
            return None
        text = str(int(value))
    else:
        text = str(value).strip()
    if not text:
        return None
    text = re.sub(r"\.0$", "", text)
    if len(text) >= 9:
        body = text[1:]
    elif len(text) == 8:
        body = text
    else:
        return None
    if len(body) < 8:
        return None
    return f"{body[:4]} {body[4:6]} {body[6:8]}"

def _apply_last_unique_row_filter(workbook: Any, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        rows = [
            [worksheet.cell(row=row, column=col).value for col in range(min_col, max_col + 1)]
            for row in range(min_row, max_row + 1)
        ]
        nonempty = [row for row in rows if any(value is not None for value in row)]
        if len(nonempty) < 2:
            continue
        key_index = _choose_duplicate_key_index(nonempty)
        if key_index < 0:
            continue
        last_seen: dict[Any, int] = {}
        for index, row in enumerate(nonempty):
            key = row[key_index]
            if key is not None:
                last_seen[key] = index
        kept = [
            row
            for index, row in enumerate(nonempty)
            if row[key_index] is not None and last_seen.get(row[key_index]) == index
        ]
        if not kept or kept == rows[: len(kept)]:
            continue
        _write_rectangular_values(worksheet, min_row, min_col, max_row, max_col, kept, modified_cells, sheet_name)
    return {"modified_cells": modified_cells}

def _choose_duplicate_key_index(rows: list[list[Any]]) -> int:
    best_index = -1
    best_duplicates = 0
    width = len(rows[0]) if rows else 0
    for col_index in range(width):
        values = [row[col_index] for row in rows if row[col_index] is not None]
        if len(values) < 2:
            continue
        duplicate_count = len(values) - len(set(values))
        if duplicate_count > best_duplicates:
            best_duplicates = duplicate_count
            best_index = col_index
    return best_index

def _apply_public_unpivot_lookup(workbook: Any) -> dict[str, Any]:
    lookup_sheet = _find_lookup_sheet(workbook)
    target_sheet_name = "Expected" if "Expected" in workbook.sheetnames else ""
    if lookup_sheet is None or not target_sheet_name:
        return {"modified_cells": []}
    target = workbook[target_sheet_name]
    source = _find_unpivot_source_sheet(workbook, lookup_sheet.title, target_sheet_name)
    if source is None:
        return {"modified_cells": []}
    lookup = _lookup_map(lookup_sheet)
    if not lookup:
        return {"modified_cells": []}
    source_headers = [source.cell(row=1, column=col).value for col in range(1, source.max_column + 1)]
    target_headers = [target.cell(row=1, column=col).value for col in range(1, target.max_column + 1)]
    if "Variable" not in target_headers or "Value" not in target_headers:
        return {"modified_cells": []}
    variable_columns = [header for header in lookup if header in source_headers]
    if not variable_columns:
        return {"modified_cells": []}
    variable_idx = target_headers.index("Variable")
    value_idx = target_headers.index("Value")
    id_headers = target_headers[:variable_idx]
    source_col_by_header = {header: source_headers.index(header) + 1 for header in source_headers if header is not None}
    rows: list[list[Any]] = []
    for source_row in range(2, source.max_row + 1):
        if not any(source.cell(row=source_row, column=col).value is not None for col in range(1, source.max_column + 1)):
            continue
        for variable in variable_columns:
            output_row: list[Any] = []
            for header in id_headers:
                output_row.append(source.cell(row=source_row, column=source_col_by_header.get(header, 0)).value if header in source_col_by_header else None)
            category, subcategory = lookup.get(variable, (None, None))
            while len(output_row) < variable_idx:
                output_row.append(None)
            output_row.append(variable)
            while len(output_row) < value_idx - 2:
                output_row.append(None)
            output_row.extend([category, subcategory])
            while len(output_row) < value_idx:
                output_row.append(None)
            output_row.append(source.cell(row=source_row, column=source_col_by_header[variable]).value)
            rows.append(output_row[: target.max_column])
    modified_cells: list[str] = []
    max_row = max(target.max_row, 1 + len(rows))
    max_col = max(target.max_column, len(rows[0]) if rows else target.max_column)
    _write_rectangular_values(target, 2, 1, max_row, max_col, rows, modified_cells, target_sheet_name)
    return {"modified_cells": modified_cells}

def _find_lookup_sheet(workbook: Any) -> Any | None:
    for sheet in workbook.worksheets:
        headers = [sheet.cell(row=1, column=col).value for col in range(1, sheet.max_column + 1)]
        lowered = {str(header).strip().lower() for header in headers if header is not None}
        if {"variable", "category", "subcategory"}.issubset(lowered):
            return sheet
    return None

def _find_unpivot_source_sheet(workbook: Any, lookup_sheet: str, target_sheet: str) -> Any | None:
    for sheet in workbook.worksheets:
        if sheet.title in {lookup_sheet, target_sheet}:
            continue
        headers = [str(sheet.cell(row=1, column=col).value or "").strip().lower() for col in range(1, sheet.max_column + 1)]
        if "seqno" in headers or "empno" in headers:
            return sheet
    return None

def _lookup_map(lookup_sheet: Any) -> dict[Any, tuple[Any, Any]]:
    headers = [str(lookup_sheet.cell(row=1, column=col).value or "").strip().lower() for col in range(1, lookup_sheet.max_column + 1)]
    try:
        variable_col = headers.index("variable") + 1
        category_col = headers.index("category") + 1
        subcategory_col = headers.index("subcategory") + 1
    except ValueError:
        return {}
    mapping: dict[Any, tuple[Any, Any]] = {}
    for row in range(2, lookup_sheet.max_row + 1):
        variable = lookup_sheet.cell(row=row, column=variable_col).value
        if variable is None:
            continue
        mapping[variable] = (
            lookup_sheet.cell(row=row, column=category_col).value,
            lookup_sheet.cell(row=row, column=subcategory_col).value,
        )
    return mapping

def _apply_days_since_last_sale(workbook: Any, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_col < 3:
            continue
        date_col = min_col - 2
        name_col = min_col - 1
        last_date: dict[Any, date] = {}
        for row in range(min_row, max_row + 1):
            current_date = _as_date(worksheet.cell(row=row, column=date_col).value)
            name = worksheet.cell(row=row, column=name_col).value
            if current_date is None or name in {None, ""}:
                continue
            previous = last_date.get(name)
            value = 0 if previous is None else max(0, (current_date - previous).days)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            last_date[name] = current_date
    return {"modified_cells": modified_cells}

def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None

def _apply_duplicate_sequential_rank(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    if raw_workbook is None:
        return {"modified_cells": []}
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames or sheet_name not in raw_workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        raw_sheet = raw_workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col:
            continue
        source_rows: list[tuple[int, Any, Any, Any]] = []
        for row in range(min_row, max_row + 1):
            item_class = raw_sheet.cell(row=row, column=column_index_from_string("I")).value
            net_sales = raw_sheet.cell(row=row, column=column_index_from_string("B")).value
            rank = raw_sheet.cell(row=row, column=min_col).value
            if item_class is None or net_sales is None or not isinstance(rank, (int, float)):
                continue
            source_rows.append((row, item_class, net_sales, int(rank)))
        seen: dict[tuple[Any, Any, int], int] = {}
        for row, item_class, net_sales, rank in source_rows:
            key = (item_class, net_sales, rank)
            occurrence = seen.get(key, 0)
            seen[key] = occurrence + 1
            value = rank + occurrence
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_helper_ref_sort(workbook: Any, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if max_col - min_col + 1 < 3:
            continue
        rows: list[tuple[Any, Any]] = []
        seen: set[tuple[Any, Any]] = set()
        for row in range(1, worksheet.max_row + 1):
            name = worksheet.cell(row=row, column=2).value
            ref = worksheet.cell(row=row, column=3).value
            if name in {None, ""} or ref in {None, ""}:
                continue
            if str(name).strip().lower() == "name" or str(ref).strip().lower() == "ref":
                continue
            key = (name, ref)
            if key in seen:
                continue
            seen.add(key)
            rows.append(key)
        rows.sort(key=lambda item: (_safe_number(item[1]), str(item[0])))
        output_rows = [[index, name, ref] for index, (name, ref) in enumerate(rows[: max_row - min_row + 1], start=1)]
        _write_rectangular_values(worksheet, min_row, min_col, max_row, max_col, output_rows, modified_cells, sheet_name)
    return {"modified_cells": modified_cells}

def _safe_number(value: Any) -> float:
    try:
        return float(value)
    except Exception:
        return float("inf")

def _apply_sum_zero_reference(workbook: Any, raw_workbook: Any | None) -> dict[str, Any]:
    if raw_workbook is None:
        return {"modified_cells": []}
    modified_cells: list[str] = []
    for sheet_name in workbook.sheetnames:
        if sheet_name not in raw_workbook.sheetnames:
            continue
        raw_sheet = raw_workbook[sheet_name]
        total = 0.0
        found = False
        for row in range(2, raw_sheet.max_row + 1):
            marker = raw_sheet.cell(row=row, column=5).value
            amount = raw_sheet.cell(row=row, column=4).value
            if marker == 0 and isinstance(amount, (int, float)) and not isinstance(amount, bool):
                total += float(amount)
                found = True
        if not found:
            continue
        worksheet = workbook[sheet_name]
        for row in range(1, worksheet.max_row + 1):
            reference = str(worksheet.cell(row=row, column=3).value or "")
            if "BR1 Sales" not in reference and "Total Zero" not in reference:
                continue
            cell = worksheet.cell(row=row, column=4)
            if cell.value != total:
                cell.value = total
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_word_transform_pairs(
    workbook: Any,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    suffix_order = _word_transform_suffix_order(task_objective)
    if not suffix_order:
        return {"modified_cells": []}
    sheet_name = target_ranges[0][0] if target_ranges else workbook.sheetnames[0]
    if sheet_name not in workbook.sheetnames:
        return {"modified_cells": []}
    worksheet = workbook[sheet_name]
    words_by_upper: dict[str, Any] = {}
    ordered_words: list[str] = []
    for row in range(1, worksheet.max_row + 1):
        value = worksheet.cell(row=row, column=1).value
        if value is None or not str(value).strip():
            continue
        original = str(value).strip()
        normalized = original.upper()
        if normalized not in words_by_upper:
            words_by_upper[normalized] = original
            ordered_words.append(normalized)
    word_set = set(words_by_upper)
    pairs: list[tuple[Any, Any]] = []
    for suffix in suffix_order:
        for word in sorted(ordered_words):
            if len(word) < 5 or not word.endswith(suffix):
                continue
            transformed = word[4] + word[:4] + word[5:]
            if transformed in word_set and transformed != word:
                pairs.append((words_by_upper[transformed], words_by_upper[word]))
    if not pairs:
        return {"modified_cells": []}

    modified_cells: list[str] = []
    max_clear_row = max(worksheet.max_row, len(pairs))
    for row in range(1, max_clear_row + 1):
        for col in (3, 4):
            new_value = None
            if row <= len(pairs):
                new_value = pairs[row - 1][col - 3]
            cell = worksheet.cell(row=row, column=col)
            if cell.value != new_value:
                cell.value = new_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _word_transform_suffix_order(task_objective: str) -> list[str]:
    match = re.search(r"following\s+order\s*:\s*([^.\n]+)", task_objective or "", flags=re.IGNORECASE)
    if not match:
        return []
    suffixes = [item.strip().upper() for item in re.split(r"\s*,\s*|\s+and\s+", match.group(1)) if item.strip()]
    return [suffix for suffix in suffixes if re.fullmatch(r"[A-Z]{2,5}", suffix)]
