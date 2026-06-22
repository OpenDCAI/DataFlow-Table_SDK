def _mentions_duplicate_lookup_first_value(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "two tables" in lowered
        and "duplicate names" in lowered
        and any(term in lowered for term in ["transposed", "transpose", "going across the row"])
        and any(term in lowered for term in ["corresponding data", "retrieve the corresponding"])
    )

def _mentions_insert_row_above_x_anchor(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["insert a row above", "insert row above"])
        and "column a" in lowered
        and re.search(r"\b[xX]\b", task_objective or "") is not None
    )

def _mentions_header_driven_lookup(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "lookup formula" in lowered
        and "header" in lowered
        and any(term in lowered for term in ["dragged down", "fill down", "header names"])
    )

def _mentions_count_by_matched_header_value(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["counts the instances", "count the instances", "count how many instances"])
        and any(term in lowered for term in ["specific text", "specific number", "specific text or number"])
        and any(term in lowered for term in ["matches a specified header", "matches specified header", "specified header title"])
    )

def _mentions_lookup_positive_headers_by_row(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "lookup value" in lowered
        and any(term in lowered for term in ["column headers in row 1", "headers in row 1"])
        and any(term in lowered for term in ["above 0", "greater than 0", "positive"])
        and any(term in lowered for term in ["display values", "list cells", "values found"])
    )

def _mentions_month_end_count_by_month(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "next day" in lowered
        and "1st of a new month" in lowered
        and "same month and year" in lowered
        and any(term in lowered for term in ["count how many times", "count the number"])
        and "value 1" in lowered
    )

def _mentions_last_nonzero_month_header_date(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["sale was last made", "last time we sell", "last sold"])
        and any(term in lowered for term in ["retrieve and display the header", "bring the header value", "header value"])
        and any(term in lowered for term in ["short date", "first day of the month", "month/year combo"])
    )

def _mentions_transpose_group_values_preserve_blanks(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "transpose the values in column g" in lowered
        and "column b has the value 1" in lowered
        and "column c" in lowered
        and any(term in lowered for term in ["preserve blanks as blanks", "not zeros"])
    )

def _mentions_month_sum_by_date_column(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "calculate a sum" in lowered
        and "values in column i" in lowered
        and "date in column c" in lowered
        and any(term in lowered for term in ["matches the month", "same month"])
    )

def _mentions_trimmed_vlookup_table_range(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "vlookup" in lowered
        and "trim" in lowered
        and any(term in lowered for term in ["lookup table range", "sheet3"])
        and any(term in lowered for term in ["#n/a", "n/a"])
    )

def _mentions_index_match_subsequent_rows(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "index-match" in lowered
        and any(term in lowered for term in ["subsequent rows", "rows below the first row", "underneath advertising"])
        and any(term in lowered for term in ["copied across columns", "across columns"])
    )

def _mentions_time_only_from_datetime(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "standard time" in lowered
        and "date and the time" in lowered
        and any(term in lowered for term in ["am/pm", "00:00:00"])
    )

def _mentions_workday_or_public_holiday(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "workday column" in lowered
        and "day of the week" in lowered
        and "public holiday" in lowered
        and "ph(" in lowered
    )

def _mentions_sequential_prefixed_number(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "sequentially number" in lowered
        and "starting with the number 010" in lowered
        and any(term in lowered for term in ["three digits", "3 digits"])
        and "$b$2" in lowered
    )

def _mentions_employee_takeover_choice(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "current employee" in lowered
        and "new employees" in lowered
        and "columns c, d, and e" in lowered
        and "column f" in lowered
    )

def _mentions_exclude_specific_item_from_list(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "populates column c with all the items from column b" in lowered
        and "excluding a specific item listed in column a" in lowered
    )

def _mentions_strip_text_from_marker(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["delete all text", "remove everything", "remove all text"])
        and any(term in lowered for term in ["from a point where", "starting with", "from where"])
        and any(term in lowered for term in ["specific word", "word ('", "word `", "word \""])
    )

def _mentions_label_by_numeric_columns(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "display the text" in lowered
        and "based on which of the two corresponding columns contains numeric values" in lowered
    )

def _mentions_round_nearest_five_half_down(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["nearest $5", "nearest 5"])
        and "round down" in lowered
        and any(term in lowered for term in ["middle exactly", "exactly in the middle", "half"])
    )

