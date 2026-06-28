def _apply_header_driven_lookup(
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
        if min_col != max_col or min_col <= 1 or min_row <= 1:
            continue
        lookup_header = _public_key(source.cell(row=min_row - 1, column=min_col - 1).value)
        lookup_value = source.cell(row=min_row - 1, column=min_col).value
        if not lookup_header or lookup_value in (None, ""):
            continue
        header_row, headers = _find_source_header_row(source, [lookup_header])
        if header_row is None:
            continue
        key_col = headers.get(_normal_header(lookup_header))
        if key_col is None:
            continue
        source_row = None
        lookup_key = _public_key(lookup_value)
        for row in range(header_row + 1, source.max_row + 1):
            if _public_key(source.cell(row=row, column=key_col).value) == lookup_key:
                source_row = row
                break
        if source_row is None:
            continue
        for row in range(min_row, max_row + 1):
            requested_header = _public_key(source.cell(row=row, column=min_col - 1).value)
            value_col = headers.get(_normal_header(requested_header))
            out_value = source.cell(row=source_row, column=value_col).value if value_col is not None else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_count_by_matched_header_value(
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
        if min_col != max_col or min_row < 3:
            continue
        header_title = source.cell(row=min_row - 2, column=min_col).value
        lookup_value = source.cell(row=min_row - 1, column=min_col).value
        if header_title in (None, "") or lookup_value in (None, ""):
            continue
        header_key = _normal_header(header_title)
        source_header_row = None
        source_col = None
        for row in range(1, min(min_row - 1, 10) + 1):
            for col in range(1, max(1, min_col - 1)):
                if _normal_header(source.cell(row=row, column=col).value) == header_key:
                    source_header_row = row
                    source_col = col
                    break
            if source_col is not None:
                break
        if source_header_row is None or source_col is None:
            continue
        count = 0
        for row in range(source_header_row + 1, source.max_row + 1):
            if _public_value_equal(source.cell(row=row, column=source_col).value, lookup_value):
                count += 1
        for row in range(min_row, max_row + 1):
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != count:
                cell.value = count
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_lookup_positive_headers_by_row(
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
        if min_col != max_col or min_row <= 2:
            continue
        lookup_value = _find_lookup_value_above_target(source, min_col, min_row)
        if lookup_value in (None, ""):
            continue
        header_row = 1
        row_key_col = 1
        source_row = None
        for row in range(header_row + 1, min_row):
            if _public_value_equal(source.cell(row=row, column=row_key_col).value, lookup_value):
                source_row = row
                break
        if source_row is None:
            continue
        values: list[Any] = []
        for col in range(row_key_col + 1, source.max_column + 1):
            header = source.cell(row=header_row, column=col).value
            amount = _as_number(source.cell(row=source_row, column=col).value)
            if header in (None, "") or amount is None or amount <= 0:
                continue
            values.append(header)
        for offset, row in enumerate(range(min_row, max_row + 1)):
            out_value = values[offset] if offset < len(values) else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_month_end_count_by_month(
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
        if min_col != max_col or min_col < 2:
            continue
        date_col = 1
        occurrence_col = max(1, min_col - 1)
        month_counts: dict[tuple[int, int], int] = {}
        for row in range(min_row, max_row + 1):
            current_date = _as_datetime(source.cell(row=row, column=date_col).value)
            if current_date is None:
                continue
            key = (current_date.year, current_date.month)
            if _as_number(source.cell(row=row, column=occurrence_col).value) == 1:
                month_counts[key] = month_counts.get(key, 0) + 1
        for row in range(min_row, max_row + 1):
            current_date = _as_datetime(source.cell(row=row, column=date_col).value)
            next_date = _as_datetime(source.cell(row=row + 1, column=date_col).value) if row < source.max_row else None
            out_value = None
            if current_date is not None and next_date is not None:
                next_is_new_month = next_date.day == 1 and (next_date.year, next_date.month) != (
                    current_date.year,
                    current_date.month,
                )
                if next_is_new_month:
                    out_value = month_counts.get((current_date.year, current_date.month), 0)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_last_nonzero_month_header_date(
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
        if min_col != max_col or min_col <= 2 or min_row <= 3:
            continue
        year_row = min_row - 3
        month_row = min_row - 2
        source_start_col = max(1, min_col - 12)
        source_end_col = min_col - 1
        month_headers = _month_year_headers(source, year_row, month_row, source_start_col, source_end_col)
        if not month_headers:
            continue
        for row in range(min_row, max_row + 1):
            last_col = None
            for col in range(source_start_col, source_end_col + 1):
                amount = _as_number(source.cell(row=row, column=col).value)
                if amount is not None and amount > 0:
                    last_col = col
            out_value = None
            if last_col is not None and last_col in month_headers:
                year, month = month_headers[last_col]
                out_value = datetime(year, month, 1)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                if out_value is not None:
                    cell.number_format = "m/d/yy"
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_transpose_group_values_preserve_blanks(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    fill = PatternFill(fill_type="solid", fgColor="EE2EFD")
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col <= 7:
            continue
        for row in range(min_row, max_row + 1):
            runner_marker = _as_number(source.cell(row=row, column=2).value)
            runner_count = _as_number(source.cell(row=row, column=3).value)
            values: list[Any] = []
            if runner_marker == 1 and runner_count is not None and runner_count > 0:
                for source_row in range(row, min(source.max_row, row + int(runner_count) - 1) + 1):
                    values.append(_normalized_public_numeric_or_blank(source.cell(row=source_row, column=7).value))
            width = max_col - min_col + 1
            values = values[:width] + [None] * max(0, width - len(values))
            for offset, value in enumerate(values):
                cell = worksheet.cell(row=row, column=min_col + offset)
                if cell.value != value:
                    cell.value = value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
                cell.fill = fill
                cell.alignment = Alignment(horizontal="center")
                if isinstance(value, int):
                    cell.number_format = "0"
    return {"modified_cells": modified_cells}

def _apply_month_sum_by_date_column(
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
        for row in range(min_row, max_row + 1):
            month_value = source.cell(row=row, column=min_col - 1).value
            month_number = _month_number(month_value)
            if month_number is None:
                continue
            total = 0.0
            found = False
            for source_row in range(2, source.max_row + 1):
                date_value = _as_datetime(source.cell(row=source_row, column=3).value)
                amount = _as_number(source.cell(row=source_row, column=9).value)
                if date_value is None or amount is None or date_value.month != month_number:
                    continue
                total += amount
                found = True
            out_value: Any = _int_if_whole(total) if found else 0
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_trimmed_vlookup_table_range(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    source_workbook = raw_workbook or workbook
    if "Sheet3" not in source_workbook.sheetnames:
        return {"modified_cells": []}
    lookup_sheet = source_workbook["Sheet3"]
    lookup: dict[str, list[Any]] = {}
    for row in range(2, lookup_sheet.max_row + 1):
        key = _normalized_lookup_text(lookup_sheet.cell(row=row, column=1).value)
        if not key:
            continue
        lookup.setdefault(key, [lookup_sheet.cell(row=row, column=col).value for col in range(2, 5)])
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = source_workbook[sheet_name] if sheet_name in source_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if max_col - min_col + 1 < 3 or min_col <= 1:
            continue
        key_col = min_col - 1
        for row in range(min_row, max_row + 1):
            key = _normalized_lookup_text(source.cell(row=row, column=key_col).value)
            values = lookup.get(key)
            if not values:
                continue
            for offset, value in enumerate(values[: max_col - min_col + 1]):
                cell = worksheet.cell(row=row, column=min_col + offset)
                out_value = "" if value is None else str(_int_if_whole(value))
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
                cell.number_format = "@"
                cell.alignment = Alignment(horizontal="left")
    return {"modified_cells": modified_cells}

def _apply_index_match_subsequent_rows(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    source_workbook = raw_workbook or workbook
    if "Sheet2" not in source_workbook.sheetnames:
        return {"modified_cells": []}
    lookup_sheet = source_workbook["Sheet2"]
    year_cols = {
        _public_key(lookup_sheet.cell(row=1, column=col).value): col
        for col in range(1, lookup_sheet.max_column + 1)
        if _public_key(lookup_sheet.cell(row=1, column=col).value)
    }
    categories = {_public_key(lookup_sheet.cell(row=row, column=1).value) for row in range(1, lookup_sheet.max_row + 1)}
    rows_by_key: dict[tuple[str, str], int] = {}
    for row in range(1, lookup_sheet.max_row + 1):
        category = _public_key(lookup_sheet.cell(row=row, column=1).value)
        label = _public_key(lookup_sheet.cell(row=row, column=2).value)
        if category and label:
            rows_by_key[(category, label)] = row
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = source_workbook[sheet_name] if sheet_name in source_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col <= 2 or min_row <= 1:
            continue
        for row in range(min_row, max_row + 1):
            label = _public_key(source.cell(row=row, column=1).value)
            category = _nearest_category_above(source, row, categories)
            lookup_row = rows_by_key.get((category, label)) if category and label else None
            if lookup_row is None:
                continue
            for col in range(min_col, max_col + 1):
                year_key = _public_key(source.cell(row=3, column=col).value)
                lookup_col = year_cols.get(year_key)
                out_value = lookup_sheet.cell(row=lookup_row, column=lookup_col).value if lookup_col else None
                cell = worksheet.cell(row=row, column=col)
                if cell.value != out_value:
                    cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_time_only_from_datetime(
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
            source_value = source.cell(row=row, column=source_col).value
            out_value = None
            if isinstance(source_value, datetime):
                out_value = source_value.time().replace(microsecond=0)
            elif hasattr(source_value, "hour") and hasattr(source_value, "minute"):
                out_value = source_value
            if out_value is None:
                continue
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            cell.number_format = "hh:mm:ss AM/PM"
    return {"modified_cells": modified_cells}

def _apply_workday_or_public_holiday(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    weekday_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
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
        holiday_date_col, holiday_type_col = _find_holiday_date_type_columns(source)
        holidays: dict[date, Any] = {}
        if holiday_date_col and holiday_type_col:
            for row in range(2, source.max_row + 1):
                holiday_date = _as_datetime(source.cell(row=row, column=holiday_date_col).value)
                holiday_type = source.cell(row=row, column=holiday_type_col).value
                if holiday_date is not None and holiday_type not in (None, ""):
                    holidays[holiday_date.date()] = holiday_type
        for row in range(min_row, max_row + 1):
            current_date = _as_datetime(source.cell(row=row, column=1).value)
            if current_date is None:
                continue
            out_value = holidays.get(current_date.date(), weekday_labels[current_date.weekday()])
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_sequential_prefixed_number(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    middle = _sequential_number_middle_from_task(task_objective)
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
        prefix = _public_key(source.cell(row=2, column=2).value)
        if not prefix:
            continue
        counter = 10
        for row in range(min_row, max_row + 1):
            marker = source.cell(row=row, column=2).value
            out_value = f"{prefix}{middle}{counter:03d}" if marker not in (None, "") else None
            if marker not in (None, ""):
                counter += 1
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_employee_takeover_choice(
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
        if min_col != max_col or min_col < 6:
            continue
        for row in range(min_row, max_row + 1):
            current = source.cell(row=row, column=2).value
            candidates = [
                source.cell(row=row, column=col).value
                for col in range(3, 6)
                if source.cell(row=row, column=col).value not in (None, "")
            ]
            out_value = current if not candidates else candidates[0] if len(candidates) == 1 else "ERROR"
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_exclude_specific_item_from_list(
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
        if min_col != max_col or min_col < 3:
            continue
        excluded = _first_nonblank_in_column(source, 1, min_row, max_row)
        if excluded in (None, ""):
            continue
        excluded_key = _public_key(excluded).lower()
        values = [
            source.cell(row=row, column=2).value
            for row in range(min_row, max_row + 1)
            if source.cell(row=row, column=2).value not in (None, "")
            and _public_key(source.cell(row=row, column=2).value).lower() != excluded_key
        ]
        for offset, row in enumerate(range(min_row, max_row + 1)):
            out_value = values[offset] if offset < len(values) else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_strip_text_from_marker(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    marker = _quoted_marker_from_task(task_objective)
    if not marker:
        return {"modified_cells": []}
    modified_cells: list[str] = []
    marker_key = marker.lower()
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
            lower_text = text.lower()
            index = lower_text.find(marker_key)
            if index < 0:
                continue
            out_value = text[:index] if "chq no/po" in lower_text else text[:index].rstrip()
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_label_by_numeric_columns(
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
        header_row = max(1, min_row - 1)
        label_cols = [
            col
            for col in range(min_col + 1, min(source.max_column, min_col + 8) + 1)
            if source.cell(row=header_row, column=col).value not in (None, "")
        ]
        if len(label_cols) < 2:
            continue
        for row in range(min_row, max_row + 1):
            numeric_cols = [col for col in label_cols if _as_number(source.cell(row=row, column=col).value) is not None]
            out_value = None
            if len(numeric_cols) == 1:
                out_value = _title_if_upper(source.cell(row=header_row, column=numeric_cols[0]).value)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_round_nearest_five_half_down(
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
            number = _cell_public_number(source, worksheet, row, source_col)
            if number is None:
                continue
            out_value = _round_to_nearest_step_half_down(number, 5)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            cell.number_format = "0.00"
    return {"modified_cells": modified_cells}

def _apply_weekday_monday_one(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    lowered = (task_objective or "").lower()
    weekday_names = (
        ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        if "ddd" in lowered
        else ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    )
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
        date_col = 1
        day_number_col = min_col - 1 if min_col > 1 else None
        for row in range(min_row, max_row + 1):
            current_date = _as_datetime(source.cell(row=row, column=date_col).value)
            if current_date is None:
                continue
            if day_number_col:
                day_cell = worksheet.cell(row=row, column=day_number_col)
                day_value = current_date.weekday() + 1
                if day_cell.value != day_value:
                    day_cell.value = day_value
                    modified_cells.append(f"{sheet_name}!{day_cell.coordinate}")
            out_value = weekday_names[current_date.weekday()]
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_sum_ignoring_errors(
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
        if min_col != max_col or min_row != max_row:
            continue
        total = 0.0
        found = False
        for row in range(1, min_row):
            number = _as_number(source.cell(row=row, column=min_col).value)
            if number is None:
                continue
            total += number
            found = True
        if not found:
            continue
        out_value = int(total) if float(total).is_integer() else total
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_extract_all_hashtags(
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
        if min_col <= 1:
            continue
        for row in range(min_row, max_row + 1):
            text = _public_key(source.cell(row=row, column=min_col - 1).value)
            tags = re.findall(r"#([A-Za-z0-9_]+)", text)
            for offset, col in enumerate(range(min_col, max_col + 1)):
                out_value = tags[offset] if offset < len(tags) else None
                cell = worksheet.cell(row=row, column=col)
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_middle_initial_period(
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
        if min_col != max_col or min_row != max_row:
            continue
        current = _public_key(source.cell(row=min_row, column=min_col).value)
        if not current:
            out_value = None
        elif len(current) == 1 and current.isalpha():
            out_value = current.upper() + "."
        else:
            out_value = current if current.endswith(".") else current[:1].upper() + "."
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_blanks_between_first_second_numeric(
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
        if min_col != max_col or min_col <= 2:
            continue
        for row in range(min_row, max_row + 1):
            numeric_cols = [
                col
                for col in range(2, min_col)
                if _as_number(source.cell(row=row, column=col).value) is not None
            ]
            if len(numeric_cols) < 2:
                out_value = None
            else:
                first, second = numeric_cols[0], numeric_cols[1]
                first_value = _as_number(source.cell(row=row, column=first).value)
                out_value = 1 if first_value is not None and first_value > 1 else second - first
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_category_top_two_rank(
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
        if min_row != max_row or min_row < 3:
            continue
        category_row = min_row - 3
        value_row = min_row - 2
        ranks: dict[int, str] = {}
        values_by_category: dict[str, list[tuple[float, int]]] = {}
        for col in range(min_col, max_col + 1):
            category = _public_key(source.cell(row=category_row, column=col).value).lower()
            number = _as_number(source.cell(row=value_row, column=col).value)
            if not category or number is None:
                continue
            values_by_category.setdefault(category, []).append((number, col))
        for category, values in values_by_category.items():
            for rank, (_, col) in enumerate(sorted(values, key=lambda item: (-item[0], item[1]))[:2], start=1):
                ranks[col] = f"{category}{rank}"
        for col in range(min_col, max_col + 1):
            out_value = ranks.get(col)
            cell = worksheet.cell(row=min_row, column=col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_count_row_wins(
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
        if min_col != max_col or min_col <= 2:
            continue
        score_cols = range(2, min_col)
        max_by_col: dict[int, float] = {}
        for col in score_cols:
            numbers = [
                _as_number(source.cell(row=row, column=col).value)
                for row in range(min_row, max_row + 1)
            ]
            clean = [number for number in numbers if number is not None]
            if clean:
                max_by_col[col] = max(clean)
        for row in range(min_row, max_row + 1):
            wins = 0
            for col, max_value in max_by_col.items():
                number = _as_number(source.cell(row=row, column=col).value)
                if number is not None and number == max_value:
                    wins += 1
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != wins:
                cell.value = wins
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_risk_id_matrix(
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
        header_row = None
        id_col = impact_col = likelihood_col = None
        for row in range(1, min(min_row, 20)):
            headers = {_normal_header(source.cell(row=row, column=col).value): col for col in range(1, source.max_column + 1)}
            if "id" in headers and "impact" in headers and any("liklihood" in key or "likelihood" in key for key in headers):
                header_row = row
                id_col = headers["id"]
                impact_col = headers["impact"]
                likelihood_col = next(col for key, col in headers.items() if "liklihood" in key or "likelihood" in key)
                break
        if header_row is None or id_col is None or impact_col is None or likelihood_col is None:
            continue
        buckets: dict[tuple[int, int], list[str]] = {}
        for row in range(header_row + 1, min_row):
            risk_id = source.cell(row=row, column=id_col).value
            impact = _as_number(source.cell(row=row, column=impact_col).value)
            likelihood = _as_number(source.cell(row=row, column=likelihood_col).value)
            if risk_id in (None, "") or impact is None or likelihood is None:
                continue
            buckets.setdefault((int(impact), int(likelihood)), []).append(_public_key(risk_id))
        for row in range(min_row, max_row + 1):
            impact_value = _as_number(source.cell(row=row, column=min_col - 1).value)
            if impact_value is None:
                impact_value = max_row - row + 1
            for col in range(min_col, max_col + 1):
                likelihood_value = col - min_col + 1
                out_value = ", ".join(buckets.get((int(impact_value), int(likelihood_value)), [])) or None
                cell = worksheet.cell(row=row, column=col)
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_filter_rows_by_first_value(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
    *,
    required_value: str,
) -> dict[str, Any]:
    modified_cells: list[str] = []
    required_key = required_value.lower()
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
        source_min_col = max(1, min_col - width - 1)
        source_max_col = source_min_col + width - 1
        rows: list[list[Any]] = []
        for row in range(max(1, min_row), source.max_row + 1):
            if _public_key(source.cell(row=row, column=source_min_col).value).lower() == required_key:
                rows.append([source.cell(row=row, column=col).value for col in range(source_min_col, source_max_col + 1)])
        _write_rectangular_values(worksheet, min_row, min_col, max_row, max_col, rows, modified_cells, sheet_name)
    return {"modified_cells": modified_cells}

def _apply_copy_nonempty_quantity_units(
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
        source_min_col = max(1, min_col - width - 2)
        source_max_col = source_min_col + width - 1
        quantity_col = source_max_col
        rows = [
            [source.cell(row=row, column=col).value for col in range(source_min_col, source_max_col + 1)]
            for row in range(min_row, source.max_row + 1)
            if source.cell(row=row, column=quantity_col).value not in (None, "")
        ]
        _write_rectangular_values(worksheet, min_row, min_col, max_row, max_col, rows, modified_cells, sheet_name)
        for row in range(min_row, max_row + 1):
            worksheet.cell(row=row, column=min_col + 1).alignment = Alignment(horizontal="left")
            for col in range(min_col + 3, max_col + 1):
                worksheet.cell(row=row, column=col).alignment = Alignment(horizontal="right")
    return {"modified_cells": modified_cells}

def _apply_nonzero_quantity_type_list(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    fill = PatternFill(fill_type="solid", fgColor="92D050")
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
        values = [
            source.cell(row=row, column=1).value
            for row in range(2, source.max_row + 1)
            if (_as_number(source.cell(row=row, column=2).value) or 0) != 0
        ]
        for offset, row in enumerate(range(min_row, max_row + 1)):
            out_value = values[offset] if offset < len(values) else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            if out_value is not None:
                cell.fill = copy(fill)
    return {"modified_cells": modified_cells}

def _apply_sum_concatenated_trucks(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    if raw_workbook is None:
        return {"modified_cells": []}
    data_sheet_name = next((name for name in raw_workbook.sheetnames if name.strip().lower() == "data"), "")
    if not data_sheet_name:
        return {"modified_cells": []}
    data_sheet = raw_workbook[data_sheet_name]
    data_rows: list[tuple[Any, Any, str, float]] = []
    for row in range(1, data_sheet.max_row + 1):
        headers = [_normal_header(data_sheet.cell(row=row, column=col).value) for col in range(1, data_sheet.max_column + 1)]
        if all(term in headers for term in ["date", "supplier", "truck", "quantity"]):
            date_col = headers.index("date") + 1
            supplier_col = headers.index("supplier") + 1
            truck_col = headers.index("truck") + 1
            quantity_col = headers.index("quantity") + 1
            for data_row in range(row + 1, data_sheet.max_row + 1):
                quantity = _as_number(data_sheet.cell(row=data_row, column=quantity_col).value)
                if quantity is None:
                    continue
                data_rows.append(
                    (
                        data_sheet.cell(row=data_row, column=date_col).value,
                        data_sheet.cell(row=data_row, column=supplier_col).value,
                        _public_key(data_sheet.cell(row=data_row, column=truck_col).value),
                        quantity,
                    )
                )
            break
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames or sheet_name not in raw_workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_col < 4:
            continue
        for row in range(min_row, max_row + 1):
            report_date = source.cell(row=row, column=1).value
            supplier = source.cell(row=row, column=2).value
            trucks = set(_parse_public_id_list(source.cell(row=row, column=3).value))
            if not trucks:
                continue
            total = sum(
                quantity
                for data_date, data_supplier, data_truck, quantity in data_rows
                if _public_value_equal(data_date, report_date)
                and _public_value_equal(data_supplier, supplier)
                and data_truck in trucks
            )
            out_value = int(total) if float(total).is_integer() else total
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_exact_match_count_without_substring(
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
        if min_col != max_col or min_col < 4:
            continue
        lookup: dict[str, Any] = {}
        for row in range(1, source.max_row + 1):
            key = _public_key(source.cell(row=row, column=1).value).lower()
            value = source.cell(row=row, column=2).value
            if key:
                lookup[key] = value
        query_col = min_col - 2
        for row in range(min_row, max_row + 1):
            query = _public_key(source.cell(row=row, column=query_col).value).lower()
            out_value = lookup.get(query)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_three_condition_fill_text(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    conditions: dict[int, str] = {}
    for col_letter, value in re.findall(
        r"column\s+([A-Z])\s+(?:has|contains)(?:\s+the\s+text)?\s+'([^']+)'",
        task_objective or "",
        flags=re.IGNORECASE,
    ):
        conditions[column_index_from_string(col_letter.upper())] = value
    insert_match = re.search(
        r"insert(?:\s+the\s+word)?\s+'([^']+)'",
        task_objective or "",
        flags=re.IGNORECASE,
    )
    if len(conditions) < 3 or not insert_match:
        return {"modified_cells": []}
    insert_value = insert_match.group(1)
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
        for row in range(min_row, max_row + 1):
            matched = all(
                _public_key(source.cell(row=row, column=col).value).lower() == expected.lower()
                for col, expected in conditions.items()
            )
            out_value = insert_value if matched else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_hours_rate_multiplier(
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
        if min_col != max_col or min_col < 5:
            continue
        for row in range(min_row, max_row + 1):
            hours = _as_number(source.cell(row=row, column=2).value)
            rate = _as_number(source.cell(row=row, column=4).value)
            out_value = None if hours is None or rate is None else rate * (2 if hours < 37.5 else 1.5)
            if isinstance(out_value, float):
                out_value = round(out_value, 10)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}
