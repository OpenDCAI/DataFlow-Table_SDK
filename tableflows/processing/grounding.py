from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable


def _compact_columns(columns: Any, limit: int = 120) -> list[dict[str, Any]]:
    if not isinstance(columns, dict):
        return []
    compact: list[dict[str, Any]] = []
    for name, meta in list(columns.items())[:limit]:
        item: dict[str, Any] = {"name": str(name)}
        if isinstance(meta, dict):
            item["dtype"] = meta.get("dtype")
            item["non_null_count"] = meta.get("non_null_count")
            item["null_count"] = meta.get("null_count")
            item["unique_count"] = meta.get("unique_count")
            top_values = meta.get("top_values")
            if isinstance(top_values, dict) and top_values:
                item["top_values"] = dict(list(top_values.items())[:5])
            stats = meta.get("stats")
            if isinstance(stats, dict) and stats:
                item["stats"] = {
                    key: value
                    for key, value in stats.items()
                    if key in {"min", "max", "mean", "std"}
                }
        compact.append(item)
    return compact


def _compact_sheets(sheets: Any, limit: int = 20) -> list[dict[str, Any]]:
    if not isinstance(sheets, list):
        return []
    compact = []
    for sheet in sheets[:limit]:
        if not isinstance(sheet, dict):
            continue
        compact.append(
            {
                "sheet_name": str(sheet.get("sheet_name") or ""),
                "num_rows": sheet.get("num_rows"),
                "num_columns": sheet.get("num_columns"),
                "used_range_hint": sheet.get("used_range_hint", {}),
                "columns": _compact_columns(sheet.get("columns", {}), limit=40),
                "profile_error": sheet.get("error"),
            }
        )
    return compact


def build_workbook_profile(
    *,
    raw_paths: Iterable[str | Path],
    data_profiling: dict[str, Any],
) -> dict[str, Any]:
    tables = []
    profiles = data_profiling if isinstance(data_profiling, dict) else {}
    for index, raw_path in enumerate(raw_paths, start=1):
        path = Path(raw_path)
        profile = profiles.get(path.name) or profiles.get(str(path)) or {}
        table = {
            "input_index": index,
            "filename": path.name,
            "path": str(path),
            "suffix": path.suffix.lower(),
            "num_rows": profile.get("num_rows") if isinstance(profile, dict) else None,
            "num_columns": profile.get("num_columns") if isinstance(profile, dict) else None,
            "columns": _compact_columns(profile.get("columns", {}) if isinstance(profile, dict) else {}),
            "sheets": _compact_sheets(profile.get("workbook_sheets", []) if isinstance(profile, dict) else []),
            "profile_error": profile.get("error") if isinstance(profile, dict) else None,
        }
        tables.append(table)
    return {
        "schema_version": "p1.workbook_profile.v1",
        "input_count": len(tables),
        "tables": tables,
    }


def _mentioned_output_suffix(task: str, raw_paths: Iterable[str | Path]) -> str:
    lower = task.lower()
    for suffix in (".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".json", ".jsonl", ".parquet"):
        if suffix.strip(".") in lower:
            return suffix
    raw_suffixes = [Path(path).suffix.lower() for path in raw_paths]
    if raw_suffixes:
        return raw_suffixes[0]
    return ""


def _mentioned_output_filenames(task: str) -> list[str]:
    outputish = re.compile(
        r"\b(?:output|write|save|export|create|produce)\b",
        flags=re.IGNORECASE,
    )
    filename = re.compile(r"(?<![\w.-])([A-Za-z0-9][A-Za-z0-9_.-]*\.(?:xlsx|xlsm|xls|csv|tsv|jsonl?|parquet))(?![\w-])")
    results: list[str] = []
    for match in filename.finditer(task):
        start = max(0, match.start() - 40)
        end = min(len(task), match.end() + 40)
        context = task[start:end]
        if outputish.search(context):
            value = match.group(1).strip().strip("'\"`")
            if value and value not in results:
                results.append(value)
    return results


def _extract_named_columns(task: str, profile: dict[str, Any]) -> list[str]:
    normalized_task = re.sub(r"[^a-z0-9_]+", " ", task.lower())
    compact_task = re.sub(r"[^a-z0-9]+", "", task.lower())
    mentioned: list[tuple[int, int, str]] = []
    for table in profile.get("tables", []):
        table_index = int(table.get("input_index", 0) or 0)
        for column in table.get("columns", []):
            name = str(column.get("name", ""))
            normalized = re.sub(r"[^a-z0-9_]+", " ", name.lower()).strip()
            compact = re.sub(r"[^a-z0-9]+", "", name.lower())
            spaced = _split_identifier_words(name)
            position = _column_mention_position(
                normalized_task=normalized_task,
                compact_task=compact_task,
                normalized=normalized,
                compact=compact,
                spaced=spaced,
            )
            if position is not None:
                mentioned.append((position, table_index, name))
    seen = set()
    result = []
    for _, _, item in sorted(mentioned, key=lambda record: (record[0], record[1], record[2])):
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _split_identifier_words(value: str) -> str:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(value))
    spaced = re.sub(r"[^a-zA-Z0-9]+", " ", spaced)
    return re.sub(r"\s+", " ", spaced.lower()).strip()