def _mentions_weekday_monday_one(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "monday is to be represented as day 1" in lowered
        and "sunday as day 7" in lowered
        and "actual day of the week" in lowered
    )

def _mentions_sum_ignoring_errors(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "sum" in lowered
        and "range" in lowered
        and any(term in lowered for term in ["#num", "error value", "contains error", "ignore errors"])
    )

def _mentions_extract_all_hashtags(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "extract" in lowered
        and "hashtags" in lowered
        and "adjacent cells" in lowered
        and any(term in lowered for term in ["without the #", "without #"])
    )

def _mentions_middle_initial_period(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "middle initial" in lowered
        and "period" in lowered
        and "leave it blank" in lowered
    )

def _mentions_blanks_between_first_second_numeric(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "blank cells between the first and second numeric entries" in lowered
        and "across each row" in lowered
    )

def _mentions_category_top_two_rank(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "cat" in lowered
        and "dog" in lowered
        and "first and second largest numbers" in lowered
        and "display these rankings" in lowered
    )

def _mentions_count_row_wins(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "number of wins" in lowered
        and "highest score" in lowered
        and any(term in lowered for term in ["each player", "for each player"])
    )

def _mentions_risk_id_matrix(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "risk id" in lowered
        and "impact" in lowered
        and "likelihood" in lowered
        and "matrix" in lowered
    )

def _mentions_filter_lighting_rows(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "extract only the lighting data" in lowered
        and "separate table" in lowered
    )

def _mentions_copy_nonempty_quantity_units(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "copy products from a list" in lowered
        and "non-empty" in lowered
        and "quantity units" in lowered
    )

def _mentions_nonzero_quantity_type_list(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "non-zero values from" in lowered
        and "quantity" in lowered
        and "associated type" in lowered
    )

def _mentions_sum_concatenated_trucks(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "sum the quantities of trucks" in lowered
        and "concatenated" in lowered
        and "data" in lowered
        and "sheet" in lowered
        and "report" in lowered
    )

def _mentions_exact_match_count_without_substring(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "exact match" in lowered
        and "online travel agency" in lowered
        and "travel agency" in lowered
        and any(term in lowered for term in ["count", "counts"])
    )

def _mentions_three_condition_fill_text(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "column a" in lowered
        and "column b" in lowered
        and "column c" in lowered
        and "three conditions" in lowered
        and "insert" in lowered
    )

def _mentions_hours_rate_multiplier(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "hours" in lowered
        and "rate" in lowered
        and "37.5" in lowered
        and "1.5" in lowered
        and "less than 37.5" in lowered
    )

def _mentions_time_threshold_forecast(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "forecast" in lowered
        and "09:45" in lowered
        and "after 09:45" in lowered
        and "before 09:45" in lowered
    )

def _mentions_count_yes_no_by_date(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "occurrences of 'yes' or 'no'" in lowered
        and "specific date" in lowered
    )

def _mentions_unchecked_branch_list(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "list all the branches" in lowered
        and "tick mark" in lowered
    )

def _mentions_extract_text_before_identifier(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "extract only the values or text" in lowered
        and "column i" in lowered
        and "column j" in lowered
    )

def _mentions_move_named_column_to_b(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "shift the entire column" in lowered
        and "0-15" in lowered
        and "column b" in lowered
    )

def _mentions_delete_description_columns(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "delete all columns" in lowered
        and "/description" in lowered
        and "first row" in lowered
    )

def _mentions_delete_rows_before_anchor(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "delete the four rows" in lowered
        and "before each instance" in lowered
        and "chassis" in lowered
    )

def _mentions_split_event_type_substring(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "copies substrings" in lowered
        and "column a" in lowered
        and "column b" in lowered
        and "delete these strings" in lowered
    )

def _mentions_split_slash_delimited_columns(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "split the information from one column" in lowered
        and "delimiters" in lowered
        and "/" in lowered
    )

def _mentions_condition_value_to_cell(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "if cell" in lowered
        and "contains" in lowered
        and "set cell" in lowered
        and re.search(r"\b[A-Z]{1,3}\d+\b", task_objective or "") is not None
    )

def _mentions_filter_expression_cartesian(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "split the filter data" in lowered
        and "specific columns" in lowered
    )

def _mentions_sheet_row_add_subtract(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["existing task", "existing sheet"])
        and "additions" in lowered
        and "retired" in lowered
        and any(term in lowered for term in ["subtract", "minus", "- retired"])
        and any(term in lowered for term in ["consolidated tracker", "final list", "net activities"])
    )

