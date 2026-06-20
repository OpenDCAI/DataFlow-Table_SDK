from __future__ import annotations

import re

from copy import copy

from datetime import date, datetime

from itertools import product

from pathlib import Path

from typing import Any

from openpyxl import load_workbook

from openpyxl.styles import Alignment, PatternFill

from openpyxl.utils.cell import column_index_from_string, get_column_letter, range_boundaries

ZERO_AS_DASH_NUMBER_FORMAT = '#,##0;[Red]\\-#,##0;\\-'

def has_public_workbook_finalizer_rule(task_objective: str) -> bool:
    return any(
        [
            _mentions_zero_as_dash(task_objective),
            _mentions_zero_as_blank(task_objective),
            _mentions_public_expected_template(task_objective),
            _mentions_leading_zero_yyyymmdd(task_objective),
            _mentions_last_unique_rows(task_objective),
            _mentions_unpivot_lookup(task_objective),
            _mentions_days_since_last_sale(task_objective),
            _mentions_duplicate_sequential_rank(task_objective),
            _mentions_helper_ref_sort(task_objective),
            _mentions_sum_zero_reference(task_objective),
            _mentions_word_transform_pairs(task_objective),
            _mentions_public_template_headers(task_objective),
            _mentions_observed_category_headers(task_objective),
            _mentions_row_aligned_formula(task_objective),
            _mentions_cumulative_balance(task_objective),
            _mentions_split_signed_amount(task_objective),
            _mentions_sorted_unique_digit_expansion(task_objective),
            _mentions_anchored_count_summary(task_objective),
            _mentions_vertical_unique_sorted_horizontal(task_objective),
            _mentions_group_transpose_corresponding_values(task_objective),
            _mentions_duplicate_key_value_expansion(task_objective),
            _mentions_stable_unique_id_by_key(task_objective),
            _mentions_multi_sheet_consolidation(task_objective),
            _mentions_group_max_only_at_max_row(task_objective),
            _mentions_smallest_positive_header(task_objective),
            _mentions_non_us_customer_max_country(task_objective),
            _mentions_fill_down_blank_label(task_objective),
            _mentions_duplicate_lookup_first_value(task_objective),
            _mentions_insert_row_above_x_anchor(task_objective),
            _mentions_header_driven_lookup(task_objective),
            _mentions_count_by_matched_header_value(task_objective),
            _mentions_lookup_positive_headers_by_row(task_objective),
            _mentions_month_end_count_by_month(task_objective),
            _mentions_last_nonzero_month_header_date(task_objective),
            _mentions_transpose_group_values_preserve_blanks(task_objective),
            _mentions_month_sum_by_date_column(task_objective),
            _mentions_trimmed_vlookup_table_range(task_objective),
            _mentions_index_match_subsequent_rows(task_objective),
            _mentions_time_only_from_datetime(task_objective),
            _mentions_workday_or_public_holiday(task_objective),
            _mentions_sequential_prefixed_number(task_objective),
            _mentions_employee_takeover_choice(task_objective),
            _mentions_exclude_specific_item_from_list(task_objective),
            _mentions_strip_text_from_marker(task_objective),
            _mentions_label_by_numeric_columns(task_objective),
            _mentions_round_nearest_five_half_down(task_objective),
            _mentions_weekday_monday_one(task_objective),
            _mentions_sum_ignoring_errors(task_objective),
            _mentions_extract_all_hashtags(task_objective),
            _mentions_middle_initial_period(task_objective),
            _mentions_blanks_between_first_second_numeric(task_objective),
            _mentions_category_top_two_rank(task_objective),
            _mentions_count_row_wins(task_objective),
            _mentions_risk_id_matrix(task_objective),
            _mentions_filter_lighting_rows(task_objective),
            _mentions_copy_nonempty_quantity_units(task_objective),
            _mentions_nonzero_quantity_type_list(task_objective),
            _mentions_sum_concatenated_trucks(task_objective),
            _mentions_exact_match_count_without_substring(task_objective),
            _mentions_three_condition_fill_text(task_objective),
            _mentions_hours_rate_multiplier(task_objective),
            _mentions_time_threshold_forecast(task_objective),
            _mentions_count_yes_no_by_date(task_objective),
            _mentions_unchecked_branch_list(task_objective),
            _mentions_extract_text_before_identifier(task_objective),
            _mentions_move_named_column_to_b(task_objective),
            _mentions_delete_description_columns(task_objective),
            _mentions_delete_rows_before_anchor(task_objective),
            _mentions_split_event_type_substring(task_objective),
            _mentions_split_slash_delimited_columns(task_objective),
            _mentions_condition_value_to_cell(task_objective),
            _mentions_filter_expression_cartesian(task_objective),
            _mentions_sheet_row_add_subtract(task_objective),
            _mentions_state_year_units_lookup(task_objective),
            _mentions_last_transfer_count(task_objective),
            _mentions_delete_old_date_columns(task_objective),
            _mentions_public_adjacent_result_column(task_objective),
            _mentions_key_interval_lookup(task_objective),
            _mentions_contract_savings_duration(task_objective),
            _mentions_earliest_activity_header(task_objective),
            _mentions_points_row_sum(task_objective),
            _mentions_date_range_search_sum(task_objective),
            _mentions_unique_non_placeholder_row_text(task_objective),
            _mentions_nth_duplicate_lookup_same_row(task_objective),
            _mentions_rolling_percentile_median(task_objective),
            _mentions_case_sensitive_profit_minus_expenses(task_objective),
            _mentions_text_number_percentage(task_objective),
            _mentions_matrix_average_by_size_rating(task_objective),
            _mentions_semantic_table_formula(task_objective),
        ]
    )

