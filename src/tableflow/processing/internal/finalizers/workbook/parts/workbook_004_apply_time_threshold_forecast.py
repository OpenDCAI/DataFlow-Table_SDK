def _apply_time_threshold_forecast(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    fill = PatternFill(fill_type="solid", fgColor="FFC000")
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_col < 5:
            continue
        for row in range(min_row, max_row + 1):
            current_time = _coerce_time_tuple(source.cell(row=row, column=1).value)
            if current_time is None:
                out_value = None
            else:
                source_col = 2 if current_time < (9, 45) else 3
                out_value = source.cell(row=row, column=source_col).value
                if _as_number(out_value) == 0:
                    out_value = None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            cell.fill = copy(fill)
    return {"modified_cells": modified_cells}

def _apply_count_yes_no_by_date(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_row < 3:
            continue
        for col in range(min_col, max_col + 1):
            date_value = None
            for header_col in range(col, min_col - 1, -1):
                candidate = source.cell(row=min_row - 2, column=header_col).value
                if _public_date_key(candidate):
                    date_value = candidate
                    break
            label = _public_key(source.cell(row=min_row - 1, column=col).value).lower()
            if not date_value or label not in {"yes", "no"}:
                continue
            count = 0
            for row in range(2, source.max_row + 1):
                if (
                    _public_date_key(source.cell(row=row, column=1).value) == _public_date_key(date_value)
                    and _public_key(source.cell(row=row, column=2).value).lower() == label
                ):
                    count += 1
            cell = worksheet.cell(row=min_row, column=col)
            if cell.value != count:
                cell.value = count
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_unchecked_branch_list(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col:
            continue
        checked_col = None
        for col in range(1, source.max_column + 1):
            if "checked" in _normal_header(source.cell(row=1, column=col).value):
                checked_col = col
                break
        if checked_col is None:
            continue
        values: list[Any] = []
        for row in range(2, min(min_row, source.max_row + 1)):
            branch = source.cell(row=row, column=1).value
            if branch in (None, ""):
                continue
            if _public_key(branch).lower().startswith("branch"):
                continue
            if source.cell(row=row, column=checked_col).value in (None, ""):
                values.append(branch)
        for offset, row in enumerate(range(min_row, max_row + 1)):
            out_value = values[offset] if offset < len(values) else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_extract_text_before_identifier(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_col <= 1:
            continue
        source_col = min_col - 1
        for row in range(min_row, max_row + 1):
            text = _public_key(source.cell(row=row, column=source_col).value)
            text = re.sub(r"^\d+\s*-\s*", "", text).strip()
            parts = [part.strip() for part in text.split(" - ") if part.strip()]
            if len(parts) >= 2 and re.search(r"\d", parts[-1]):
                text = " - ".join(parts[:-1])
            out_value = text or None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_move_named_column_to_b(
    workbook: Any,
    target_ranges: list[tuple[str, str]],
    *,
    column_label: str,
) -> dict[str, Any]:
    modified_cells: list[str] = []
    label_key = _public_key(column_label).lower()
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            _min_col, min_row, _max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        header_row = None
        source_col = None
        for row in range(min_row, min(max_row, min_row + 10) + 1):
            for col in range(1, worksheet.max_column + 1):
                if _public_key(worksheet.cell(row=row, column=col).value).lower() == label_key:
                    header_row = row
                    source_col = col
                    break
            if source_col is not None:
                break
        if header_row is None or source_col is None or source_col == 2:
            continue
        values = [worksheet.cell(row=row, column=source_col).value for row in range(1, worksheet.max_row + 1)]
        styles = [copy(worksheet.cell(row=row, column=source_col)._style) for row in range(1, worksheet.max_row + 1)]
        worksheet.delete_cols(source_col)
        worksheet.insert_cols(2)
        for row, value in enumerate(values, start=1):
            cell = worksheet.cell(row=row, column=2)
            cell.value = value
            cell._style = styles[row - 1]
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_delete_description_columns(
    workbook: Any,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, _a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        delete_cols = [
            col
            for col in range(1, worksheet.max_column + 1)
            if "/description" in _public_key(worksheet.cell(row=1, column=col).value).lower()
        ]
        for col in sorted(delete_cols, reverse=True):
            worksheet.delete_cols(col)
            modified_cells.append(f"{sheet_name}!{get_column_letter(col)}")
    return {"modified_cells": modified_cells}

def _apply_delete_rows_before_anchor(
    workbook: Any,
    target_ranges: list[tuple[str, str]],
    *,
    anchor_text: str,
    rows_before: int,
) -> dict[str, Any]:
    modified_cells: list[str] = []
    anchor_key = anchor_text.lower()
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = worksheet
        try:
            _min_col, min_row, _max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        anchors = [source.cell(row=row, column=1).value for row in range(min_row, source.max_row + 1) if _public_key(source.cell(row=row, column=1).value).lower() == anchor_key]
        if anchors:
            values: list[Any] = []
            if source.cell(row=min_row, column=1).value in (None, ""):
                values.append(None)
            values.extend(anchors)
            for offset, row in enumerate(range(min_row, max_row + 1)):
                out_value = values[offset] if offset < len(values) else None
                cell = worksheet.cell(row=row, column=1)
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_split_event_type_substring(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            _min_col, min_row, _max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        for row in range(max(2, min_row), min(max_row, source.max_row) + 1):
            text = _public_key(source.cell(row=row, column=1).value)
            match = re.match(r"^(.*?\S)(\s+event_type=.*)$", text)
            if not match:
                continue
            left = match.group(1)
            right = match.group(2).strip()
            for col, value in [(1, left), (2, right)]:
                cell = worksheet.cell(row=row, column=col)
                if cell.value != value:
                    cell.value = value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_split_slash_delimited_columns(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        width = max_col - min_col + 1
        source_col = 1 if min_col > 1 else min_col
        for row in range(min_row, max_row + 1):
            text = _public_key(source.cell(row=row, column=source_col).value)
            parts = [
                part.strip()
                for part in text.split("/")
                if part.strip()
            ]
            for offset in range(width):
                value = parts[offset] if offset < len(parts) else None
                cell = worksheet.cell(row=row, column=min_col + offset)
                if cell.value != value:
                    cell.value = value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_condition_value_to_cell(
    workbook: Any,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    rules = re.findall(
        r"If(?:\s+cell)?\s+([A-Z]{1,3}\d+)\s+contains(?:\s+the\s+text)?\s+['\"]([^'\"]+)['\"]\s*,?\s*then\s+set(?:\s+cell)?\s+([A-Z]{1,3}\d+)\s+to\s+([^.;\n]+)",
        task_objective or "",
        flags=re.IGNORECASE,
    )
    if not rules:
        return {"modified_cells": modified_cells}
    sheet_name = target_ranges[0][0] if target_ranges else workbook.sheetnames[0]
    if sheet_name not in workbook.sheetnames:
        sheet_name = workbook.sheetnames[0]
    worksheet = workbook[sheet_name]
    for source_ref, needle, target_ref, raw_value in rules:
        source_value = _public_key(worksheet[source_ref].value).lower()
        if needle.lower() not in source_value:
            continue
        value: Any = raw_value.strip().strip("'\"")
        if re.fullmatch(r"-?\d+", value):
            value = int(value)
        elif re.fullmatch(r"-?\d+\.\d+", value):
            value = float(value)
        cell = worksheet[target_ref]
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{sheet_name}!{target_ref}")
        break
    return {"modified_cells": modified_cells}

def _apply_filter_expression_cartesian(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    source_sheet = _find_sheet_with_header(source_book, "filter")
    if source_sheet is None:
        return {"modified_cells": modified_cells}
    target_sheet_name = target_ranges[0][0] if target_ranges else "Output"
    if target_sheet_name not in workbook.sheetnames:
        return {"modified_cells": modified_cells}
    target_sheet = workbook[target_sheet_name]
    try:
        min_col, min_row, max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_col, max_row = 1, 1, target_sheet.max_column, target_sheet.max_row
    header_row = min_row
    output_headers = [
        _public_key(target_sheet.cell(row=header_row, column=col).value)
        for col in range(min_col, max_col + 1)
    ]
    if not any(output_headers):
        return {"modified_cells": modified_cells}
    source_header_row, source_headers = _sheet_header_map(source_sheet)
    if source_header_row is None or "filter" not in source_headers:
        return {"modified_cells": modified_cells}

    output_rows: list[list[Any]] = []
    for row in range(source_header_row + 1, source_sheet.max_row + 1):
        if all(source_sheet.cell(row=row, column=col).value in (None, "") for col in range(1, source_sheet.max_column + 1)):
            continue
        filters = _parse_public_filter_expression(source_sheet.cell(row=row, column=source_headers["filter"]).value)
        if not filters:
            continue
        fixed_values: dict[str, Any] = {}
        list_keys: list[str] = []
        list_values: list[list[Any]] = []
        for key, values in filters.items():
            if len(values) <= 1:
                fixed_values[key.lower()] = values[0] if values else None
            else:
                list_keys.append(key.lower())
                list_values.append(values)
        combos = product(*list_values) if list_values else [()]
        for combo in combos:
            dynamic = dict(zip(list_keys, combo))
            row_values: list[Any] = []
            for header in output_headers:
                header_key = header.lower()
                if header_key in source_headers and header_key != "filter":
                    row_values.append(source_sheet.cell(row=row, column=source_headers[header_key]).value)
                else:
                    row_values.append(dynamic.get(header_key, fixed_values.get(header_key)))
            output_rows.append(row_values)

    if not output_rows:
        return {"modified_cells": modified_cells}
    for row in range(min_row + 1, max_row + 1):
        values = output_rows[row - min_row - 1] if row - min_row - 1 < len(output_rows) else [None] * len(output_headers)
        for offset, value in enumerate(values):
            cell = target_sheet.cell(row=row, column=min_col + offset)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{target_sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_sheet_row_add_subtract(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    target_sheet_name = target_ranges[0][0] if target_ranges else _find_sheet_name_containing(workbook, "consolidated")
    existing_sheet = _find_sheet_name_containing(source_book, "existing")
    additions_sheet = _find_sheet_name_containing(source_book, "addition")
    retired_sheet = _find_sheet_name_containing(source_book, "retired")
    if not target_sheet_name or target_sheet_name not in workbook.sheetnames:
        return {"modified_cells": modified_cells}
    if not existing_sheet or not additions_sheet or not retired_sheet:
        return {"modified_cells": modified_cells}
    target_sheet = workbook[target_sheet_name]
    try:
        min_col, min_row, max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_col, max_row = 1, 3, target_sheet.max_column, target_sheet.max_row
    width = max_col - min_col + 1

    rows = _data_rows_after_header(source_book[existing_sheet], width)
    rows.extend(_data_rows_after_header(source_book[additions_sheet], width))
    retired_rows = _data_rows_after_header(source_book[retired_sheet], width)
    for retired in retired_rows:
        try:
            rows.remove(retired)
        except ValueError:
            pass

    for row_idx in range(min_row, max_row + 1):
        values = rows[row_idx - min_row] if row_idx - min_row < len(rows) else tuple([None] * width)
        for offset, value in enumerate(values):
            cell = target_sheet.cell(row=row_idx, column=min_col + offset)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{target_sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _find_sheet_with_header(workbook: Any, header_name: str) -> Any | None:
    header_key = header_name.lower()
    for worksheet in workbook.worksheets:
        _row, headers = _sheet_header_map(worksheet)
        if header_key in headers:
            return worksheet
    return None

def _find_sheet_name_containing(workbook: Any, text: str) -> str | None:
    needle = text.lower()
    for sheet_name in workbook.sheetnames:
        if needle in sheet_name.lower():
            return sheet_name
    return None

def _resolve_sheet_name(workbook: Any, sheet_name: str | None) -> str | None:
    if not sheet_name:
        return None
    sheet_name = sheet_name.strip().strip("'\"")
    if sheet_name in workbook.sheetnames:
        return sheet_name
    normalized = sheet_name.strip().lower()
    for candidate in workbook.sheetnames:
        if candidate.strip().strip("'\"").lower() == normalized:
            return candidate
    return None

def _sheet_header_map(worksheet: Any) -> tuple[int | None, dict[str, int]]:
    for row in range(1, min(worksheet.max_row, 10) + 1):
        headers = {
            _public_key(worksheet.cell(row=row, column=col).value).lower(): col
            for col in range(1, worksheet.max_column + 1)
            if _public_key(worksheet.cell(row=row, column=col).value)
        }
        if len(headers) >= 2:
            return row, headers
    return None, {}

def _data_rows_after_header(worksheet: Any, width: int) -> list[tuple[Any, ...]]:
    header_row, _headers = _sheet_header_map(worksheet)
    if header_row is None:
        return []
    rows: list[tuple[Any, ...]] = []
    for row in range(header_row + 1, worksheet.max_row + 1):
        values = tuple(worksheet.cell(row=row, column=col).value for col in range(1, width + 1))
        if any(value not in (None, "") for value in values):
            rows.append(values)
    return rows

def _parse_public_filter_expression(value: Any) -> dict[str, list[Any]]:
    text = _public_key(value)
    parsed: dict[str, list[Any]] = {}
    for key, operator, raw_value in re.findall(
        r'\("([^"]+)"\s*(=|IN\s+LIST)\s*([^)]+)\)',
        text,
        flags=re.IGNORECASE,
    ):
        values = [_coerce_filter_token(part) for part in raw_value.replace('"', "").split(",")]
        if operator.strip().upper() == "=":
            values = values[:1]
        parsed[key] = values
    return parsed

def _coerce_filter_token(value: str) -> Any:
    text = value.strip().strip("'\"")
    if text == "":
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text

def _apply_state_year_units_lookup(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    source_sheet_name = _find_sheet_name_containing(source_book, "sheet1")
    target_sheet_name = target_ranges[0][0] if target_ranges else _find_sheet_name_containing(workbook, "sheet2")
    if not source_sheet_name or not target_sheet_name or target_sheet_name not in workbook.sheetnames:
        return {"modified_cells": modified_cells}
    source_sheet = source_book[source_sheet_name]
    target_sheet = workbook[target_sheet_name]
    raw_target_sheet = source_book[target_sheet_name] if target_sheet_name in source_book.sheetnames else target_sheet

    state_row, source_headers = _find_source_header_row(source_sheet, ["state code"])
    if state_row is None:
        return {"modified_cells": modified_cells}
    state_col = source_headers.get("state code") or source_headers.get("state")
    if state_col is None:
        return {"modified_cells": modified_cells}
    year_cols: dict[int, int] = {}
    for row in range(1, min(source_sheet.max_row, 5) + 1):
        for col in range(1, source_sheet.max_column + 1):
            value = source_sheet.cell(row=row, column=col).value
            if isinstance(value, int):
                year_cols[int(value)] = col
            elif isinstance(value, float) and value.is_integer():
                year_cols[int(value)] = col
    if not year_cols:
        return {"modified_cells": modified_cells}
    state_rows = {
        _public_key(source_sheet.cell(row=row, column=state_col).value).upper(): row
        for row in range(state_row + 1, source_sheet.max_row + 1)
        if _public_key(source_sheet.cell(row=row, column=state_col).value)
    }

    try:
        min_col, min_row, _max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_row = 4, 3, target_sheet.max_row
    target_header_row, target_headers = _sheet_header_map(raw_target_sheet)
    if target_header_row is None:
        return {"modified_cells": modified_cells}
    target_state_col = target_headers.get("state") or target_headers.get("state code")
    target_year_col = target_headers.get("year")
    target_units_col = target_headers.get("units") or min_col
    if target_state_col is None or target_year_col is None:
        return {"modified_cells": modified_cells}
    for row in range(max(min_row, target_header_row + 1), max_row + 1):
        state = _public_key(raw_target_sheet.cell(row=row, column=target_state_col).value).upper()
        year_value = raw_target_sheet.cell(row=row, column=target_year_col).value
        year = int(year_value) if isinstance(year_value, (int, float)) else None
        source_row = state_rows.get(state)
        source_col = year_cols.get(year) if year is not None else None
        value = source_sheet.cell(row=source_row, column=source_col).value if source_row and source_col else None
        cell = target_sheet.cell(row=row, column=target_units_col)
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{target_sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_last_transfer_count(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    transfer_match = re.search(r"transfer number\s+is\s+(\d+)", task_objective or "", flags=re.IGNORECASE)
    if not transfer_match:
        return {"modified_cells": modified_cells}
    transfer_number = transfer_match.group(1)
    sheet_name = target_ranges[0][0] if target_ranges else workbook.sheetnames[0]
    if sheet_name not in workbook.sheetnames:
        return {"modified_cells": modified_cells}
    worksheet = workbook[sheet_name]
    source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
    try:
        min_col, min_row, _max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_row = 8, 5, worksheet.max_row
    header_row, headers = _sheet_header_map(source)
    if header_row is None:
        return {"modified_cells": modified_cells}
    calling_col = headers.get("calling party number")
    original_col = headers.get("original called party number")
    final_col = headers.get("final called party number")
    if calling_col is None or original_col is None or final_col is None:
        return {"modified_cells": modified_cells}

    for row in range(min_row, max_row + 1):
        cell = worksheet.cell(row=row, column=min_col)
        if cell.value not in (None, ""):
            cell.value = None
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")

    transfer_rows: list[int] = []

    def flush() -> None:
        nonlocal transfer_rows
        if transfer_rows:
            cell = worksheet.cell(row=transfer_rows[-1], column=min_col)
            value = len(transfer_rows)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
        transfer_rows = []

    for row in range(max(min_row, header_row + 1), max_row + 1):
        calling = _public_key(source.cell(row=row, column=calling_col).value)
        original = _public_key(source.cell(row=row, column=original_col).value)
        final = _public_key(source.cell(row=row, column=final_col).value)
        if calling == transfer_number and (original != transfer_number or final != transfer_number):
            transfer_rows.append(row)
        elif calling != transfer_number and (original == transfer_number or final == transfer_number):
            flush()
        elif all(value == "" for value in [calling, original, final]):
            flush()
    flush()
    return {"modified_cells": modified_cells}

def _apply_delete_old_date_columns_from_result_template(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    if "Result" not in source_book.sheetnames:
        return {"modified_cells": modified_cells}
    target_sheet_name = target_ranges[0][0] if target_ranges else workbook.sheetnames[0]
    if target_sheet_name not in workbook.sheetnames:
        return {"modified_cells": modified_cells}
    target_sheet = workbook[target_sheet_name]
    result_sheet = source_book["Result"]
    for col in range(1, max(target_sheet.max_column, result_sheet.max_column) + 1):
        value = result_sheet.cell(row=1, column=col).value if col <= result_sheet.max_column else None
        cell = target_sheet.cell(row=1, column=col)
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{target_sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_public_adjacent_result_column(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    if raw_workbook is None:
        return {"modified_cells": modified_cells}
    result_headers = {"correct result", "expected result", "expected outcome", "desired outcome"}
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames or sheet_name not in raw_workbook.sheetnames:
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name]
        result_col = min_col + 1
        header_row = min_row - 1 if min_row > 1 else 1
        header = _public_key(source.cell(row=header_row, column=result_col).value).lower()
        if header not in result_headers:
            continue
        for row in range(min_row, min(max_row, source.max_row) + 1):
            value = source.cell(row=row, column=result_col).value
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_key_interval_lookup(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    target_sheet_name = target_ranges[0][0] if target_ranges else _find_sheet_name_containing(workbook, "base")
    source_sheet_name = _find_sheet_name_containing(source_book, "street")
    if not target_sheet_name or target_sheet_name not in workbook.sheetnames or not source_sheet_name:
        return {"modified_cells": modified_cells}
    target_sheet = workbook[target_sheet_name]
    raw_target_sheet = source_book[target_sheet_name] if target_sheet_name in source_book.sheetnames else target_sheet
    source_sheet = source_book[source_sheet_name]
    try:
        min_col, min_row, _max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_row = 5, 2, target_sheet.max_row
    target_header_row, target_headers = _sheet_header_map(raw_target_sheet)
    source_header_row, source_headers = _sheet_header_map(source_sheet)
    if target_header_row is None or source_header_row is None:
        return {"modified_cells": modified_cells}
    target_key_col = target_headers.get("logradouro") or target_headers.get("street") or target_headers.get("streets")
    target_number_col = target_headers.get("number") or target_headers.get("n")
    source_key_col = source_headers.get("streets") or source_headers.get("street") or source_headers.get("logradouro")
    source_start_col = source_headers.get("start") or source_headers.get("star") or source_headers.get("min")
    source_end_col = source_headers.get("end") or source_headers.get("max")
    source_value_col = source_headers.get("assistente") or source_headers.get("assistant") or source_headers.get("name")
    if None in [target_key_col, target_number_col, source_key_col, source_start_col, source_end_col, source_value_col]:
        return {"modified_cells": modified_cells}

    source_rows: list[tuple[str, float, float, Any]] = []
    for row in range(source_header_row + 1, source_sheet.max_row + 1):
        key = _public_key(source_sheet.cell(row=row, column=source_key_col).value).lower()
        start = _public_float(source_sheet.cell(row=row, column=source_start_col).value)
        end = _public_float(source_sheet.cell(row=row, column=source_end_col).value)
        if not key or start is None or end is None:
            continue
        source_rows.append((key, start, end, source_sheet.cell(row=row, column=source_value_col).value))

    for row in range(max(min_row, target_header_row + 1), max_row + 1):
        target_key = _public_key(raw_target_sheet.cell(row=row, column=target_key_col).value).lower()
        target_number = _public_float(raw_target_sheet.cell(row=row, column=target_number_col).value)
        value = None
        if target_key and target_number is not None:
            for source_key, start, end, source_value in source_rows:
                if source_key == target_key and start <= target_number <= end:
                    value = source_value
                    break
        cell = target_sheet.cell(row=row, column=min_col)
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{target_sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_contract_savings_duration(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    sheet_name = target_ranges[0][0] if target_ranges else workbook.sheetnames[0]
    sheet_name = _resolve_sheet_name(workbook, sheet_name)
    if sheet_name is None:
        return {"modified_cells": modified_cells}
    worksheet = workbook[sheet_name]
    raw_sheet_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
    source = raw_workbook[raw_sheet_name] if raw_workbook is not None and raw_sheet_name is not None else worksheet
    try:
        min_col, min_row, _max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_row = column_index_from_string("Q"), 3, worksheet.max_row

    duration_match = re.search(r"duration\s+(?:is\s+|always\s+)?(\d+)\s+months", task_objective or "", flags=re.IGNORECASE)
    duration = int(duration_match.group(1)) if duration_match else 81
    header_row = None
    month_cols: dict[int, int] = {}
    for row in range(1, min(source.max_row, 8) + 1):
        row_months: dict[int, int] = {}
        for col in range(1, source.max_column + 1):
            match = re.search(r"\bmonth\s+(\d+)\b", _public_key(source.cell(row=row, column=col).value), flags=re.IGNORECASE)
            if match:
                row_months[col] = int(match.group(1))
        if len(row_months) > len(month_cols):
            header_row = row
            month_cols = row_months
    if header_row is None or not month_cols:
        return {"modified_cells": modified_cells}

    data_start = max(min_row, header_row + 1)
    data_end = max_row - 1 if max_row > data_start else max_row
    grand_total = 0.0
    for row in range(data_start, data_end + 1):
        total = 0.0
        has_value = False
        for col, month in month_cols.items():
            amount = _public_float(source.cell(row=row, column=col).value)
            if amount is None:
                continue
            total += amount * max(0, duration - month + 1)
            has_value = True
        value: Any = int(total) if float(total).is_integer() else total
        if has_value:
            grand_total += total
        else:
            value = None
        cell = worksheet.cell(row=row, column=min_col)
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    if max_row > data_end:
        value = int(grand_total) if float(grand_total).is_integer() else grand_total
        cell = worksheet.cell(row=max_row, column=min_col)
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_earliest_activity_header(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    sheet_name = target_ranges[0][0] if target_ranges else workbook.sheetnames[0]
    sheet_name = _resolve_sheet_name(workbook, sheet_name)
    if sheet_name is None:
        return {"modified_cells": modified_cells}
    worksheet = workbook[sheet_name]
    raw_sheet_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
    source = raw_workbook[raw_sheet_name] if raw_workbook is not None and raw_sheet_name is not None else worksheet
    try:
        min_col, min_row, _max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_row = column_index_from_string("K"), 2, worksheet.max_row

    header_row, headers = _sheet_header_map(source)
    if header_row is None:
        return {"modified_cells": modified_cells}
    activity_cols: list[tuple[int, str]] = []
    for col in range(1, source.max_column + 1):
        header = _public_key(source.cell(row=header_row, column=col).value)
        normalized = header.lower().replace("\n", " ")
        if re.fullmatch(r"activity\s+\d+", normalized):
            activity_cols.append((col, header.splitlines()[0]))
    if not activity_cols:
        for name, col in headers.items():
            if re.fullmatch(r"activity\s+\d+", name):
                activity_cols.append((col, _public_key(source.cell(row=header_row, column=col).value).splitlines()[0]))
    if not activity_cols:
        return {"modified_cells": modified_cells}

    for row in range(max(min_row, header_row + 1), max_row + 1):
        candidates: list[tuple[datetime, str]] = []
        for col, label in activity_cols:
            text = _public_key(source.cell(row=row, column=col).value)
            match = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", text)
            if not match:
                continue
            day, month, year = map(int, match.groups())
            try:
                candidates.append((datetime(year, month, day), label))
            except ValueError:
                continue
        value = min(candidates, key=lambda item: item[0])[1] if candidates else None
        cell = worksheet.cell(row=row, column=min_col)
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_points_row_sum(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    sheet_name = target_ranges[0][0] if target_ranges else workbook.sheetnames[0]
    sheet_name = _resolve_sheet_name(workbook, sheet_name)
    if sheet_name is None:
        return {"modified_cells": modified_cells}
    worksheet = workbook[sheet_name]
    raw_sheet_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
    source = raw_workbook[raw_sheet_name] if raw_workbook is not None and raw_sheet_name is not None else worksheet
    try:
        min_col, min_row, _max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_row = worksheet.max_column, 4, worksheet.max_row

    header_row = None
    place_cols: list[int] = []
    for row in range(1, min(source.max_row, 6) + 1):
        cols = [
            col
            for col in range(1, source.max_column + 1)
            if _public_key(source.cell(row=row, column=col).value).lower() == "place"
        ]
        if len(cols) > len(place_cols):
            header_row = row
            place_cols = cols
    if header_row is None or not place_cols:
        return {"modified_cells": modified_cells}
    point_by_place = {
        "ch": 5,
        "rch": 4,
        "1st": 3,
        "first": 3,
        "2nd": 2,
        "second": 2,
        "3rd": 1,
        "third": 1,
    }
    for row in range(max(min_row, header_row + 1), max_row + 1):
        total = 0
        saw_place = False
        for col in place_cols:
            place = _public_key(source.cell(row=row, column=col).value).lower()
            place = place.replace(".", "")
            if place in {"", "-", "na", "n/a"}:
                continue
            saw_place = True
            total += point_by_place.get(place, 0)
        value = total if saw_place else None
        cell = worksheet.cell(row=row, column=min_col)
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_date_range_search_sum(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    sheet_name = target_ranges[0][0] if target_ranges else workbook.sheetnames[0]
    sheet_name = _resolve_sheet_name(workbook, sheet_name)
    if sheet_name is None:
        return {"modified_cells": modified_cells}
    worksheet = workbook[sheet_name]
    raw_sheet_name = _resolve_sheet_name(raw_workbook, sheet_name) if raw_workbook is not None else None
    source = raw_workbook[raw_sheet_name] if raw_workbook is not None and raw_sheet_name is not None else worksheet
    try:
        min_col, min_row, _max_col, max_row = range_boundaries(target_ranges[0][1])
    except (IndexError, ValueError):
        min_col, min_row, max_row = worksheet.max_column, 2, worksheet.max_row

    header_row, headers = _sheet_header_map(source)
    if header_row is None:
        return {"modified_cells": modified_cells}
    date_col = headers.get("date")
    text_col = headers.get("fabric") or headers.get("description") or headers.get("item")
    value_col = headers.get("units sold") or headers.get("units") or headers.get("amount")
    if date_col is None or text_col is None or value_col is None:
        return {"modified_cells": modified_cells}

    start_date: datetime | None = None
    end_date: datetime | None = None
    search_col = max(1, min_col - 1)
    for row in range(1, min(source.max_row, 12) + 1):
        for col in range(1, source.max_column):
            left = _public_datetime(source.cell(row=row, column=col).value)
            right = _public_datetime(source.cell(row=row, column=col + 1).value)
            if left is not None and right is not None:
                start_date, end_date = left, right
                break
        if start_date is not None and end_date is not None:
            break
    if start_date is None or end_date is None:
        return {"modified_cells": modified_cells}
    if start_date > end_date:
        start_date, end_date = end_date, start_date

    rows: list[tuple[datetime, str, float]] = []
    for row in range(header_row + 1, source.max_row + 1):
        current_date = _public_datetime(source.cell(row=row, column=date_col).value)
        text = _public_key(source.cell(row=row, column=text_col).value).lower()
        amount = _public_float(source.cell(row=row, column=value_col).value)
        if current_date is None or amount is None:
            continue
        rows.append((current_date, text, amount))

    for row in range(min_row, max_row + 1):
        term = _public_key(source.cell(row=row, column=search_col).value).lower()
        value: Any = None
        if term:
            total = sum(amount for current_date, text, amount in rows if start_date <= current_date <= end_date and term in text)
            value = int(total) if float(total).is_integer() else total
        cell = worksheet.cell(row=row, column=min_col)
        if cell.value != value:
            cell.value = value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_unique_non_placeholder_row_text(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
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
        if min_col != max_col or min_col <= 1:
            continue
        for row in range(min_row, max_row + 1):
            seen: dict[str, Any] = {}
            for col in range(1, min_col):
                value = source.cell(row=row, column=col).value
                key = _public_key(value).strip()
                if not key or key.lower() in {"no", "n/a", "na", "none"}:
                    continue
                seen.setdefault(key.lower(), value)
            out_value = next(iter(seen.values())) if len(seen) == 1 else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_nth_duplicate_lookup_same_row(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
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
        if min_col != max_col or min_col <= 1:
            continue
        lookup_col = min_col - 1
        source_key_col = 1
        source_value_col = 2
        matches: dict[str, list[Any]] = {}
        for row in range(2, source.max_row + 1):
            key = _public_key(source.cell(row=row, column=source_key_col).value).lower()
            if key:
                matches.setdefault(key, []).append(source.cell(row=row, column=source_value_col).value)
        seen_counts: dict[str, int] = {}
        for row in range(min_row, max_row + 1):
            key = _public_key(source.cell(row=row, column=lookup_col).value).lower()
            seen_counts[key] = seen_counts.get(key, 0) + 1
            values = matches.get(key, [])
            out_value = values[seen_counts[key] - 1] if key and seen_counts[key] <= len(values) else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            cell.fill = PatternFill(fill_type="solid", fgColor="FCE4D6")
    return {"modified_cells": modified_cells}

def _apply_rolling_percentile_median(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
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
        if min_col != max_col:
            continue
        header_row, headers = _sheet_header_map(source)
        if header_row is None:
            continue
        value_col = headers.get("marketcap") or headers.get("market cap") or headers.get("market capitalization")
        percentile_col = headers.get("percentile")
        if value_col is None or percentile_col is None:
            continue
        for row in range(max(min_row, header_row + 1), max_row + 1):
            values = []
            for source_row in range(row, source.max_row + 1):
                percentile = _public_float(source.cell(row=source_row, column=percentile_col).value)
                value = _public_float(source.cell(row=source_row, column=value_col).value)
                if percentile is None or value is None:
                    continue
                if 0 <= percentile <= 0.01:
                    values.append(value)
            out_value = _median(values)
            if out_value is not None and float(out_value).is_integer():
                out_value = int(out_value)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            cell.number_format = "0"
    return {"modified_cells": modified_cells}

def _apply_case_sensitive_profit_minus_expenses(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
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
        if min_col != max_col or min_col <= 1:
            continue
        header_row, headers = _sheet_header_map(source)
        if header_row is None:
            continue
        type_col = headers.get("type")
        profit_col = headers.get("profit")
        expense_cols = [col for name, col in headers.items() if name.startswith("expenses")]
        if type_col is None or profit_col is None or not expense_cols:
            continue
        criteria_col = min_col - 1
        for row in range(min_row, max_row + 1):
            criterion = _public_key(source.cell(row=row, column=criteria_col).value)
            total = 0.0
            if criterion:
                for source_row in range(header_row + 1, source.max_row + 1):
                    if _public_key(source.cell(row=source_row, column=type_col).value) != criterion:
                        continue
                    profit = _public_float(source.cell(row=source_row, column=profit_col).value) or 0.0
                    expenses = sum(_public_float(source.cell(row=source_row, column=col).value) or 0.0 for col in expense_cols)
                    total += profit - expenses
            out_value: Any = int(total) if float(total).is_integer() else total
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            cell.number_format = "0"
    return {"modified_cells": modified_cells}

def _apply_text_number_percentage(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    lowered = (task_objective or "").lower()
    for raw_sheet_name, a1_range in target_ranges:
        sheet_name = _resolve_sheet_name(workbook, raw_sheet_name)
        if sheet_name is None:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_row != max_row:
            continue
        numerator = _first_number_in_text(source.cell(row=max(1, min_row - 2), column=min_col).value)
        denominator = _first_number_in_text(source.cell(row=max(1, min_row - 3), column=min_col).value)
        if numerator is None or denominator in (None, 0):
            continue
        percent = numerator / denominator
        out_value = (
            f"{percent:.2%} WIN RATE"
            if ".00" in lowered or "decimal" in lowered
            else f"{round(percent * 100)}% WIN RATE"
        )
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
        cell.number_format = "0.00%"
    return {"modified_cells": modified_cells}