def _column_mention_position(
    *,
    normalized_task: str,
    compact_task: str,
    normalized: str,
    compact: str,
    spaced: str,
) -> int | None:
    positions = []
    for needle, haystack in (
        (normalized, normalized_task),
        (spaced, normalized_task),
        (compact, compact_task),
    ):
        if needle:
            index = haystack.find(needle)
            if index >= 0:
                positions.append(index)
    return min(positions) if positions else None


def _operation_hints(task: str) -> dict[str, bool]:
    lower = task.lower()
    return {
        "join": any(word in lower for word in ("join", "merge", "lookup", "match")),
        "filter": any(word in lower for word in ("filter", "where", "only rows", "remove rows")),
        "sort": any(word in lower for word in ("sort", "order by", "ascending", "descending", "alphabetical")),
        "top_k": bool(re.search(r"\btop\s+\d+\b|\bfirst\s+\d+\b|\blast\s+\d+\b", lower)),
        "groupby": any(word in lower for word in ("group by", "groupby", "aggregate", "sum by", "average by")),
        "deduplicate": any(word in lower for word in ("duplicate", "dedup", "unique rows")),
        "format_conversion": any(word in lower for word in ("convert", "save as", "xlsx", "csv", "tsv", "json")),
        "excel_range_inspection": any(word in lower for word in ("sheet", "worksheet", "cell", "range", "formula", "format", "tab")),
    }


def _excel_range_constraints(task: str, profile: dict[str, Any], operation_hints: dict[str, bool]) -> dict[str, Any]:
    sheet_names = [
        str(sheet.get("sheet_name"))
        for table in profile.get("tables", [])
        for sheet in table.get("sheets", []) or []
        if isinstance(sheet, dict) and sheet.get("sheet_name")
    ]
    lower = task.lower()
    mentioned_sheets = [
        name
        for name in sheet_names
        if name.lower() in lower
    ]
    range_refs = sorted(set(re.findall(r"\b[A-Z]{1,3}\d{1,7}:[A-Z]{1,3}\d{1,7}\b", task)))
    range_endpoints = {
        endpoint
        for range_ref in range_refs
        for endpoint in range_ref.split(":")
    }
    cell_refs = sorted(
        set(re.findall(r"\b[A-Z]{1,3}\d{1,7}\b", task)) - range_endpoints
    )
    public_target = _public_workbook_target_hints(task)
    return {
        "range_inspection_requested": operation_hints.get("excel_range_inspection", False),
        "available_sheet_names": sheet_names,
        "mentioned_sheet_names": mentioned_sheets,
        "public_target_sheets": public_target["target_sheets"],
        "public_target_ranges": public_target["target_ranges"],
        "public_relevant_data_ranges": public_target["relevant_data_ranges"],
        "cell_refs": cell_refs,
        "range_refs": range_refs,
        "formula_inspection_hint": "formula" in lower,
        "formula_preserve_refs": cell_refs
        if "formula" in lower and any(word in lower for word in ("keep", "preserve", "unchanged"))
        else [],
        "format_inspection_hint": "format" in lower or "style" in lower,
    }