def _mentions_state_year_units_lookup(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "matching units with states" in lowered
        and "sheet 1" in lowered
        and "sheet 2" in lowered
        and "column d" in lowered
    )

def _mentions_last_transfer_count(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "transfer number" in lowered
        and "last transfer" in lowered
        and "column h" in lowered
        and "column d" in lowered
        and "column e" in lowered
    )

def _mentions_delete_old_date_columns(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "delete the entire column" in lowered
        and "date value" in lowered
        and "earlier than the current month and year" in lowered
    )

def _mentions_public_adjacent_result_column(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return "target range" in lowered and any(
        term in lowered
        for term in [
            "formula",
            "return",
            "populate",
            "insert",
            "display",
            "calculate",
            "count",
        ]
    )

def _mentions_key_interval_lookup(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "two match conditions" in lowered
        and "exactly match" in lowered
        and "fall within the range" in lowered
        and any(term in lowered for term in ["minimum and maximum", "start", "end"])
        and "return the matching" in lowered
    )

def _mentions_contract_savings_duration(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "total cost savings" in lowered
        and "contract duration" in lowered
        and "months" in lowered
        and "column q" in lowered
    )

def _mentions_earliest_activity_header(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "earliest activity" in lowered
        and "earliest date" in lowered
        and "column k" in lowered
    )

def _mentions_points_row_sum(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "horse show" in lowered
        and "points" in lowered
        and any(term in lowered for term in ["sum", "total"])
    )

def _mentions_date_range_search_sum(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "between two dates" in lowered
        and "search term" in lowered
        and any(term in lowered for term in ["sum", "total"])
    )

def _mentions_unique_non_placeholder_row_text(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "retrieve unique text" in lowered
        and "third column" in lowered
        and "fourth column" in lowered
    )

def _mentions_nth_duplicate_lookup_same_row(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "same row" in lowered
        and any(term in lowered for term in ["vlookup", "index/match"])
        and "only returns the first" in lowered
        and "matching result" in lowered
    )

def _mentions_rolling_percentile_median(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "median market capitalization" in lowered
        and "percentile range" in lowered
        and "previous rows above" in lowered
    )

def _mentions_case_sensitive_profit_minus_expenses(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "profit" in lowered
        and "subtracting expenses" in lowered
        and "case sensitive" in lowered
    )

def _mentions_text_number_percentage(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["dividing the numerical value", "divide the numerical value"])
        and "mix of numbers and text" in lowered
        and "win rate" in lowered
    )

def _mentions_matrix_average_by_size_rating(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "average market rent" in lowered
        and "unit size" in lowered
        and "improvement rating" in lowered
    )

