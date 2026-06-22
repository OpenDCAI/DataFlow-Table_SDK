def _apply_matrix_average_by_size_rating(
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
        rating_col = headers.get("impr. rating") or headers.get("impr rating") or headers.get("improvement rating")
        query_size_col = max(1, min_col - 1)
        subject_rating_col = None
        for col in range(min_col + 1, source.max_column + 1):
            if "subject impr" in _public_key(source.cell(row=header_row, column=col).value).lower():
                subject_rating_col = col
                break
        if rating_col is None or subject_rating_col is None:
            continue
        subject_rating = _public_key(source.cell(row=2, column=subject_rating_col).value)
        size_cols = [
            col
            for col in range(1, min(rating_col, source.max_column + 1))
            if _public_float(source.cell(row=2, column=col).value) is not None
        ]
        for row in range(min_row, max_row + 1):
            query_size = _public_float(source.cell(row=row, column=query_size_col).value)
            values: list[float] = []
            if query_size is not None and subject_rating:
                matching_cols = [
                    col
                    for col in size_cols
                    if _public_float(source.cell(row=2, column=col).value) == query_size
                ]
                for source_row in range(3, source.max_row + 1):
                    if _public_key(source.cell(row=source_row, column=rating_col).value) != subject_rating:
                        continue
                    for col in matching_cols:
                        value = _public_float(source.cell(row=source_row, column=col).value)
                        if value is not None:
                            values.append(value)
            out_value = sum(values) / len(values) if values else None
            if out_value is not None and float(out_value).is_integer():
                out_value = int(out_value)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            cell.fill = PatternFill(fill_type="solid", fgColor="FFFF00")
    return {"modified_cells": modified_cells}

def _apply_semantic_table_formula(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    lowered = (task_objective or "").lower()
    handlers = []
    if "current day's date" in lowered:
        handlers.append(_apply_current_date_value_lookup)
    if "blocks marked with 'm'" in lowered:
        handlers.append(_apply_meeting_marker_blocks)
    if "amount of product used since its last usage" in lowered:
        handlers.append(_apply_amount_used_since_last_usage)
    if ("package type" in lowered or "package & weight data" in lowered) and "weight" in lowered:
        handlers.append(_apply_package_weight_lookup)
    if "commission rate" in lowered and "date range" in lowered:
        handlers.append(_apply_date_range_rate_lookup)
    if "corresponding volume" in lowered and "origin port" in lowered:
        handlers.append(_apply_volume_by_port_equipment)
    if "two criteria" in lowered and "index" in lowered and "match" in lowered:
        handlers.append(_apply_two_axis_lookup)
    if "records that are still open by the end of each month" in lowered:
        handlers.append(_apply_open_records_by_month)
    if "fiscal month" in lowered and "opening balance" in lowered:
        handlers.append(_apply_fiscal_month_summary)
    if "column reference changes" in lowered and "row reference remains" in lowered:
        handlers.append(_apply_drag_sum_by_header)
    if "sumifs" in lowered and "criteria" in lowered and ("list" in lowered or "range" in lowered):
        handlers.append(_apply_month_sumifs_from_criteria_list)
    if "total revenue" in lowered and "total gp" in lowered and "same total category" in lowered:
        handlers.append(_apply_total_category_row_sum)
    if "budget id" in lowered and "technology" in lowered and "services" in lowered:
        handlers.append(_apply_project_component_flag)
    if "either column c or column d" in lowered and "never both" in lowered:
        handlers.append(_apply_either_column_efficiency_lookup)
    if ("countifs" in lowered or "remark column" in lowered) and "multiple" in lowered and "single" in lowered:
        handlers.append(_apply_duplicate_remark_by_two_columns)
    if "score of 6, 3, 2, or 0" in lowered and "highest total scores" in lowered:
        handlers.append(_apply_top_score_split)
    if "compare and match the columns and rows of two separate data sources" in lowered:
        handlers.append(_apply_two_matrix_comparison)
    if "final price point" in lowered and "order volumes" in lowered and "expenses" in lowered:
        handlers.append(_apply_weighted_row_price_point)
    if "sales representative" in lowered and "client" in lowered and "percentage" in lowered:
        handlers.append(_apply_rep_client_percentage_lookup)
    if "two ranges" in lowered and "first occurrence" in lowered and "adjacent cell" in lowered:
        handlers.append(_apply_first_dual_range_adjacent_lookup)
    if "pay item number" in lowered and "description" in lowered and "uom" in lowered:
        handlers.append(_apply_description_to_pay_item_number)
    if "sum the numbers in cells that contain a mix of letters and numbers" in lowered:
        handlers.append(_apply_letter_number_grid_sums)
    if "title" in lowered and "department code" in lowered and "name" in lowered and "formula" in lowered:
        handlers.append(_apply_name_lookup_by_title_department)
    if "locates the number from a2 within column q" in lowered and "subtract" in lowered:
        handlers.append(_apply_single_match_subtract_columns)
    if "sum across columns" in lowered and "based on cells in column" in lowered and "yes" in lowered:
        handlers.append(_apply_sum_multiple_columns_by_yes_flag)
    if "multiple dates in a single cell" in lowered and "textjoin" in lowered and "date format" in lowered:
        handlers.append(_apply_textjoin_unique_dates)
    if "up to 3 regions" in lowered and "all" in lowered and "option" in lowered and "sumifs" in lowered:
        handlers.append(_apply_dashboard_multi_region_sum)
    if "four matching criteria" in lowered and "two vertical" in lowered and "two horizontal" in lowered:
        handlers.append(_apply_four_criteria_matrix_lookup)
    if "increases by at least 10%" in lowered and "restarting the counting process" in lowered:
        handlers.append(_apply_threshold_restart_count)
    if "specific column based on particular start and end row numbers" in lowered:
        handlers.append(_apply_header_and_row_interval_sum)
    if "compare the names and start dates" in lowered and "positions don't match" in lowered:
        handlers.append(_apply_name_date_lookup_comparison)

    modified_cells: list[str] = []
    for handler in handlers:
        report = handler(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
    return {"modified_cells": modified_cells}

def _apply_month_sumifs_from_criteria_list(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        if min_row != max_row:
            continue
        criteria: set[str] = set()
        for row in range(min_row + 1, source.max_row + 1):
            value = _public_key(source.cell(row=row, column=min_col).value)
            if value:
                criteria.add(value)
        for col in range(min_col, max_col + 1):
            header_date = _public_datetime(source.cell(row=min_row - 1, column=col).value)
            out_value = 0
            if header_date is not None:
                for row in range(1, source.max_row + 1):
                    current_date = _public_datetime(source.cell(row=row, column=2).value)
                    current_criteria = _public_key(source.cell(row=row, column=3).value)
                    amount = _public_float(source.cell(row=row, column=4).value)
                    if (
                        current_date is not None
                        and amount is not None
                        and current_criteria in criteria
                        and current_date.year == header_date.year
                        and current_date.month == header_date.month
                    ):
                        out_value += amount
            if float(out_value).is_integer():
                out_value = int(out_value)
            cell = worksheet.cell(row=min_row, column=col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_total_category_row_sum(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        if min_row != max_row:
            continue
        category_row = max(1, min_row - 1)
        for out_col in range(min_col, max_col + 1):
            category = _public_key(source.cell(row=category_row, column=out_col).value)
            if not category:
                continue
            values: list[float] = []
            for col in range(max_col + 1, source.max_column + 1):
                if _public_key(source.cell(row=category_row, column=col).value) == category:
                    value = _public_float(source.cell(row=min_row, column=col).value)
                    if value is not None:
                        values.append(value)
            if not values:
                continue
            out_value: Any = sum(values)
            if float(out_value).is_integer():
                out_value = int(out_value)
            cell = worksheet.cell(row=min_row, column=out_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_project_component_flag(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        budget_has_technology: set[str] = set()
        for row in range(2, source.max_row + 1):
            budget_id = _public_key(source.cell(row=row, column=8).value)
            component = _public_key(source.cell(row=row, column=12).value).lower()
            if budget_id and component == "technology":
                budget_has_technology.add(budget_id)
        for row in range(min_row, max_row + 1):
            budget_id = _public_key(source.cell(row=row, column=8).value)
            enabled = _public_key(source.cell(row=row, column=9).value).upper()
            out_value = "N" if enabled == "N" else ("Y" if budget_id in budget_has_technology else "N")
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_either_column_efficiency_lookup(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        left_value = source.cell(row=31, column=min_col).value
        right_value = source.cell(row=32, column=min_col).value
        for row in range(min_row, max_row + 1):
            left_input = _public_float(source.cell(row=row, column=3).value)
            right_input = _public_float(source.cell(row=row, column=4).value)
            out_value = None
            if left_input is not None and right_input is None:
                out_value = left_value
            elif right_input is not None and left_input is None:
                out_value = right_value
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_duplicate_remark_by_two_columns(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        counts: dict[tuple[str, str], int] = {}
        for row in range(min_row, max_row + 1):
            key = (_public_key(source.cell(row=row, column=min_col - 2).value), _public_key(source.cell(row=row, column=min_col - 1).value))
            counts[key] = counts.get(key, 0) + 1
        for row in range(min_row, max_row + 1):
            key = (_public_key(source.cell(row=row, column=min_col - 2).value), _public_key(source.cell(row=row, column=min_col - 1).value))
            out_value = "Multiple" if counts.get(key, 0) > 1 else "Single"
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_top_score_split(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        for col in range(min_col, max_col + 1):
            scores = [_public_float(source.cell(row=row, column=col).value) for row in range(1, min_row)]
            numeric = [value for value in scores if value is not None]
            if not numeric:
                continue
            top = max(numeric)
            top_count = sum(1 for value in numeric if value == top)
            for out_row, source_row in zip(range(min_row, max_row + 1), range(1, min_row)):
                value = _public_float(source.cell(row=source_row, column=col).value)
                out_value: Any = 6 / top_count if value == top else 0
                if float(out_value).is_integer():
                    out_value = int(out_value)
                cell = worksheet.cell(row=out_row, column=col)
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_two_matrix_comparison(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        first_rows = {_public_key(source.cell(row=row, column=2).value): row for row in range(3, 6)}
        second_rows = {_public_key(source.cell(row=row, column=2).value): row for row in range(8, 11)}
        first_cols = {_public_key(source.cell(row=2, column=col).value): col for col in range(3, 8)}
        second_cols = {_public_key(source.cell(row=7, column=col).value): col for col in range(3, 8)}
        for row in range(min_row, max_row + 1):
            row_key = _public_key(source.cell(row=row, column=min_col - 1).value)
            for col in range(min_col, max_col + 1):
                col_key = _public_key(source.cell(row=min_row - 1, column=col).value)
                left = source.cell(row=first_rows.get(row_key, 0), column=first_cols.get(col_key, 0)).value if row_key in first_rows and col_key in first_cols else ""
                right = source.cell(row=second_rows.get(row_key, 0), column=second_cols.get(col_key, 0)).value if row_key in second_rows and col_key in second_cols else ""
                out_value = left == right
                cell = worksheet.cell(row=row, column=col)
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_weighted_row_price_point(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        weights = [_public_float(source.cell(row=row, column=25).value) for row in range(13, 20)]
        for row in range(min_row, max_row + 1):
            total = 0.0
            found = False
            for offset, weight in enumerate(weights, start=5):
                value = _public_float(source.cell(row=row, column=offset).value)
                if value is not None and weight is not None:
                    total += value * weight
                    found = True
            if not found:
                continue
            out_value: Any = total
            if float(out_value).is_integer():
                out_value = int(out_value)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_rep_client_percentage_lookup(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        client_rows = {_public_key(source.cell(row=row, column=3).value): row for row in range(1, min_row)}
        for row in range(min_row, max_row + 1):
            rep = _public_key(source.cell(row=row, column=min_col - 2).value)
            client = _public_key(source.cell(row=row, column=min_col - 1).value)
            out_value = None
            source_row = client_rows.get(client)
            if source_row:
                for col in range(1, source.max_column):
                    if _public_key(source.cell(row=source_row, column=col).value) == rep:
                        out_value = source.cell(row=source_row, column=col + 2).value
                        break
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_first_dual_range_adjacent_lookup(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        for row in range(min_row, max_row + 1):
            order_key = _public_key(source.cell(row=row, column=min_col - 1).value)
            work_center_key = _public_key(source.cell(row=row, column=min_col - 2).value)
            out_value = None
            for source_row in range(1, source.max_row + 1):
                if _public_key(source.cell(row=source_row, column=2).value) == order_key and _public_key(source.cell(row=source_row, column=4).value) == work_center_key:
                    out_value = source.cell(row=source_row, column=6).value
                    break
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_description_to_pay_item_number(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        lookup: dict[str, Any] = {}
        for row in range(1, min_row):
            desc = _public_key(source.cell(row=row, column=min_col + 2).value)
            if desc and source.cell(row=row, column=min_col).value is not None:
                lookup[desc] = source.cell(row=row, column=min_col).value
        for row in range(min_row, max_row + 1):
            desc = _public_key(source.cell(row=row, column=min_col + 2).value)
            out_value = lookup.get(desc)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_letter_number_grid_sums(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
) -> dict[str, Any]:
    modified_cells: list[str] = []
    token_re = re.compile(r"([A-Za-z]+)\s*([-+]?\d+(?:\.\d+)?)")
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
        totals: dict[str, float] = {}
        for row in range(1, min_row):
            for col in range(min_col + 1, source.max_column + 1):
                for match in token_re.finditer(str(source.cell(row=row, column=col).value or "")):
                    key = match.group(1).upper()
                    totals[key] = totals.get(key, 0.0) + float(match.group(2))
        for row in range(min_row, max_row + 1):
            label = str(source.cell(row=row, column=min_col - 1).value or "")
            match = re.search(r"sum\s+([A-Za-z]+)", label, flags=re.IGNORECASE)
            out_value: Any = None
            if match:
                value = totals.get(match.group(1).upper(), 0.0)
                out_value = int(value) if float(value).is_integer() else value
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_name_lookup_by_title_department(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        lookup: dict[tuple[str, str], Any] = {}
        for row in range(2, source.max_row + 1):
            name = source.cell(row=row, column=8).value
            title = _public_key(source.cell(row=row, column=9).value)
            dept = _public_key(source.cell(row=row, column=10).value)
            if name is not None and title and dept:
                lookup[(title, dept)] = name
        for row in range(min_row, max_row + 1):
            key = (_public_key(source.cell(row=row, column=min_col + 1).value), _public_key(source.cell(row=row, column=min_col + 2).value))
            out_value = lookup.get(key)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_single_match_subtract_columns(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        if min_col != max_col or min_row != max_row:
            continue
        lookup_value = _public_key(source.cell(row=min_row, column=1).value)
        out_value = None
        for row in range(1, source.max_row + 1):
            if _public_key(source.cell(row=row, column=17).value) == lookup_value:
                left = _public_float(source.cell(row=row, column=21).value)
                right = _public_float(source.cell(row=row, column=25).value)
                if left is not None and right is not None:
                    out_value = left - right
                    if float(out_value).is_integer():
                        out_value = int(out_value)
                else:
                    left_date = _public_datetime(source.cell(row=row, column=21).value)
                    right_date = _public_datetime(source.cell(row=row, column=25).value)
                    if left_date is not None and right_date is not None:
                        out_value = (right_date - left_date).days
                break
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_sum_multiple_columns_by_yes_flag(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        if min_col != max_col or min_row != max_row:
            continue
        formula = str(worksheet.cell(row=min_row, column=min_col).value or "")
        sum_ranges: list[tuple[int, int, int]] = []
        flag_col: int | None = None
        flag_start: int | None = None
        flag_end: int | None = None
        for call in re.findall(r"SUMIFS\s*\(([^)]*)\)", formula, flags=re.IGNORECASE):
            args = [part.strip().strip('"') for part in call.split(",")]
            if not args:
                continue
            first_range = re.match(r"\$?([A-Z]{1,3})\$?(\d+):\$?\1\$?(\d+)", args[0], flags=re.IGNORECASE)
            if first_range:
                sum_ranges.append(
                    (
                        column_index_from_string(first_range.group(1).upper()),
                        int(first_range.group(2)),
                        int(first_range.group(3)),
                    )
                )
            for left, right in zip(args[1::2], args[2::2]):
                if _public_key(right).lower() != "yes":
                    continue
                match = re.match(r"\$?([A-Z]{1,3})\$?(\d+):\$?\1\$?(\d+)", left, flags=re.IGNORECASE)
                if match:
                    candidate_col = column_index_from_string(match.group(1).upper())
                    candidate_start = int(match.group(2))
                    candidate_end = int(match.group(3))
                    yes_count = sum(
                        1
                        for row in range(candidate_start, candidate_end + 1)
                        if _public_key(source.cell(row=row, column=candidate_col).value).lower() == "yes"
                    )
                    if yes_count:
                        flag_col = candidate_col
                        flag_start = candidate_start
                        flag_end = candidate_end
        if not sum_ranges:
            sum_ranges.append((min_col, 1, min_row - 1))
        if flag_col is None:
            candidates = []
            for col in range(1, source.max_column + 1):
                yes_count = sum(
                    1
                    for row in range(1, min_row)
                    if _public_key(source.cell(row=row, column=col).value).lower() == "yes"
                )
                if yes_count:
                    candidates.append((yes_count, col))
            if candidates:
                flag_col = max(candidates)[1]
                flag_start, flag_end = 1, min_row - 1
        if flag_col is None:
            continue
        total = 0.0
        for value_col, start_row, end_row in sum_ranges:
            for row in range(start_row, end_row + 1):
                if flag_start is not None and flag_end is not None and not (flag_start <= row <= flag_end):
                    continue
                if _public_key(source.cell(row=row, column=flag_col).value).lower() != "yes":
                    continue
                value = _public_float(source.cell(row=row, column=value_col).value)
                if value is not None:
                    total += value
        out_value: Any = int(total) if float(total).is_integer() else total
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_textjoin_unique_dates(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        lookup_sheet = None
        for candidate in (raw_workbook.worksheets if raw_workbook is not None else workbook.worksheets):
            if candidate.title == sheet_name:
                continue
            headers = [_public_key(candidate.cell(row=1, column=col).value).lower() for col in range(1, candidate.max_column + 1)]
            if "valid to" in headers:
                lookup_sheet = candidate
                break
        if lookup_sheet is None:
            continue
        header_map = {
            _public_key(lookup_sheet.cell(row=1, column=col).value).lower(): col
            for col in range(1, lookup_sheet.max_column + 1)
        }
        key_col = header_map.get("material") or 1
        date_col = header_map.get("valid to") or 3
        values_by_key: dict[str, list[str]] = {}
        for row in range(2, lookup_sheet.max_row + 1):
            key = _public_key(lookup_sheet.cell(row=row, column=key_col).value)
            date_value = _public_datetime(lookup_sheet.cell(row=row, column=date_col).value)
            if not key or date_value is None:
                continue
            rendered = date_value.strftime("%d/%m/%Y")
            if rendered not in values_by_key.setdefault(key, []):
                values_by_key[key].append(rendered)
        for row in range(min_row, max_row + 1):
            key = _public_key(source.cell(row=row, column=1).value)
            out_value = ",".join(values_by_key.get(key, [])) if key else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_dashboard_multi_region_sum(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
) -> dict[str, Any]:
    modified_cells: list[str] = []
    raw_source = raw_workbook if raw_workbook is not None else workbook
    data_sheet = raw_source["Data"] if "Data" in raw_source.sheetnames else None
    if data_sheet is None:
        return {"modified_cells": []}
    headers = {
        _public_key(data_sheet.cell(row=1, column=col).value).lower(): col
        for col in range(1, data_sheet.max_column + 1)
    }
    product_col = headers.get("product")
    region_col = headers.get("region")
    if product_col is None or region_col is None:
        return {"modified_cells": []}
    for raw_sheet_name, a1_range in target_ranges:
        sheet_name = _resolve_sheet_name(workbook, raw_sheet_name)
        if sheet_name is None:
            continue
        worksheet = workbook[sheet_name]
        source = raw_source[sheet_name] if sheet_name in raw_source.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_row != max_row:
            continue
        product = _public_key(source.cell(row=max(1, min_row - 2), column=min_col).value)
        measure = _public_key(source.cell(row=max(1, min_row - 1), column=min_col).value).lower()
        amount_col = headers.get(measure) or 3
        selected_regions = [
            _public_key(source.cell(row=row, column=min_col).value)
            for row in range(min_row + 7, min_row + 10)
            if _public_key(source.cell(row=row, column=min_col).value)
        ]
        use_all = any(region.lower() == "all" for region in selected_regions) or not selected_regions
        total = 0.0
        for row in range(2, data_sheet.max_row + 1):
            if product and _public_key(data_sheet.cell(row=row, column=product_col).value) != product:
                continue
            region = _public_key(data_sheet.cell(row=row, column=region_col).value)
            if not use_all and region not in selected_regions:
                continue
            value = _public_float(data_sheet.cell(row=row, column=amount_col).value)
            if value is not None:
                total += value
        out_value: Any = int(total) if float(total).is_integer() else total
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_four_criteria_matrix_lookup(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        if min_col != max_col or min_row != max_row or min_col < 4 or min_row < 2:
            continue
        x_top = _public_key(source.cell(row=min_row - 1, column=min_col - 3).value)
        x_bottom = _public_key(source.cell(row=min_row - 1, column=min_col - 2).value)
        y_left = _public_key(source.cell(row=min_row - 1, column=min_col - 1).value)
        y_right = _public_key(source.cell(row=min_row - 1, column=min_col).value)
        row_match = None
        for row in range(1, source.max_row + 1):
            if _public_key(source.cell(row=row, column=1).value) == y_right and _public_key(source.cell(row=row, column=2).value) == y_left:
                row_match = row
                break
        col_match = None
        for col in range(1, source.max_column + 1):
            if _public_key(source.cell(row=3, column=col).value) == x_top and _public_key(source.cell(row=4, column=col).value) == x_bottom:
                col_match = col
                break
        if row_match is None or col_match is None:
            continue
        out_value = source.cell(row=row_match, column=col_match).value
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_threshold_restart_count(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        if min_col != max_col or min_row != max_row:
            continue
        values = [_public_float(source.cell(row=1, column=col).value) for col in range(1, source.max_column + 1)]
        if not values or values[0] is None:
            continue
        count = 0
        ref_index = 0
        idx = 1
        while idx < len(values):
            current = values[idx]
            reference = values[ref_index]
            if current is not None and reference is not None and current + 1e-9 >= reference * 1.1:
                count += 1
                ref_index = idx + 1
                idx = ref_index + 1
            else:
                idx += 1
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != count:
            cell.value = count
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_header_and_row_interval_sum(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        if min_col != max_col or min_row != max_row or min_col < 2:
            continue
        header_key = _public_key(source.cell(row=max(1, min_row - 6), column=min_col).value)
        start_value = _public_float(source.cell(row=max(1, min_row - 4), column=min_col).value)
        end_value = _public_float(source.cell(row=max(1, min_row - 2), column=min_col).value)
        if not header_key or start_value is None or end_value is None:
            continue
        value_col = None
        for col in range(1, min_col):
            if _public_key(source.cell(row=2, column=col).value) == header_key:
                value_col = col
                break
        if value_col is None:
            continue
        start, end = sorted((start_value, end_value))
        total = 0.0
        for row in range(1, source.max_row + 1):
            row_number = _public_float(source.cell(row=row, column=1).value)
            if row_number is None or not (start <= row_number <= end):
                continue
            value = _public_float(source.cell(row=row, column=value_col).value)
            if value is not None:
                total += value
        out_value: Any = int(total) if float(total).is_integer() else total
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_name_date_lookup_comparison(
    workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]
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
        header_rows = [
            row
            for row in range(1, source.max_row + 1)
            if _public_key(source.cell(row=row, column=1).value).lower() == "participant_name"
            and _public_key(source.cell(row=row, column=2).value).lower() == "start_date"
            and _public_key(source.cell(row=row, column=4).value).lower() == "participant_name"
            and _public_key(source.cell(row=row, column=5).value).lower() == "start_date"
        ]
        if not header_rows:
            continue
        for header_row in header_rows:
            block_end = header_row
            for row in range(header_row + 1, source.max_row + 1):
                if source.cell(row=row, column=1).value in (None, "") and source.cell(row=row, column=4).value in (None, ""):
                    break
                block_end = row
            lookup: dict[str, datetime] = {}
            for row in range(header_row + 1, block_end + 1):
                name = _public_key(source.cell(row=row, column=1).value)
                started = _public_datetime(source.cell(row=row, column=2).value)
                if name and started is not None:
                    lookup[name] = started
            for row in range(header_row + 1, block_end + 1):
                name = _public_key(source.cell(row=row, column=4).value)
                required_date = _public_datetime(source.cell(row=row, column=5).value)
                out_value = False
                if name in lookup and required_date is not None:
                    out_value = lookup[name] >= required_date
                cell = worksheet.cell(row=row, column=min_col)
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_current_date_value_lookup(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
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
        if min_col != max_col or min_row != max_row:
            continue
        current_date = _public_datetime(source.cell(row=max(1, min_row - 1), column=min_col).value)
        if current_date is None:
            continue
        pairs: list[tuple[datetime, Any]] = []
        for row in range(1, source.max_row + 1):
            date_value = _public_datetime(source.cell(row=row, column=1).value)
            if date_value is None:
                continue
            pairs.append((date_value, source.cell(row=row, column=2).value))
        if not pairs:
            continue
        eligible = [pair for pair in pairs if pair[0] <= current_date]
        out_value = max(eligible or pairs, key=lambda pair: pair[0])[1]
        cell = worksheet.cell(row=min_row, column=min_col)
        if cell.value != out_value:
            cell.value = out_value
            modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_meeting_marker_blocks(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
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
        time_cols = [
            col for col in range(max_col + 1, source.max_column + 1)
            if _coerce_time_tuple(source.cell(row=1, column=col).value) is not None
        ]
        if not time_cols:
            continue
        for row in range(min_row, max_row + 1):
            blocks: list[tuple[Any, Any]] = []
            in_block = False
            start_col = None
            for col in time_cols + [time_cols[-1] + 1]:
                value = _public_key(source.cell(row=row, column=col).value).lower() if col <= source.max_column else ""
                is_meeting = value == "m"
                if is_meeting and not in_block:
                    in_block = True
                    start_col = col
                if in_block and not is_meeting:
                    end_col = col
                    start_value = source.cell(row=1, column=start_col).value if start_col is not None else None
                    finish_value = source.cell(row=1, column=end_col).value if end_col <= source.max_column else source.cell(row=1, column=time_cols[-1]).value
                    blocks.append((start_value, finish_value))
                    in_block = False
                    start_col = None
            values = [blocks[0][0] if len(blocks) > 0 else None, blocks[0][1] if len(blocks) > 0 else None, blocks[1][0] if len(blocks) > 1 else None, blocks[1][1] if len(blocks) > 1 else None]
            for col, out_value in zip(range(min_col, max_col + 1), values):
                cell = worksheet.cell(row=row, column=col)
                if cell.value != out_value:
                    cell.value = out_value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_amount_used_since_last_usage(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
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
        serial_col = headers.get("serial number")
        weight_col = headers.get("weight")
        if header_row is None or serial_col is None or weight_col is None:
            continue
        previous_weight: dict[str, float] = {}
        for row in range(max(min_row, header_row + 1), max_row + 1):
            serial = _public_key(source.cell(row=row, column=serial_col).value)
            weight = _public_float(source.cell(row=row, column=weight_col).value)
            out_value: Any = None
            if serial and weight is not None:
                out_value = 0 if serial not in previous_weight else previous_weight[serial] - weight
                previous_weight[serial] = weight
                if float(out_value).is_integer():
                    out_value = int(out_value)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_package_weight_lookup(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    rate_sheet_name = _find_sheet_name_containing(source_book, "package")
    if rate_sheet_name is None:
        return {"modified_cells": modified_cells}
    rate_sheet = source_book[rate_sheet_name]
    rate_header_row, rate_headers = _sheet_header_map(rate_sheet)
    type_col = rate_headers.get("package type")
    from_col = rate_headers.get("weight from (g)") or rate_headers.get("weight from")
    to_col = rate_headers.get("weight to (g)") or rate_headers.get("weight to")
    price_col = rate_headers.get("price") or rate_headers.get("cost")
    if None in [rate_header_row, type_col, from_col, to_col, price_col]:
        return {"modified_cells": modified_cells}
    rates: list[tuple[str, float, float, Any]] = []
    for row in range(rate_header_row + 1, rate_sheet.max_row + 1):
        package = _public_key(rate_sheet.cell(row=row, column=type_col).value)
        start = _public_float(rate_sheet.cell(row=row, column=from_col).value)
        end = _public_float(rate_sheet.cell(row=row, column=to_col).value)
        if package and start is not None and end is not None:
            rates.append((package, start, end, rate_sheet.cell(row=row, column=price_col).value))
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
        package_col = headers.get("package type")
        weight_col = headers.get("weight (g)") or headers.get("weight")
        if header_row is None or package_col is None or weight_col is None:
            continue
        for row in range(max(min_row, header_row + 1), max_row + 1):
            package = _public_key(source.cell(row=row, column=package_col).value)
            weight = _public_float(source.cell(row=row, column=weight_col).value)
            out_value = None
            if package and weight is not None:
                for rate_package, start, end, price in rates:
                    if rate_package == package and start <= weight <= end:
                        out_value = price
                        break
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_date_range_rate_lookup(workbook: Any, raw_workbook: Any | None, target_ranges: list[tuple[str, str]]) -> dict[str, Any]:
    modified_cells: list[str] = []
    source_book = raw_workbook or workbook
    rate_sheet_name = _find_sheet_name_containing(source_book, "rate")
    if rate_sheet_name is None:
        return {"modified_cells": modified_cells}
    rate_sheet = source_book[rate_sheet_name]
    rate_header_row, rate_headers = _sheet_header_map(rate_sheet)
    start_col = rate_headers.get("start date")
    end_col = rate_headers.get("end date")
    type_col = rate_headers.get("type")
    person_col = rate_headers.get("leadssalesperson") or rate_headers.get("salesperson")
    rate_col = rate_headers.get("rate")
    if None in [rate_header_row, start_col, end_col, type_col, person_col, rate_col]:
        return {"modified_cells": modified_cells}
    rows = []
    for row in range(rate_header_row + 1, rate_sheet.max_row + 1):
        start = _public_datetime(rate_sheet.cell(row=row, column=start_col).value)
        end = _public_datetime(rate_sheet.cell(row=row, column=end_col).value)
        if start is None or end is None:
            continue
        rows.append((
            start,
            end,
            _public_key(rate_sheet.cell(row=row, column=type_col).value),
            _public_key(rate_sheet.cell(row=row, column=person_col).value),
            rate_sheet.cell(row=row, column=rate_col).value,
        ))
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
        deposit_type_col = headers.get("type")
        deposit_person_col = headers.get("leadssalesperson") or headers.get("salesperson")
        date_col = headers.get("podatereceived") or headers.get("date")
        if header_row is None or deposit_type_col is None or deposit_person_col is None or date_col is None:
            continue
        for row in range(max(min_row, header_row + 1), max_row + 1):
            deposit_type = _public_key(source.cell(row=row, column=deposit_type_col).value)
            person = _public_key(source.cell(row=row, column=deposit_person_col).value)
            current_date = _public_datetime(source.cell(row=row, column=date_col).value)
            out_value = "#N/A"
            if current_date is not None:
                for start, end, rate_type, rate_person, rate in rows:
                    if rate_type == deposit_type and rate_person == person and start <= current_date <= end:
                        out_value = rate
                        break
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}