def _public_workbook_target_hints(task: str) -> dict[str, list[str]]:
    """Parse public SpreadsheetBench-style target hints from task text."""
    target_sheets: list[str] = []
    target_ranges: list[str] = []
    data_ranges: list[str] = []

    sheet_match = re.search(r"Target sheet:\s*(?P<value>[^\n.]+)", task, flags=re.I)
    if sheet_match:
        target_sheets.extend(
            _clean_hint_token(part)
            for part in re.split(r",|;", sheet_match.group("value"))
            if _clean_hint_token(part)
        )

    for label, target in [
        (r"Target range:", target_ranges),
        (r"Relevant data range hint:", data_ranges),
    ]:
        match = re.search(label + r"\s*(?P<value>[^\n]+)", task, flags=re.I)
        if not match:
            continue
        value = match.group("value").strip().rstrip(".")
        for part in _split_range_hint(value):
            cleaned = _clean_hint_token(part)
            if cleaned:
                target.append(cleaned)

    return {
        "target_sheets": _dedupe_preserve_order(target_sheets),
        "target_ranges": _dedupe_preserve_order(target_ranges),
        "relevant_data_ranges": _dedupe_preserve_order(data_ranges),
    }


def _split_range_hint(value: str) -> list[str]:
    # SpreadsheetBench public hints are sometimes loosely quoted
    # (for example: OUT CAS'!A2:C1529,'OUT CAS'!E2:G586).
    # A permissive split gives the agent stable target anchors without
    # treating this as an exact Excel reference parser.
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def _clean_hint_token(value: str) -> str:
    cleaned = str(value or "").strip().strip(",;").strip()
    if cleaned.startswith("'") and not cleaned.endswith("'") and "!" not in cleaned:
        cleaned = cleaned[1:]
    if cleaned.endswith("'") and not cleaned.startswith("'"):
        cleaned = cleaned[:-1]
    return cleaned.strip()


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _input_row_counts(profile: dict[str, Any]) -> list[int]:
    counts: list[int] = []
    for table in profile.get("tables", []):
        value = table.get("num_rows")
        if isinstance(value, int):
            counts.append(value)
    return counts


def _schema_constraints(task: str, profile: dict[str, Any], mentioned_columns: list[str]) -> dict[str, Any]:
    lower = task.lower()
    first_table = next(iter(profile.get("tables", [])), {})
    first_columns = [column.get("name") for column in first_table.get("columns", []) if column.get("name")]
    exact_projection = any(
        phrase in lower
        for phrase in ("only include", "include only", "keep only", "select only", "columns:")
    )
    return {
        "mentioned_columns_must_exist": bool(mentioned_columns),
        "mentioned_columns": mentioned_columns,
        "exact_projection_requested": exact_projection,
        "exact_projection_columns": mentioned_columns if exact_projection else [],
        "preserve_input_column_order_hint": not exact_projection,
        "primary_input_columns": first_columns,
    }


def _row_constraints(task: str, profile: dict[str, Any], operation_hints: dict[str, bool]) -> dict[str, Any]:
    lower = task.lower()
    counts = _input_row_counts(profile)
    preserve_rows = not any(
        operation_hints.get(name)
        for name in ("filter", "top_k", "groupby", "deduplicate")
    )
    if any(phrase in lower for phrase in ("same number of rows", "preserve rows", "retain all rows", "keep all rows")):
        preserve_rows = True
    if any(phrase in lower for phrase in ("filter", "remove rows", "top ", "group by", "deduplicate")):
        preserve_rows = False
    return {
        "input_row_counts": counts,
        "preserve_primary_input_row_count_hint": bool(counts) and preserve_rows,
        "primary_input_row_count": counts[0] if counts else None,
    }