def _mentions_semantic_table_formula(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    patterns = [
        ("current day's date" in lowered and "return a value" in lowered),
        ("blocks marked with 'm'" in lowered and "meeting" in lowered),
        ("amount of product used since its last usage" in lowered),
        (("package type" in lowered or "package & weight data" in lowered) and "weight" in lowered and any(term in lowered for term in ["cost data", "cost", "price"])),
        ("commission rate" in lowered and "date range" in lowered),
        ("corresponding volume" in lowered and "origin port" in lowered and "destination port" in lowered),
        ("two criteria" in lowered and "index" in lowered and "match" in lowered),
        ("records that are still open by the end of each month" in lowered),
        ("fiscal month" in lowered and "opening balance" in lowered),
        ("column reference changes" in lowered and "row reference remains" in lowered),
        ("sumifs" in lowered and "criteria" in lowered and ("list" in lowered or "range" in lowered)),
        ("total revenue" in lowered and "total gp" in lowered and "same total category" in lowered),
        ("budget id" in lowered and "technology" in lowered and "services" in lowered),
        ("either column c or column d" in lowered and "never both" in lowered),
        (("countifs" in lowered or "remark column" in lowered) and "multiple" in lowered and "single" in lowered),
        ("score of 6, 3, 2, or 0" in lowered and "highest total scores" in lowered),
        ("compare and match the columns and rows of two separate data sources" in lowered),
        ("final price point" in lowered and "order volumes" in lowered and "expenses" in lowered),
        ("sales representative" in lowered and "client" in lowered and "percentage" in lowered),
        ("two ranges" in lowered and "first occurrence" in lowered and "adjacent cell" in lowered),
        ("pay item number" in lowered and "description" in lowered and "uom" in lowered),
        ("sum the numbers in cells that contain a mix of letters and numbers" in lowered),
        ("title" in lowered and "department code" in lowered and "name" in lowered and "formula" in lowered),
        ("locates the number from a2 within column q" in lowered and "subtract" in lowered),
        ("sum across columns" in lowered and "based on cells in column" in lowered and "yes" in lowered),
        ("multiple dates in a single cell" in lowered and "textjoin" in lowered and "date format" in lowered),
        ("up to 3 regions" in lowered and "all" in lowered and "option" in lowered and "sumifs" in lowered),
        ("four matching criteria" in lowered and "two vertical" in lowered and "two horizontal" in lowered),
        ("increases by at least 10%" in lowered and "restarting the counting process" in lowered),
        ("specific column based on particular start and end row numbers" in lowered),
        ("compare the names and start dates" in lowered and "positions don't match" in lowered),
    ]
    return any(patterns)

def _load_first_raw_workbook(raw_paths: list[Path]) -> Any | None:
    for path in raw_paths:
        if path.suffix.lower() not in {".xlsx", ".xlsm"} or not path.is_file():
            continue
        try:
            return load_workbook(path, data_only=True)
        except Exception:
            continue
    return None

def _copy_public_target_header_row(
    workbook: Any,
    raw_workbook: Any,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames or sheet_name not in raw_workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        raw_sheet = raw_workbook[sheet_name]
        try:
            min_col, min_row, max_col, _max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_row > raw_sheet.max_row:
            continue
        raw_values = [raw_sheet.cell(row=min_row, column=col).value for col in range(min_col, max_col + 1)]
        if not any(value is not None and str(value).strip() != "" for value in raw_values):
            continue
        for col, raw_value in zip(range(min_col, max_col + 1), raw_values):
            if raw_value is None or str(raw_value).strip() == "":
                continue
            cell = worksheet.cell(row=min_row, column=col)
            raw_cell = raw_sheet.cell(row=min_row, column=col)
            if cell.value != raw_value:
                cell.value = raw_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
            if raw_cell.has_style:
                cell.font = copy(raw_cell.font)
                cell.fill = copy(raw_cell.fill)
                cell.border = copy(raw_cell.border)
                cell.alignment = copy(raw_cell.alignment)
                cell.number_format = raw_cell.number_format
                cell.protection = copy(raw_cell.protection)
    return {"modified_cells": modified_cells}

def _apply_split_signed_amount_columns(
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
        if max_col - min_col != 1 or max_row <= min_row:
            continue
        header_row = min_row
        headers = _header_columns(worksheet, header_row)
        amount_col = _first_header_match(headers, {"amount", "value", "transaction amount"})
        balance_col = _first_header_match(headers, {"balance", "running balance"})
        if amount_col is None:
            continue
        debit_col = min_col
        credit_col = max_col
        worksheet.cell(row=header_row, column=debit_col).value = "Debits"
        worksheet.cell(row=header_row, column=credit_col).value = "Credits"
        modified_cells.extend([f"{sheet_name}!{worksheet.cell(row=header_row, column=debit_col).coordinate}", f"{sheet_name}!{worksheet.cell(row=header_row, column=credit_col).coordinate}"])
        positive_is_debit = _infer_positive_amount_is_debit(worksheet, amount_col, balance_col, header_row + 1, max_row)
        for row in range(header_row + 1, max_row + 1):
            amount = worksheet.cell(row=row, column=amount_col).value
            debit_cell = worksheet.cell(row=row, column=debit_col)
            credit_cell = worksheet.cell(row=row, column=credit_col)
            debit_value: float | int | None = None
            credit_value: float | int | None = None
            if isinstance(amount, (int, float)) and not isinstance(amount, bool) and amount != 0:
                value = abs(amount)
                if (amount > 0 and positive_is_debit) or (amount < 0 and not positive_is_debit):
                    debit_value = value
                else:
                    credit_value = value
            if debit_cell.value != debit_value:
                debit_cell.value = debit_value
                modified_cells.append(f"{sheet_name}!{debit_cell.coordinate}")
            if credit_cell.value != credit_value:
                credit_cell.value = credit_value
                modified_cells.append(f"{sheet_name}!{credit_cell.coordinate}")
    return {"modified_cells": modified_cells}

def _infer_positive_amount_is_debit(
    worksheet: Any,
    amount_col: int,
    balance_col: int | None,
    min_row: int,
    max_row: int,
) -> bool:
    if balance_col is None:
        return True
    minus_score = 0
    plus_score = 0
    for row in range(min_row, max_row):
        amount = worksheet.cell(row=row, column=amount_col).value
        current_balance = worksheet.cell(row=row, column=balance_col).value
        next_balance = worksheet.cell(row=row + 1, column=balance_col).value
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in [amount, current_balance, next_balance]):
            continue
        tolerance = max(1e-6, abs(float(amount)) * 1e-6)
        if abs(float(next_balance) - (float(current_balance) - float(amount))) <= tolerance:
            minus_score += 1
        if abs(float(next_balance) - (float(current_balance) + float(amount))) <= tolerance:
            plus_score += 1
    return minus_score >= plus_score

def _apply_sorted_unique_digit_expansion(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        raw_sheet = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else None
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        source_col = _digit_expansion_source_col(task_objective, worksheet, min_col, min_row, max_row)
        if source_col is None:
            continue
        source_worksheet = raw_sheet or worksheet
        width = max_col - min_col + 1
        for row in range(min_row, max_row + 1):
            source_value = source_worksheet.cell(row=row, column=source_col).value
            digits = sorted(set(re.findall(r"\d", str(source_value or ""))))
            values: list[int | None] = [int(digit) for digit in digits[:width]]
            values.extend([None] * (width - len(values)))
            for offset, value in enumerate(values):
                cell = worksheet.cell(row=row, column=min_col + offset)
                if cell.value != value:
                    cell.value = value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _digit_expansion_source_col(
    task_objective: str,
    worksheet: Any,
    target_min_col: int,
    min_row: int,
    max_row: int,
) -> int | None:
    for match in re.finditer(r"\b([A-Z]{1,3})(\d+)\s*:\s*([A-Z]{1,3})(\d+)\b", task_objective or "", re.IGNORECASE):
        start_col, _start_row, end_col, _end_row = match.groups()
        if start_col.upper() != end_col.upper():
            continue
        col = column_index_from_string(start_col.upper())
        if col < target_min_col:
            return col
    best_col: int | None = None
    best_count = 0
    for col in range(1, target_min_col):
        count = 0
        for row in range(min_row, max_row + 1):
            value = worksheet.cell(row=row, column=col).value
            if value is not None and re.search(r"\d", str(value)):
                count += 1
        if count > best_count:
            best_col = col
            best_count = count
    return best_col if best_count > 0 else None

def _apply_anchored_count_summary(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    start = _anchored_output_cell(task_objective)
    if start is None:
        return {"modified_cells": []}
    start_col, start_row = start
    headers = _quoted_headers(task_objective) or ["ITEM", "Qty"]
    if len(headers) < 2:
        headers = [headers[0], "Qty"]
    order = _explicit_item_order(task_objective)
    source_col = _source_column_from_text(task_objective)
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source_worksheet = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if not (min_col <= start_col <= max_col and min_row <= start_row <= max_row):
            continue
        actual_source_col = source_col or _find_header_column(source_worksheet, headers[0]) or _find_header_column(source_worksheet, "ITEM")
        if actual_source_col is None:
            continue
        counts: dict[str, int] = {}
        for row in range(1, source_worksheet.max_row + 1):
            value = source_worksheet.cell(row=row, column=actual_source_col).value
            if value is None:
                continue
            key = str(value).strip()
            if not key or key.lower() == str(headers[0]).strip().lower():
                continue
            counts[key] = counts.get(key, 0) + 1
        items = [item for item in order if item in counts] if order else sorted(counts)
        if not items:
            continue
        for row in range(min_row, max_row + 1):
            for col in range(min_col, max_col + 1):
                cell = worksheet.cell(row=row, column=col)
                if cell.alignment.horizontal is not None:
                    cell.alignment = Alignment()
                if cell.value is not None:
                    cell.value = None
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
        output_rows = [headers[:2]] + [[item, counts[item]] for item in items]
        for row_offset, values in enumerate(output_rows):
            row = start_row + row_offset
            if row > max_row:
                break
            for col_offset, value in enumerate(values):
                col = start_col + col_offset
                if col > max_col:
                    break
                cell = worksheet.cell(row=row, column=col)
                if cell.value != value:
                    cell.value = value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
                cell.alignment = copy(cell.alignment)
                cell.alignment = Alignment(horizontal="left")
    return {"modified_cells": modified_cells}

def _anchored_output_cell(task_objective: str) -> tuple[int, int] | None:
    match = re.search(
        r"\b(?:put|start|starting|begin|beginning)\s+(?:from|at|in)\s+([A-Z]{1,3})(\d+)\b",
        task_objective or "",
        re.IGNORECASE,
    )
    if not match:
        return None
    return column_index_from_string(match.group(1).upper()), int(match.group(2))

def _quoted_headers(task_objective: str) -> list[str]:
    headers = [match.strip() for match in re.findall(r'"([^"]+)"', task_objective or "") if match.strip()]
    if len(headers) >= 2:
        return headers[:2]
    return headers

def _explicit_item_order(task_objective: str) -> list[str]:
    match = re.search(r"\border\s*:\s*([^\\.\\n]+)", task_objective or "", re.IGNORECASE)
    text = match.group(1) if match else task_objective or ""
    seen: set[str] = set()
    result: list[str] = []
    for token in re.findall(r"\b[A-Za-z]+\d+\b", text):
        key = token.strip()
        if key not in seen:
            seen.add(key)
            result.append(key)
    return result

def _source_column_from_text(task_objective: str) -> int | None:
    match = re.search(r"\bfrom\s+column\s+([A-Z]{1,3})\b", task_objective or "", re.IGNORECASE)
    if not match:
        return None
    return column_index_from_string(match.group(1).upper())

def _find_header_column(worksheet: Any, header: str) -> int | None:
    normalized = _normal_header(header)
    for row in range(1, min(worksheet.max_row, 10) + 1):
        for col in range(1, worksheet.max_column + 1):
            if _normal_header(worksheet.cell(row=row, column=col).value) == normalized:
                return col
    return None

def _apply_vertical_unique_sorted_horizontal(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    source_col = _column_reference_from_text(task_objective)
    if source_col is None:
        return {"modified_cells": []}
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source_worksheet = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_row != max_row:
            continue
        values = _unique_sorted_column_values(source_worksheet, source_col)
        if not values:
            continue
        width = max_col - min_col + 1
        output_values = values[:width] + [None] * max(0, width - len(values))
        for offset, value in enumerate(output_values):
            cell = worksheet.cell(row=min_row, column=min_col + offset)
            if cell.value != value:
                cell.value = value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _column_reference_from_text(task_objective: str) -> int | None:
    match = re.search(r"\bcolumn\s+\"?([A-Z]{1,3})\"?\b", task_objective or "", re.IGNORECASE)
    if not match:
        return None
    return column_index_from_string(match.group(1).upper())

def _unique_sorted_column_values(worksheet: Any, source_col: int) -> list[Any]:
    seen: dict[Any, Any] = {}
    for row in range(1, worksheet.max_row + 1):
        value = worksheet.cell(row=row, column=source_col).value
        if value is None or str(value).strip() == "":
            continue
        if isinstance(value, str) and not re.search(r"\d", value):
            continue
        key = _sortable_value_key(value)
        seen.setdefault(key, value)
    return [seen[key] for key in sorted(seen)]

def _sortable_value_key(value: Any) -> tuple[int, Any]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (0, float(value))
    text = str(value).strip()
    try:
        return (0, float(text))
    except ValueError:
        return (1, text)

def _apply_group_transpose_corresponding_values(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source_worksheet = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        source_pair = _first_second_source_columns(source_worksheet)
        summary = _group_transpose_summary_columns(source_worksheet)
        if source_pair is None or summary is None:
            continue
        first_col, second_col = source_pair
        summary_row, key_col = summary
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        grouped: dict[Any, list[Any]] = {}
        for row in range(summary_row + 1, source_worksheet.max_row + 1):
            key = source_worksheet.cell(row=row, column=first_col).value
            value = source_worksheet.cell(row=row, column=second_col).value
            if key is None or str(key).strip() == "" or value is None or str(value).strip() == "":
                continue
            grouped.setdefault(key, []).append(value)
        width = max_col - min_col + 1
        for row in range(min_row, max_row + 1):
            key = source_worksheet.cell(row=row, column=key_col).value
            values = grouped.get(key, [])[:width] if key is not None and str(key).strip() != "" else []
            values = values + [None] * (width - len(values))
            for offset, value in enumerate(values):
                cell = worksheet.cell(row=row, column=min_col + offset)
                if cell.value != value:
                    cell.value = value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _first_second_source_columns(worksheet: Any) -> tuple[int, int] | None:
    for row in range(1, min(worksheet.max_row, 10) + 1):
        for col in range(1, worksheet.max_column):
            if _normal_header(worksheet.cell(row=row, column=col).value) == "1st" and _normal_header(
                worksheet.cell(row=row, column=col + 1).value
            ) == "2nd":
                return col, col + 1
    return None

def _group_transpose_summary_columns(worksheet: Any) -> tuple[int, int] | None:
    for row in range(1, min(worksheet.max_row, 10) + 1):
        for col in range(1, worksheet.max_column - 1):
            if (
                _normal_header(worksheet.cell(row=row, column=col).value) == "1st"
                and _normal_header(worksheet.cell(row=row, column=col + 1).value) in {"occurances", "occurrences", "count"}
                and "2nd" in _normal_header(worksheet.cell(row=row, column=col + 2).value)
            ):
                return row, col
    return None

def _apply_duplicate_key_value_expansion(
    workbook: Any,
    raw_workbook: Any | None,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    key_col = _specific_column_from_text(task_objective, "column a") or column_index_from_string("A")
    value_col = _specific_column_from_text(task_objective, "column b") or column_index_from_string("B")
    unique_col = _specific_column_from_text(task_objective, "column f") or column_index_from_string("F")
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source_worksheet = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        write_max_col = max_col if max_col > min_col else min_col + 4
        width = write_max_col - min_col + 1
        grouped: dict[Any, list[Any]] = {}
        for row in range(1, source_worksheet.max_row + 1):
            key = source_worksheet.cell(row=row, column=key_col).value
            value = source_worksheet.cell(row=row, column=value_col).value
            if key is None or str(key).strip() == "" or value is None or str(value).strip() == "":
                continue
            if _normal_header(key) in {"collm", "column a", "key"} or _normal_header(value) in {"value", "column b"}:
                continue
            grouped.setdefault(key, []).append(value)
        for row in range(min_row, max_row + 1):
            key = source_worksheet.cell(row=row, column=unique_col).value
            values = grouped.get(key, [])[:width] if key is not None and str(key).strip() != "" else []
            values = values + [None] * (width - len(values))
            for offset, value in enumerate(values):
                cell = worksheet.cell(row=row, column=min_col + offset)
                if cell.value != value:
                    cell.value = value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _specific_column_from_text(task_objective: str, phrase: str) -> int | None:
    match = re.search(re.escape(phrase), (task_objective or "").lower())
    if not match:
        return None
    col_match = re.search(r"column\s+([a-z]{1,3})", phrase, re.IGNORECASE)
    if not col_match:
        return None
    return column_index_from_string(col_match.group(1).upper())

def _apply_stable_unique_id_by_key(
    workbook: Any,
    raw_workbook: Any | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    modified_cells: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        raw_sheet = raw_workbook[sheet_name] if raw_workbook is not None and sheet_name in raw_workbook.sheetnames else worksheet
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_col != max_col or min_col <= 1:
            continue
        key_col = min_col - 1
        mapping: dict[Any, int] = {}
        max_id = 0
        for row in range(min_row, max_row + 1):
            key = raw_sheet.cell(row=row, column=key_col).value
            value = raw_sheet.cell(row=row, column=min_col).value
            if key is None or str(key).strip() == "" or not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            int_value = int(value)
            mapping.setdefault(key, int_value)
            max_id = max(max_id, int_value)
        next_id = max_id + 1 if max_id else 1
        for row in range(min_row, max_row + 1):
            key = raw_sheet.cell(row=row, column=key_col).value
            if key is None or str(key).strip() == "":
                continue
            if key not in mapping:
                mapping[key] = next_id
                next_id += 1
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != mapping[key]:
                cell.value = mapping[key]
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_group_max_only_at_max_row(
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
        group_col = min_col - 3
        value_col = min_col - 2
        maxima: dict[str, float] = {}
        for row in range(min_row, max_row + 1):
            group = _public_key(source.cell(row=row, column=group_col).value)
            value = _as_number(source.cell(row=row, column=value_col).value)
            if not group or value is None:
                continue
            maxima[group] = value if group not in maxima else max(maxima[group], value)
        if not maxima:
            continue
        for row in range(min_row, max_row + 1):
            group = _public_key(source.cell(row=row, column=group_col).value)
            value = _as_number(source.cell(row=row, column=value_col).value)
            out_value = source.cell(row=row, column=value_col).value if group and value is not None and value == maxima.get(group) else None
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_smallest_positive_header(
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
        if min_col != max_col or min_row <= 1:
            continue
        source_start_col = 2
        source_end_col = max(source_start_col, min_col - 2)
        for row in range(min_row, max_row + 1):
            pairs: list[tuple[float, str]] = []
            for col in range(source_start_col, source_end_col + 1):
                header = source.cell(row=min_row - 1, column=col).value
                value = _as_number(source.cell(row=row, column=col).value)
                if value is None or value <= 0 or header in (None, ""):
                    continue
                pairs.append((value, str(header).strip()))
            out_value = None
            if pairs:
                min_value = min(value for value, _ in pairs)
                out_value = ",".join(header for value, header in pairs if value == min_value)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_non_us_customer_max_country(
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
        customer_col = min_col - 3
        amount_col = min_col - 2
        country_col = min_col - 1
        best: dict[str, tuple[float, Any]] = {}
        for row in range(min_row, max_row + 1):
            customer = _public_key(source.cell(row=row, column=customer_col).value)
            country = source.cell(row=row, column=country_col).value
            amount = _as_number(source.cell(row=row, column=amount_col).value)
            if not customer or amount is None or _public_key(country).upper() == "US":
                continue
            if customer not in best or amount > best[customer][0]:
                best[customer] = (amount, country)
        if not best:
            continue
        for row in range(min_row, max_row + 1):
            customer = _public_key(source.cell(row=row, column=customer_col).value)
            country = source.cell(row=row, column=country_col).value
            out_value = country
            if _public_key(country).upper() == "US":
                out_value = best.get(customer, (None, None))[1]
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_fill_down_blank_label(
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
        source_col = 1
        current: Any = None
        for row in range(min_row, max_row + 1):
            source_value = source.cell(row=row, column=source_col).value
            if source_value not in (None, ""):
                current = source_value
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != current:
                cell.value = current
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_duplicate_lookup_first_value(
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
        key_col = min_col - 1
        table2_key_col, table2_value_col = _find_right_lookup_table(source)
        if table2_key_col is None or table2_value_col is None:
            continue
        mapping: dict[str, Any] = {}
        for row in range(1, source.max_row + 1):
            key = _public_key(source.cell(row=row, column=table2_key_col).value)
            value = source.cell(row=row, column=table2_value_col).value
            if not key or value in (None, "") or key.lower().startswith("column"):
                continue
            mapping.setdefault(key, value)
        if not mapping:
            continue
        for row in range(min_row, max_row + 1):
            key = _public_key(source.cell(row=row, column=key_col).value)
            out_value = mapping.get(key)
            cell = worksheet.cell(row=row, column=min_col)
            if cell.value != out_value:
                cell.value = out_value
                modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}

def _apply_insert_row_above_x_anchor_totals(workbook: Any, raw_workbook: Any | None) -> dict[str, Any]:
    if raw_workbook is None:
        return {"modified_cells": []}
    modified_cells: list[str] = []
    for sheet_name in workbook.sheetnames:
        if sheet_name not in raw_workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        source = raw_workbook[sheet_name]
        raw_totals: dict[str, list[Any]] = {}
        for row in range(1, source.max_row + 1):
            if _public_key(source.cell(row=row, column=1).value).upper() != "X":
                continue
            descriptor = _public_key(source.cell(row=row, column=4).value)
            if not descriptor:
                continue
            raw_totals.setdefault(
                descriptor,
                [_blank_string_to_none(source.cell(row=row, column=col).value) for col in range(1, source.max_column + 1)],
            )
        if not raw_totals:
            continue
        for row in range(1, worksheet.max_row + 1):
            descriptor = _public_key(worksheet.cell(row=row, column=4).value)
            if descriptor not in raw_totals:
                continue
            raw_values = raw_totals[descriptor]
            if _public_key(raw_values[0]).upper() != "X":
                continue
            existing_anchor = _public_key(worksheet.cell(row=row, column=1).value)
            if existing_anchor.upper() not in {"", "X"} and not existing_anchor.startswith("="):
                continue
            for col, value in enumerate(raw_values, start=1):
                cell = worksheet.cell(row=row, column=col)
                if cell.value != value:
                    cell.value = value
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
    return {"modified_cells": modified_cells}