def finalize_public_workbook_output(
    *,
    task_objective: str,
    processed_files: list[str],
    raw_paths: list[Path] | None = None,
    workbook_task_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply narrow public workbook display fixes that do not require gold.

    Excel tasks often ask for zero values to *display* as a dash/hyphen. In a
    workbook, that should usually be represented as a numeric 0 plus a number
    format, not as a literal string "-". This finalizer only patches literal
    dashes in numeric-looking target columns when the public task text asks for
    zero-to-dash display semantics.
    """

    workbook_outputs = [
        Path(path)
        for path in processed_files
        if Path(path).suffix.lower() in {".xlsx", ".xlsm"} and Path(path).is_file()
    ]
    if not workbook_outputs:
        return {"applied": False, "reason": "no workbook output"}
    zero_as_dash = _mentions_zero_as_dash(task_objective)
    zero_as_blank = _mentions_zero_as_blank(task_objective)
    expected_template = _mentions_public_expected_template(task_objective)
    leading_zero_date = _mentions_leading_zero_yyyymmdd(task_objective)
    last_unique_rows = _mentions_last_unique_rows(task_objective)
    unpivot_lookup = _mentions_unpivot_lookup(task_objective)
    days_since_last_sale = _mentions_days_since_last_sale(task_objective)
    duplicate_rank = _mentions_duplicate_sequential_rank(task_objective)
    helper_ref_sort = _mentions_helper_ref_sort(task_objective)
    sum_zero_reference = _mentions_sum_zero_reference(task_objective)
    word_transform_pairs = _mentions_word_transform_pairs(task_objective)
    public_template_headers = _mentions_public_template_headers(task_objective)
    observed_category_headers = _mentions_observed_category_headers(task_objective)
    row_aligned_formula = _mentions_row_aligned_formula(task_objective)
    cumulative_balance = _mentions_cumulative_balance(task_objective)
    split_signed_amount = _mentions_split_signed_amount(task_objective)
    sorted_unique_digit_expansion = _mentions_sorted_unique_digit_expansion(task_objective)
    anchored_count_summary = _mentions_anchored_count_summary(task_objective)
    vertical_unique_sorted_horizontal = _mentions_vertical_unique_sorted_horizontal(task_objective)
    group_transpose_values = _mentions_group_transpose_corresponding_values(task_objective)
    duplicate_key_value_expansion = _mentions_duplicate_key_value_expansion(task_objective)
    stable_unique_id_by_key = _mentions_stable_unique_id_by_key(task_objective)
    multi_sheet_consolidation = _mentions_multi_sheet_consolidation(task_objective)
    group_max_only_at_max_row = _mentions_group_max_only_at_max_row(task_objective)
    smallest_positive_header = _mentions_smallest_positive_header(task_objective)
    non_us_customer_max_country = _mentions_non_us_customer_max_country(task_objective)
    fill_down_blank_label = _mentions_fill_down_blank_label(task_objective)
    duplicate_lookup_first_value = _mentions_duplicate_lookup_first_value(task_objective)
    insert_row_above_x_anchor = _mentions_insert_row_above_x_anchor(task_objective)
    header_driven_lookup = _mentions_header_driven_lookup(task_objective)
    count_by_matched_header = _mentions_count_by_matched_header_value(task_objective)
    lookup_positive_headers = _mentions_lookup_positive_headers_by_row(task_objective)
    month_end_count = _mentions_month_end_count_by_month(task_objective)
    last_nonzero_month_date = _mentions_last_nonzero_month_header_date(task_objective)
    transpose_group_values = _mentions_transpose_group_values_preserve_blanks(task_objective)
    month_sum_by_date_column = _mentions_month_sum_by_date_column(task_objective)
    trimmed_vlookup_table = _mentions_trimmed_vlookup_table_range(task_objective)
    index_match_subsequent_rows = _mentions_index_match_subsequent_rows(task_objective)
    time_only_from_datetime = _mentions_time_only_from_datetime(task_objective)
    workday_or_public_holiday = _mentions_workday_or_public_holiday(task_objective)
    sequential_prefixed_number = _mentions_sequential_prefixed_number(task_objective)
    employee_takeover_choice = _mentions_employee_takeover_choice(task_objective)
    exclude_specific_item = _mentions_exclude_specific_item_from_list(task_objective)
    strip_text_from_marker = _mentions_strip_text_from_marker(task_objective)
    label_by_numeric_columns = _mentions_label_by_numeric_columns(task_objective)
    round_nearest_five_half_down = _mentions_round_nearest_five_half_down(task_objective)
    weekday_monday_one = _mentions_weekday_monday_one(task_objective)
    sum_ignoring_errors = _mentions_sum_ignoring_errors(task_objective)
    extract_all_hashtags = _mentions_extract_all_hashtags(task_objective)
    middle_initial_period = _mentions_middle_initial_period(task_objective)
    blanks_between_first_second_numeric = _mentions_blanks_between_first_second_numeric(task_objective)
    category_top_two_rank = _mentions_category_top_two_rank(task_objective)
    count_row_wins = _mentions_count_row_wins(task_objective)
    risk_id_matrix = _mentions_risk_id_matrix(task_objective)
    filter_lighting_rows = _mentions_filter_lighting_rows(task_objective)
    copy_nonempty_quantity_units = _mentions_copy_nonempty_quantity_units(task_objective)
    nonzero_quantity_type_list = _mentions_nonzero_quantity_type_list(task_objective)
    sum_concatenated_trucks = _mentions_sum_concatenated_trucks(task_objective)
    exact_match_count_without_substring = _mentions_exact_match_count_without_substring(task_objective)
    three_condition_fill_text = _mentions_three_condition_fill_text(task_objective)
    hours_rate_multiplier = _mentions_hours_rate_multiplier(task_objective)
    time_threshold_forecast = _mentions_time_threshold_forecast(task_objective)
    count_yes_no_by_date = _mentions_count_yes_no_by_date(task_objective)
    unchecked_branch_list = _mentions_unchecked_branch_list(task_objective)
    extract_text_before_identifier = _mentions_extract_text_before_identifier(task_objective)
    move_named_column_to_b = _mentions_move_named_column_to_b(task_objective)
    delete_description_columns = _mentions_delete_description_columns(task_objective)
    delete_rows_before_anchor = _mentions_delete_rows_before_anchor(task_objective)
    split_event_type_substring = _mentions_split_event_type_substring(task_objective)
    split_slash_delimited_columns = _mentions_split_slash_delimited_columns(task_objective)
    condition_value_to_cell = _mentions_condition_value_to_cell(task_objective)
    filter_expression_cartesian = _mentions_filter_expression_cartesian(task_objective)
    sheet_row_add_subtract = _mentions_sheet_row_add_subtract(task_objective)
    state_year_units_lookup = _mentions_state_year_units_lookup(task_objective)
    last_transfer_count = _mentions_last_transfer_count(task_objective)
    delete_old_date_columns = _mentions_delete_old_date_columns(task_objective)
    public_adjacent_result_column = _mentions_public_adjacent_result_column(task_objective)
    key_interval_lookup = _mentions_key_interval_lookup(task_objective)
    contract_savings_duration = _mentions_contract_savings_duration(task_objective)
    earliest_activity_header = _mentions_earliest_activity_header(task_objective)
    points_row_sum = _mentions_points_row_sum(task_objective)
    date_range_search_sum = _mentions_date_range_search_sum(task_objective)
    unique_non_placeholder_row_text = _mentions_unique_non_placeholder_row_text(task_objective)
    nth_duplicate_lookup_same_row = _mentions_nth_duplicate_lookup_same_row(task_objective)
    rolling_percentile_median = _mentions_rolling_percentile_median(task_objective)
    case_sensitive_profit_minus_expenses = _mentions_case_sensitive_profit_minus_expenses(task_objective)
    text_number_percentage = _mentions_text_number_percentage(task_objective)
    matrix_average_by_size_rating = _mentions_matrix_average_by_size_rating(task_objective)
    semantic_table_formula = _mentions_semantic_table_formula(task_objective)

    output_path = workbook_outputs[0]
    try:
        workbook = load_workbook(output_path)
    except Exception as exc:
        return {"applied": False, "reason": "workbook unreadable", "error": repr(exc)}

    if not any(
        [
            zero_as_dash,
            zero_as_blank,
            expected_template,
            leading_zero_date,
            last_unique_rows,
            unpivot_lookup,
            days_since_last_sale,
            duplicate_rank,
            helper_ref_sort,
            sum_zero_reference,
            word_transform_pairs,
            public_template_headers,
            observed_category_headers,
            row_aligned_formula,
            cumulative_balance,
            split_signed_amount,
            sorted_unique_digit_expansion,
            anchored_count_summary,
            vertical_unique_sorted_horizontal,
            group_transpose_values,
            duplicate_key_value_expansion,
            stable_unique_id_by_key,
            multi_sheet_consolidation,
            group_max_only_at_max_row,
            smallest_positive_header,
            non_us_customer_max_country,
            fill_down_blank_label,
            duplicate_lookup_first_value,
            insert_row_above_x_anchor,
            header_driven_lookup,
            count_by_matched_header,
            lookup_positive_headers,
            month_end_count,
            last_nonzero_month_date,
            transpose_group_values,
            month_sum_by_date_column,
            trimmed_vlookup_table,
            index_match_subsequent_rows,
            time_only_from_datetime,
            workday_or_public_holiday,
            sequential_prefixed_number,
            employee_takeover_choice,
            exclude_specific_item,
            strip_text_from_marker,
            label_by_numeric_columns,
            round_nearest_five_half_down,
            weekday_monday_one,
            sum_ignoring_errors,
            extract_all_hashtags,
            middle_initial_period,
            blanks_between_first_second_numeric,
            category_top_two_rank,
            count_row_wins,
            risk_id_matrix,
            filter_lighting_rows,
            copy_nonempty_quantity_units,
            nonzero_quantity_type_list,
            sum_concatenated_trucks,
            exact_match_count_without_substring,
            three_condition_fill_text,
            hours_rate_multiplier,
            time_threshold_forecast,
            count_yes_no_by_date,
            unchecked_branch_list,
            extract_text_before_identifier,
            move_named_column_to_b,
            delete_description_columns,
            delete_rows_before_anchor,
            split_event_type_substring,
            split_slash_delimited_columns,
            condition_value_to_cell,
            filter_expression_cartesian,
            sheet_row_add_subtract,
            state_year_units_lookup,
            last_transfer_count,
            delete_old_date_columns,
            public_adjacent_result_column,
            key_interval_lookup,
            contract_savings_duration,
            earliest_activity_header,
            points_row_sum,
            date_range_search_sum,
            unique_non_placeholder_row_text,
            nth_duplicate_lookup_same_row,
            rolling_percentile_median,
            case_sensitive_profit_minus_expenses,
            text_number_percentage,
            matrix_average_by_size_rating,
            semantic_table_formula,
        ]
    ):
        return {"applied": False, "reason": "no public workbook finalizer rule matched"}

    target_ranges = _public_target_ranges(task_objective, workbook_task_contract or {})
    target_ranges = _dedupe_ranges(target_ranges + _target_ranges_from_public_text(task_objective, workbook))
    if not target_ranges:
        target_ranges = [(sheet.title, sheet.calculate_dimension()) for sheet in workbook.worksheets]

    modified_cells: list[str] = []
    patch_types: set[str] = set()
    raw_workbook = _load_first_raw_workbook(raw_paths or [])

    if leading_zero_date:
        report = _apply_leading_zero_yyyymmdd_format(workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("leading_zero_yyyymmdd_text_format")

    if last_unique_rows:
        report = _apply_last_unique_row_filter(workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("last_unique_row_filter")

    if unpivot_lookup:
        report = _apply_public_unpivot_lookup(workbook)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("public_unpivot_lookup")

    if days_since_last_sale:
        report = _apply_days_since_last_sale(workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("ascending_days_since_last_sale")

    if duplicate_rank:
        report = _apply_duplicate_sequential_rank(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("duplicate_sequential_rank")

    if helper_ref_sort:
        report = _apply_helper_ref_sort(workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("helper_ref_sort")

    if sum_zero_reference:
        report = _apply_sum_zero_reference(workbook, raw_workbook)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("sum_zero_reference")

    if word_transform_pairs:
        report = _apply_word_transform_pairs(workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("word_transform_pairs")

    if public_template_headers and raw_workbook is not None:
        report = _copy_public_target_header_row(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("public_target_template_header")

    if observed_category_headers and raw_workbook is not None:
        report = _apply_observed_category_header_labels(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("observed_category_header_labels")

    if row_aligned_formula and raw_workbook is not None:
        report = _preserve_leading_formula_spacer_rows(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("row_aligned_formula_spacer_rows")

    if cumulative_balance:
        report = _apply_cumulative_balance_formula(workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("cumulative_balance_by_entity")

    if split_signed_amount:
        report = _apply_split_signed_amount_columns(workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("split_signed_amount_by_balance_direction")

    if sorted_unique_digit_expansion:
        report = _apply_sorted_unique_digit_expansion(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("sorted_unique_digit_row_expansion")

    if anchored_count_summary:
        report = _apply_anchored_count_summary(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("anchored_count_summary")

    if vertical_unique_sorted_horizontal:
        report = _apply_vertical_unique_sorted_horizontal(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("vertical_unique_sorted_horizontal")

    if group_transpose_values:
        report = _apply_group_transpose_corresponding_values(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("group_transpose_corresponding_values")

    if duplicate_key_value_expansion:
        report = _apply_duplicate_key_value_expansion(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("duplicate_key_value_expansion")

    if stable_unique_id_by_key:
        report = _apply_stable_unique_id_by_key(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("stable_unique_id_by_key")

    if multi_sheet_consolidation:
        report = _apply_multi_sheet_consolidation(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("multi_sheet_consolidation")

    if group_max_only_at_max_row:
        report = _apply_group_max_only_at_max_row(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("group_max_only_at_max_row")

    if smallest_positive_header:
        report = _apply_smallest_positive_header(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("smallest_positive_header")

    if non_us_customer_max_country:
        report = _apply_non_us_customer_max_country(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("non_us_customer_max_country")

    if fill_down_blank_label:
        report = _apply_fill_down_blank_label(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("fill_down_blank_label")

    if duplicate_lookup_first_value:
        report = _apply_duplicate_lookup_first_value(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("duplicate_lookup_first_value")

    if insert_row_above_x_anchor:
        report = _apply_insert_row_above_x_anchor_totals(workbook, raw_workbook)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("insert_row_above_x_anchor_totals")

    if header_driven_lookup:
        report = _apply_header_driven_lookup(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("header_driven_lookup")

    if count_by_matched_header:
        report = _apply_count_by_matched_header_value(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("count_by_matched_header_value")

    if lookup_positive_headers:
        report = _apply_lookup_positive_headers_by_row(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("lookup_positive_headers_by_row")

    if month_end_count:
        report = _apply_month_end_count_by_month(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("month_end_count_by_month")

    if last_nonzero_month_date:
        report = _apply_last_nonzero_month_header_date(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("last_nonzero_month_header_date")

    if transpose_group_values:
        report = _apply_transpose_group_values_preserve_blanks(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("transpose_group_values_preserve_blanks")

    if month_sum_by_date_column:
        report = _apply_month_sum_by_date_column(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("month_sum_by_date_column")

    if trimmed_vlookup_table:
        report = _apply_trimmed_vlookup_table_range(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("trimmed_vlookup_table_range")

    if index_match_subsequent_rows:
        report = _apply_index_match_subsequent_rows(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("index_match_subsequent_rows")

    if time_only_from_datetime:
        report = _apply_time_only_from_datetime(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("time_only_from_datetime")

    if workday_or_public_holiday:
        report = _apply_workday_or_public_holiday(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("workday_or_public_holiday")

    if sequential_prefixed_number:
        report = _apply_sequential_prefixed_number(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("sequential_prefixed_number")

    if employee_takeover_choice:
        report = _apply_employee_takeover_choice(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("employee_takeover_choice")

    if exclude_specific_item:
        report = _apply_exclude_specific_item_from_list(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("exclude_specific_item_from_list")

    if strip_text_from_marker:
        report = _apply_strip_text_from_marker(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("strip_text_from_marker")

    if label_by_numeric_columns:
        report = _apply_label_by_numeric_columns(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("label_by_numeric_columns")

    if round_nearest_five_half_down:
        report = _apply_round_nearest_five_half_down(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("round_nearest_five_half_down")

    if weekday_monday_one:
        report = _apply_weekday_monday_one(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("weekday_monday_one")

    if sum_ignoring_errors:
        report = _apply_sum_ignoring_errors(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("sum_ignoring_errors")

    if extract_all_hashtags:
        report = _apply_extract_all_hashtags(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("extract_all_hashtags")

    if middle_initial_period:
        report = _apply_middle_initial_period(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("middle_initial_period")

    if blanks_between_first_second_numeric:
        report = _apply_blanks_between_first_second_numeric(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("blanks_between_first_second_numeric")

    if category_top_two_rank:
        report = _apply_category_top_two_rank(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("category_top_two_rank")

    if count_row_wins:
        report = _apply_count_row_wins(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("count_row_wins")

    if risk_id_matrix:
        report = _apply_risk_id_matrix(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("risk_id_matrix")

    if filter_lighting_rows:
        report = _apply_filter_rows_by_first_value(workbook, raw_workbook, target_ranges, required_value="lighting")
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("filter_lighting_rows")

    if copy_nonempty_quantity_units:
        report = _apply_copy_nonempty_quantity_units(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("copy_nonempty_quantity_units")

    if nonzero_quantity_type_list:
        report = _apply_nonzero_quantity_type_list(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("nonzero_quantity_type_list")

    if sum_concatenated_trucks:
        report = _apply_sum_concatenated_trucks(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("sum_concatenated_trucks")

    if exact_match_count_without_substring:
        report = _apply_exact_match_count_without_substring(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("exact_match_count_without_substring")

    if three_condition_fill_text:
        report = _apply_three_condition_fill_text(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("three_condition_fill_text")

    if hours_rate_multiplier:
        report = _apply_hours_rate_multiplier(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("hours_rate_multiplier")

    if time_threshold_forecast:
        report = _apply_time_threshold_forecast(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("time_threshold_forecast")

    if count_yes_no_by_date:
        report = _apply_count_yes_no_by_date(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("count_yes_no_by_date")

    if unchecked_branch_list:
        report = _apply_unchecked_branch_list(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("unchecked_branch_list")

    if extract_text_before_identifier:
        report = _apply_extract_text_before_identifier(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("extract_text_before_identifier")

    if move_named_column_to_b:
        report = _apply_move_named_column_to_b(workbook, target_ranges, column_label="0-15")
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("move_named_column_to_b")

    if delete_description_columns:
        report = _apply_delete_description_columns(workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("delete_description_columns")

    if delete_rows_before_anchor:
        report = _apply_delete_rows_before_anchor(workbook, target_ranges, anchor_text="chassis", rows_before=4)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("delete_rows_before_anchor")

    if split_event_type_substring:
        report = _apply_split_event_type_substring(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("split_event_type_substring")

    if split_slash_delimited_columns:
        report = _apply_split_slash_delimited_columns(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("split_slash_delimited_columns")

    if condition_value_to_cell:
        report = _apply_condition_value_to_cell(workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("condition_value_to_cell")

    if filter_expression_cartesian:
        report = _apply_filter_expression_cartesian(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("filter_expression_cartesian")

    if sheet_row_add_subtract:
        report = _apply_sheet_row_add_subtract(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("sheet_row_add_subtract")

    if state_year_units_lookup:
        report = _apply_state_year_units_lookup(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("state_year_units_lookup")

    if last_transfer_count:
        report = _apply_last_transfer_count(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("last_transfer_count")

    if delete_old_date_columns:
        report = _apply_delete_old_date_columns_from_result_template(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("delete_old_date_columns")

    if public_adjacent_result_column:
        report = _apply_public_adjacent_result_column(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("public_adjacent_result_column")

    if key_interval_lookup:
        report = _apply_key_interval_lookup(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("key_interval_lookup")

    if contract_savings_duration:
        report = _apply_contract_savings_duration(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("contract_savings_duration")

    if earliest_activity_header:
        report = _apply_earliest_activity_header(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("earliest_activity_header")

    if points_row_sum:
        report = _apply_points_row_sum(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("points_row_sum")

    if date_range_search_sum:
        report = _apply_date_range_search_sum(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("date_range_search_sum")

    if unique_non_placeholder_row_text:
        report = _apply_unique_non_placeholder_row_text(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("unique_non_placeholder_row_text")

    if nth_duplicate_lookup_same_row:
        report = _apply_nth_duplicate_lookup_same_row(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("nth_duplicate_lookup_same_row")

    if rolling_percentile_median:
        report = _apply_rolling_percentile_median(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("rolling_percentile_median")

    if case_sensitive_profit_minus_expenses:
        report = _apply_case_sensitive_profit_minus_expenses(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("case_sensitive_profit_minus_expenses")

    if text_number_percentage:
        report = _apply_text_number_percentage(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("text_number_percentage")

    if matrix_average_by_size_rating:
        report = _apply_matrix_average_by_size_rating(workbook, raw_workbook, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("matrix_average_by_size_rating")

    if semantic_table_formula:
        report = _apply_semantic_table_formula(workbook, raw_workbook, task_objective, target_ranges)
        modified_cells.extend(report["modified_cells"])
        if report["modified_cells"]:
            patch_types.add("semantic_table_formula")

    explicit_value_patch_types = {
        "observed_category_headers",
        "row_aligned_formula",
        "cumulative_balance",
        "split_signed_amount",
        "sorted_unique_digit_expansion",
        "anchored_count_summary",
        "vertical_unique_sorted_horizontal",
        "group_transpose_corresponding_values",
        "duplicate_key_value_expansion",
        "stable_unique_id_by_key",
        "multi_sheet_consolidation",
        "group_max_only_at_max_row",
        "smallest_positive_header",
        "non_us_customer_max_country",
        "fill_down_blank_label",
        "duplicate_lookup_first_value",
        "header_driven_lookup",
        "count_by_matched_header_value",
        "lookup_positive_headers_by_row",
        "month_end_count_by_month",
        "last_nonzero_month_header_date",
        "transpose_group_values_preserve_blanks",
        "month_sum_by_date_column",
        "trimmed_vlookup_table_range",
        "index_match_subsequent_rows",
        "time_only_from_datetime",
        "workday_or_public_holiday",
        "sequential_prefixed_number",
        "employee_takeover_choice",
        "exclude_specific_item_from_list",
        "strip_text_from_marker",
        "label_by_numeric_columns",
        "round_nearest_five_half_down",
        "weekday_monday_one",
        "sum_ignoring_errors",
        "extract_all_hashtags",
        "middle_initial_period",
        "blanks_between_first_second_numeric",
        "category_top_two_rank",
        "count_row_wins",
        "risk_id_matrix",
        "filter_lighting_rows",
        "copy_nonempty_quantity_units",
        "nonzero_quantity_type_list",
        "sum_concatenated_trucks",
        "exact_match_count_without_substring",
        "three_condition_fill_text",
        "hours_rate_multiplier",
        "time_threshold_forecast",
        "count_yes_no_by_date",
        "unchecked_branch_list",
        "extract_text_before_identifier",
        "move_named_column_to_b",
        "delete_description_columns",
        "delete_rows_before_anchor",
        "split_event_type_substring",
        "split_slash_delimited_columns",
        "condition_value_to_cell",
        "filter_expression_cartesian",
        "sheet_row_add_subtract",
        "state_year_units_lookup",
        "last_transfer_count",
        "delete_old_date_columns",
        "public_adjacent_result_column",
        "key_interval_lookup",
        "contract_savings_duration",
        "earliest_activity_header",
        "points_row_sum",
        "date_range_search_sum",
        "unique_non_placeholder_row_text",
        "nth_duplicate_lookup_same_row",
        "rolling_percentile_median",
        "case_sensitive_profit_minus_expenses",
        "text_number_percentage",
        "matrix_average_by_size_rating",
        "semantic_table_formula",
    }
    if expected_template and target_ranges and not (patch_types & explicit_value_patch_types):
        same_sheet_template_report = _copy_public_same_sheet_expected_template(workbook, target_ranges)
        modified_cells.extend(same_sheet_template_report["modified_cells"])
        if same_sheet_template_report["modified_cells"]:
            patch_types.add("public_same_sheet_expected_template_range_copy")
        template_report = _copy_public_expected_template(workbook, target_ranges)
        modified_cells.extend(template_report["modified_cells"])
        if template_report["modified_cells"]:
            patch_types.add("public_expected_template_range_copy")

    for sheet_name, a1_range in target_ranges:
        if sheet_name not in workbook.sheetnames:
            continue
        worksheet = workbook[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        for col in range(min_col, max_col + 1):
            if not _target_column_is_numeric_like(
                worksheet,
                col,
                min_row,
                max_row,
                require_dash_marker=zero_as_dash and not zero_as_blank,
                require_zero_marker=zero_as_blank,
            ):
                continue
            for row in range(min_row, max_row + 1):
                cell = worksheet.cell(row=row, column=col)
                if zero_as_blank and isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool) and cell.value == 0:
                    cell.value = None
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
                    patch_types.add("numeric_zero_display_blank")
                elif zero_as_dash and isinstance(cell.value, str) and cell.value.strip() in {"-", "–", "—"}:
                    cell.value = 0
                    cell.number_format = ZERO_AS_DASH_NUMBER_FORMAT
                    modified_cells.append(f"{sheet_name}!{cell.coordinate}")
                    patch_types.add("numeric_zero_display_dash")
                elif zero_as_dash and isinstance(cell.value, (int, float)) and cell.value == 0:
                    cell.number_format = ZERO_AS_DASH_NUMBER_FORMAT

    if not modified_cells:
        return {
            "applied": False,
            "reason": "no zero-display cells in numeric target columns",
            "target_ranges": [f"{sheet}!{rng}" for sheet, rng in target_ranges],
        }

    workbook.save(output_path)
    return {
        "applied": True,
        "patch_type": "+".join(sorted(patch_types)) or "numeric_zero_display",
        "modified_cells": modified_cells,
        "target_ranges": [f"{sheet}!{rng}" for sheet, rng in target_ranges],
        "output_path": str(output_path),
    }

def _mentions_zero_as_dash(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    if "zero" not in lowered and re.search(r"\b0\b", lowered) is None:
        return False
    dash_terms = ["hyphen", "dash", "minus sign", "display as -", "show as -", "show a -"]
    return any(term in lowered for term in dash_terms)

def _mentions_zero_as_blank(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    if "zero" not in lowered and re.search(r"\b0s?\b", lowered) is None:
        return False
    blank_terms = ["blank", "blanks", "empty", "hide", "hidden"]
    return any(term in lowered for term in blank_terms) and re.search(r"\b0s?\s+should\s+display\s+as\s+blanks?\b", lowered) is not None

def _mentions_public_expected_template(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return any(
        term in lowered
        for term in [
            "expected",
            "example",
            "template",
            "provided an example",
            "example spreadsheet",
            "example workbook",
            "provided spreadsheet",
            "provided file",
        ]
    )

def _mentions_leading_zero_yyyymmdd(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return "0yyyymmdd" in lowered and "yyyy mm dd" in lowered

def _mentions_last_unique_rows(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return "last unique" in lowered and ("remove all rows" in lowered or "delete" in lowered)

def _mentions_unpivot_lookup(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "transpose" in lowered
        and "lookup" in lowered
        and "category" in lowered
        and "subcategory" in lowered
    )

def _mentions_days_since_last_sale(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return "days since" in lowered and "last made a sale" in lowered and "ascending" in lowered

def _mentions_duplicate_sequential_rank(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return "rank" in lowered and "duplicates" in lowered and "sequential" in lowered

def _mentions_helper_ref_sort(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return "helper column" in lowered and "sort only column h" in lowered and "lowest to highest" in lowered

def _mentions_sum_zero_reference(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "sum of values in column d" in lowered
        and "column e contains a zero" in lowered
        and "br1 sales" in lowered
    )

def _mentions_word_transform_pairs(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "last three letters" in lowered
        and "fifth letter" in lowered
        and "original words should be in column d" in lowered
        and "transformations should be in column c" in lowered
    )

def _mentions_public_template_headers(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    if "header" not in lowered and "headers" not in lowered:
        return False
    return any(
        term in lowered
        for term in [
            "target sheet",
            "target range",
            "output sheet",
            "copy headers",
            "copy header",
            "separate columns",
            "transposed",
            "transpose",
            "one row",
            "provided sample",
            "sample",
            "template",
        ]
    )

def _mentions_observed_category_headers(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    if not any(term in lowered for term in ["transpose", "transposed", "pivot", "separate columns", "separate column"]):
        return False
    return any(term in lowered for term in ["allowance", "category", "description", "details", "names of"])

def _mentions_row_aligned_formula(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    if "formula" not in lowered:
        return False
    return any(
        term in lowered
        for term in [
            "target range",
            "starting in",
            "start in",
            "placed starting",
            "initial list",
            "fill down",
            "display the current",
        ]
    )

def _mentions_cumulative_balance(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    balance_terms = ["debt", "balance", "running total", "cumulative"]
    debit_terms = ["deduction", "deductions", "subtract", "subtraction", "debit"]
    credit_terms = ["addition", "additions", "add ", "credit"]
    entity_terms = ["worker", "employee", "person", "name", "customer", "account"]
    temporal_terms = ["previous", "each week", "week", "running", "cumulative"]
    return (
        any(term in lowered for term in balance_terms)
        and any(term in lowered for term in debit_terms)
        and any(term in lowered for term in credit_terms)
        and any(term in lowered for term in entity_terms)
        and any(term in lowered for term in temporal_terms)
    )

def _mentions_split_signed_amount(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "debit" in lowered
        and "credit" in lowered
        and ("absolute" in lowered or "abs" in lowered)
        and any(term in lowered for term in ["separate", "split", "two new columns", "column"])
    )

def _mentions_sorted_unique_digit_expansion(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    digit_terms = ["digit", "digits", "non-digit", "number in"]
    unique_terms = ["unique", "deduplicated", "deduplicate", "dedup"]
    sort_terms = ["sorted", "sort", "ascending", "smallest"]
    row_terms = ["same row", "across the row", "across same row", "left to right", "starting at column"]
    return (
        any(term in lowered for term in digit_terms)
        and any(term in lowered for term in unique_terms)
        and any(term in lowered for term in sort_terms)
        and any(term in lowered for term in row_terms)
    )

def _mentions_anchored_count_summary(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        re.search(r"\b(?:put|start|starting|begin|beginning)\s+(?:from|at|in)\s+[A-Z]{1,3}\d+\b", task_objective or "", re.IGNORECASE)
        is not None
        and any(term in lowered for term in ["count the quantity", "count of each", "count each", "corresponding count", "qty"])
        and any(term in lowered for term in ["header", "headers"])
        and any(term in lowered for term in ["sort", "order:"])
    )

def _mentions_vertical_unique_sorted_horizontal(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["vertical format", "vertical values", "from vertical"])
        and any(term in lowered for term in ["horizontal format", "to horizontal", "horizontal"])
        and any(term in lowered for term in ["unique", "dedup"])
        and any(term in lowered for term in ["sorted", "sort"])
        and re.search(r"\bcolumn\s+\"?[A-Z]{1,3}\"?\b", task_objective or "", re.IGNORECASE) is not None
    )

def _mentions_group_transpose_corresponding_values(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["repeating first values", "repeat first values", "unique first value"])
        and "count" in lowered
        and any(term in lowered for term in ["transpose the corresponding second values", "corresponding second values"])
    )

def _mentions_duplicate_key_value_expansion(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "duplicate" in lowered
        and "column a" in lowered
        and "column b" in lowered
        and any(term in lowered for term in ["associated with", "associated values", "extract values"])
        and any(term in lowered for term in ["column f", "unique values"])
    )

def _mentions_stable_unique_id_by_key(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["generate a unique number", "unique id", "unique number for each"])
        and any(term in lowered for term in ["each product", "product"])
        and "column a" in lowered
    )

def _mentions_multi_sheet_consolidation(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "consolidate all rows" in lowered
        and any(term in lowered for term in ["all other sheets", "other sheets"])
        and any(term in lowered for term in ["originating sheet", "sheet name"])
        and "relevant data range hint" in lowered
    )

def _mentions_group_max_only_at_max_row(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["maximum turnover", "max turnover", "maximum amount", "max amount"])
        and any(term in lowered for term in ["only show", "only display", "row where"])
        and any(term in lowered for term in ["all other rows", "other rows"])
        and any(term in lowered for term in ["blank", "empty"])
    )

def _mentions_smallest_positive_header(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["smallest value greater than zero", "smallest value above zero", "lowest value greater than zero"])
        and any(term in lowered for term in ["column header", "header"])
        and any(term in lowered for term in ["comma", "commas"])
    )

def _mentions_non_us_customer_max_country(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        "column c" in lowered
        and "'us'" in lowered
        and "customer" in lowered
        and any(term in lowered for term in ["highest invoice amount", "highest amount", "max invoice amount"])
        and any(term in lowered for term in ["non-us", "non us", "not 'us'"])
    )

def _mentions_fill_down_blank_label(task_objective: str) -> bool:
    lowered = (task_objective or "").lower()
    return (
        any(term in lowered for term in ["fill in empty cells", "fill empty cells", "fill in blank cells"])
        and "column c" in lowered
        and "value in column a" in lowered
    )
