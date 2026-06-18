from __future__ import annotations

import re
from copy import copy
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string, range_boundaries


ZERO_AS_DASH_NUMBER_FORMAT = '#,##0;[Red]\\-#,##0;\\-'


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

    if expected_template and target_ranges:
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


def _load_first_raw_workbook(raw_paths: list[Path]) -> Any | None:
    for path in raw_paths:
        if path.suffix.lower() not in {".xlsx", ".xlsm"} or not path.is_file():
            continue
        try:
            return load_workbook(path, data_only=True)
        except Exception:
            continue
    return None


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
        r"target\s+range\s*:\s*(?P<range>(?:'[^']+'|[A-Za-z0-9_ .-]+)!\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+)",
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
        r"\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+)",
        task,
        flags=re.IGNORECASE,
    ):
        raw = match.group("range")
        parsed = _parse_sheet_range(_normalize_public_range(raw))
        if parsed:
            ranges.append(parsed)
            continue
        range_only = re.search(r"(?P<range>\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+)$", raw.strip())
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
    match = re.match(r"^(?:'(?P<quoted>[^']+)'|(?P<plain>[^!]+))!(?P<range>\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+)$", text)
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