def _sort_constraints(task: str, mentioned_columns: list[str], operation_hints: dict[str, bool]) -> dict[str, Any]:
    lower = task.lower()
    direction = ""
    if "descending" in lower or "desc" in lower:
        direction = "descending"
    elif "ascending" in lower or "alphabetical" in lower or "asc" in lower:
        direction = "ascending"
    return {
        "sort_requested": operation_hints.get("sort", False),
        "sort_columns_hint": mentioned_columns if operation_hints.get("sort", False) else [],
        "direction_hint": direction,
    }


def _top_k_constraints(task: str, operation_hints: dict[str, bool]) -> dict[str, Any]:
    lower = task.lower()
    match = re.search(r"\b(?:top|first|last)\s+(\d+)\b", lower)
    k_value = int(match.group(1)) if match else None
    mode = ""
    if match:
        mode = lower[match.start(): match.end()].split()[0]
    return {
        "top_k_requested": operation_hints.get("top_k", False),
        "k": k_value,
        "mode": mode,
    }


def _dedup_constraints(
    *,
    mentioned_columns: list[str],
    workbook_profile: dict[str, Any],
    operation_hints: dict[str, bool],
) -> dict[str, Any]:
    if not operation_hints.get("deduplicate"):
        return {"dedup_requested": False}
    first_table = next(iter(workbook_profile.get("tables", [])), {})
    row_count = first_table.get("num_rows")
    key = mentioned_columns[0] if mentioned_columns else ""
    key_unique_count = None
    if key:
        key_meta = _find_column_meta(first_table, key)
        value = key_meta.get("unique_count")
        if isinstance(value, int):
            key_unique_count = value
    return {
        "dedup_requested": True,
        "dedup_key_hints": [key] if key else [],
        "primary_input_row_count": row_count if isinstance(row_count, int) else None,
        "key_unique_count_hint": key_unique_count,
        "row_count_checkable": isinstance(key_unique_count, int),
    }


def _groupby_constraints(
    *,
    mentioned_columns: list[str],
    workbook_profile: dict[str, Any],
    operation_hints: dict[str, bool],
) -> dict[str, Any]:
    if not operation_hints.get("groupby"):
        return {"groupby_requested": False}
    first_table = next(iter(workbook_profile.get("tables", [])), {})
    key = mentioned_columns[0] if mentioned_columns else ""
    key_unique_count = None
    if key:
        key_meta = _find_column_meta(first_table, key)
        value = key_meta.get("unique_count")
        if isinstance(value, int):
            key_unique_count = value
    return {
        "groupby_requested": True,
        "group_key_hints": [key] if key else [],
        "group_count_hint": key_unique_count,
        "row_count_checkable": isinstance(key_unique_count, int),
    }


def _join_constraints(task: str, mentioned_columns: list[str], operation_hints: dict[str, bool]) -> dict[str, Any]:
    lower = task.lower()
    join_type = ""
    if "left join" in lower or "retain all rows from left" in lower or "keep all rows from first" in lower:
        join_type = "left"
    elif "inner join" in lower or "matching rows" in lower:
        join_type = "inner"
    elif "outer join" in lower or "full join" in lower:
        join_type = "outer"
    return {
        "join_requested": operation_hints.get("join", False),
        "join_type_hint": join_type,
        "join_key_hints": mentioned_columns if operation_hints.get("join", False) else [],
    }


def _find_column_meta(table: dict[str, Any], column_name: str) -> dict[str, Any]:
    for column in table.get("columns", []):
        if column.get("name") == column_name:
            return column
    return {}


def _join_cardinality_constraints(
    *,
    join_constraints: dict[str, Any],
    workbook_profile: dict[str, Any],
    operation_hints: dict[str, bool],
) -> dict[str, Any]:
    tables = workbook_profile.get("tables", [])
    if not join_constraints.get("join_requested") or len(tables) < 2:
        return {
            "join_cardinality_checkable": False,
        }
    left = tables[0]
    right = tables[1]
    keys = join_constraints.get("join_key_hints", [])
    key = keys[0] if isinstance(keys, list) and keys else ""
    left_rows = left.get("num_rows")
    right_rows = right.get("num_rows")
    left_key_unique = False
    right_key_unique = False
    if key:
        left_meta = _find_column_meta(left, key)
        right_meta = _find_column_meta(right, key)
        left_key_unique = (
            isinstance(left_rows, int)
            and left_meta.get("unique_count") == left_rows
        )
        right_key_unique = (
            isinstance(right_rows, int)
            and right_meta.get("unique_count") == right_rows
        )
    post_join_row_reduction_allowed = any(
        operation_hints.get(name)
        for name in ("filter", "top_k", "groupby", "deduplicate")
    )
    return {
        "join_cardinality_checkable": isinstance(left_rows, int) and isinstance(right_rows, int),
        "left_row_count": left_rows,
        "right_row_count": right_rows,
        "join_key": key,
        "left_key_unique_hint": left_key_unique,
        "right_key_unique_hint": right_key_unique,
        "post_join_row_reduction_allowed": post_join_row_reduction_allowed,
        "strict_join_row_preservation_allowed": not post_join_row_reduction_allowed,
    }


def build_task_contract(
    *,
    task: str,
    raw_paths: Iterable[str | Path],
    workbook_profile: dict[str, Any],
    score_rule: str = "",
) -> dict[str, Any]:
    raw_path_list = list(raw_paths)
    mentioned_columns = _extract_named_columns(task, workbook_profile)
    operation_hints = _operation_hints(task)
    join_constraints = _join_constraints(task, mentioned_columns, operation_hints)
    return {
        "schema_version": "p1.task_contract.v1",
        "objective": task,
        "score_rule_public_text": score_rule or "",
        "operation_hints": operation_hints,
        "inputs": [
            {
                "input_index": index,
                "filename": Path(path).name,
                "suffix": Path(path).suffix.lower(),
            }
            for index, path in enumerate(raw_path_list, start=1)
        ],
        "mentioned_columns": mentioned_columns,
        "expected_output": {
            "suffix_hint": _mentioned_output_suffix(task, raw_path_list),
            "filename_hints": _mentioned_output_filenames(task),
            "write_under_output_path_dir": True,
            "do_not_modify_inputs": True,
            "preserve_unspecified_columns": True,
        },
        "allowed_mutation": {
            "may_modify_input_files": False,
            "output_must_be_under_output_path_dir": True,
            "may_create_auxiliary_files": False,
        },
        "schema_constraints": _schema_constraints(task, workbook_profile, mentioned_columns),
        "row_constraints": _row_constraints(task, workbook_profile, operation_hints),
        "sort_constraints": _sort_constraints(task, mentioned_columns, operation_hints),
        "top_k_constraints": _top_k_constraints(task, operation_hints),
        "dedup_constraints": _dedup_constraints(
            mentioned_columns=mentioned_columns,
            workbook_profile=workbook_profile,
            operation_hints=operation_hints,
        ),
        "groupby_constraints": _groupby_constraints(
            mentioned_columns=mentioned_columns,
            workbook_profile=workbook_profile,
            operation_hints=operation_hints,
        ),
        "join_constraints": join_constraints,
        "excel_range_constraints": _excel_range_constraints(task, workbook_profile, operation_hints),
        "join_cardinality_constraints": _join_cardinality_constraints(
            join_constraints=join_constraints,
            workbook_profile=workbook_profile,
            operation_hints=operation_hints,
        ),
        "repair_policy": {
            "may_use_public_validation_feedback": True,
            "must_not_use_official_benchmark_score": True,
            "bounded_repair": True,
        },
    }


def build_workbook_task_contract(
    *,
    task: str,
    raw_paths: Iterable[str | Path],
    data_profiling: dict[str, Any],
    score_rule: str = "",
) -> dict[str, Any]:
    raw_path_list = list(raw_paths)
    workbook_profile = build_workbook_profile(
        raw_paths=raw_path_list,
        data_profiling=data_profiling,
    )
    task_contract = build_task_contract(
        task=task,
        raw_paths=raw_path_list,
        workbook_profile=workbook_profile,
        score_rule=score_rule,
    )
    return {
        "schema_version": "p1.workbook_task_contract.v1",
        "workbook_profile": workbook_profile,
        "task_contract": task_contract,
    }
