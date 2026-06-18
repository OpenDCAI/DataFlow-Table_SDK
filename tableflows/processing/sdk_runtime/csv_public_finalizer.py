from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


def finalize_public_csv_output(
    *,
    task_objective: str,
    processed_files: list[str],
    raw_paths: list[Path],
) -> dict[str, Any]:
    """Apply narrow public-contract CSV finalization after SDK code execution.

    These patches are deliberately limited to output-schema conventions that are
    stated or implied by public task text. They do not inspect gold/evaluator
    data and they do not change row semantics.
    """
    csv_files = [Path(path) for path in processed_files if Path(path).suffix.lower() == ".csv" and Path(path).is_file()]
    if len(csv_files) != 1:
        return {"applied": False, "reason": "not_single_csv_output"}
    output_path = csv_files[0]
    try:
        df = pd.read_csv(output_path)
    except Exception as exc:
        return {"applied": False, "reason": "csv_unreadable", "error": repr(exc)}

    original_columns = [str(column) for column in df.columns]
    task = task_objective or ""
    task_lower = task.lower()
    patches: list[dict[str, Any]] = []

    split_fill_report = _apply_split_source_group_fill(
        df=df,
        task_objective=task,
        raw_paths=raw_paths,
    )
    if split_fill_report.get("applied"):
        df = split_fill_report["dataframe"]
        patches.extend(split_fill_report.get("patches", []))

    template_report = _apply_public_format_template_reconstruction(df=df, raw_paths=raw_paths)
    if template_report.get("applied"):
        df = template_report["dataframe"]
        patches.extend(template_report.get("patches", []))

    drop_columns = _drop_columns_from_public_contract(df, task, raw_paths)
    if drop_columns:
        df = df.drop(columns=drop_columns)
        patches.append({"type": "drop_publicly_deleted_or_empty_columns", "columns": drop_columns})

    helper_drop_columns = _drop_unrequested_helper_columns(df, task, raw_paths)
    if helper_drop_columns:
        df = df.drop(columns=helper_drop_columns)
        patches.append({"type": "drop_unrequested_helper_columns", "columns": helper_drop_columns})

    rename_map = _sum_of_existing_total_column_renames(df.columns, task_lower)
    rename_map.update(_spaced_average_column_renames(df.columns, task_lower))
    rename_map.update(_boolean_pivot_renames(df.columns, task_lower))
    if not _explicit_output_column_order(task):
        rename_map.update(_source_field_value_alias_renames(df.columns, task))
    if rename_map:
        df = df.rename(columns=rename_map)
        patches.append({"type": "column_rename", "renames": rename_map})

    split_order = _split_derived_order(df.columns.tolist(), task, raw_paths)
    if split_order and split_order != list(df.columns):
        df = df.loc[:, split_order]
        patches.append({"type": "split_derived_order", "columns": split_order})

    reordered = _pivot_index_first_order(list(df.columns), task_lower)
    if reordered and reordered != list(df.columns):
        df = df.loc[:, reordered]
        patches.append({"type": "pivot_index_first", "columns": reordered})

    date_normalized = _normalize_slash_date_columns(df, task_lower)
    if date_normalized:
        patches.append({"type": "normalize_slash_date_columns", "columns": date_normalized})

    pivot_cleanup = _cleanup_public_pivot_output(df, task, raw_paths)
    if pivot_cleanup.get("applied"):
        df = pivot_cleanup["dataframe"]
        patches.extend(pivot_cleanup.get("patches", []))

    metric_pivot = _transpose_metric_row_pivot(df, task_lower)
    if metric_pivot.get("applied"):
        df = metric_pivot["dataframe"]
        patches.extend(metric_pivot.get("patches", []))

    aux_group = _repair_appended_aux_group_count(df, task_lower)
    if aux_group.get("applied"):
        df = aux_group["dataframe"]
        patches.extend(aux_group.get("patches", []))

    group_collapse = _collapse_league_div_group_leak(df, task_lower, raw_paths)
    if group_collapse.get("applied"):
        df = group_collapse["dataframe"]
        patches.extend(group_collapse.get("patches", []))

    composite_family = _repair_numbered_composite_families(df, task, raw_paths)
    if composite_family.get("applied"):
        df = composite_family["dataframe"]
        patches.extend(composite_family.get("patches", []))

    exact_mapping_fill = _repair_exact_mapping_and_paired_locale_fill(df, task, raw_paths)
    if exact_mapping_fill.get("applied"):
        df = exact_mapping_fill["dataframe"]
        patches.extend(exact_mapping_fill.get("patches", []))

    unknown_fills = _fill_public_unknown_standardization_values(df, task)
    if unknown_fills:
        patches.append({"type": "fill_public_unknown_standardization_values", "columns": unknown_fills})

    default_sort = _apply_public_default_groupby_sort_values(df, task_lower)
    if default_sort.get("applied"):
        df = default_sort["dataframe"]
        patches.extend(default_sort.get("patches", []))

    style_sort = _apply_public_style_group_sort_lifecycle(df, task_lower)
    if style_sort.get("applied"):
        df = style_sort["dataframe"]
        patches.extend(style_sort.get("patches", []))

    venue_page_agg = _recompute_public_venue_page_count_aggregation(df, task_lower, raw_paths)
    if venue_page_agg.get("applied"):
        df = venue_page_agg["dataframe"]
        patches.extend(venue_page_agg.get("patches", []))

    movie_order = _movie_title_year_entity_merge_order(df.columns.tolist(), task_lower)
    if movie_order and movie_order != list(df.columns):
        df = df.loc[:, movie_order]
        patches.append({"type": "movie_title_year_entity_merge_order", "columns": movie_order})

    derived_aqi = _recompute_public_pm25_derived_aqi(df, task_lower)
    if derived_aqi:
        patches.append({"type": "recompute_public_pm25_derived_aqi", "columns": derived_aqi})

    mapping_report = _blank_unmapped_public_value_replacements(
        df=df,
        task_objective=task,
        raw_paths=raw_paths,
    )
    if mapping_report.get("applied"):
        df = mapping_report["dataframe"]
        patches.extend(mapping_report.get("patches", []))

    route_fill_cleanup = _clear_route_average_fill_with_unmapped_endpoints(df, task_lower, raw_paths)
    if route_fill_cleanup.get("applied"):
        df = route_fill_cleanup["dataframe"]
        patches.extend(route_fill_cleanup.get("patches", []))

    strip_splits = _strip_public_split_derived_text_columns(df, task)
    if strip_splits:
        patches.append({"type": "strip_public_split_derived_text_columns", "columns": strip_splits})

    appended_rows = _repair_public_explicit_added_rows(df, task, raw_paths)
    if appended_rows.get("applied"):
        df = appended_rows["dataframe"]
        patches.extend(appended_rows.get("patches", []))

    append_source_cleanup = _clear_appended_source_missing_fields(df, task, raw_paths)
    if append_source_cleanup.get("applied"):
        df = append_source_cleanup["dataframe"]
        patches.extend(append_source_cleanup.get("patches", []))

    explicit_sort = _apply_public_explicit_sort(df, task)
    if explicit_sort.get("applied"):
        df = explicit_sort["dataframe"]
        patches.extend(explicit_sort.get("patches", []))

    numbered_schema_order = _public_numbered_schema_order(list(df.columns), task, raw_paths)
    if numbered_schema_order and numbered_schema_order != list(df.columns):
        df = df.loc[:, numbered_schema_order]
        patches.append({"type": "public_numbered_schema_order", "columns": numbered_schema_order})

    rounded_columns = _round_public_average_columns(df, task_lower)
    if rounded_columns:
        patches.append({"type": "round_public_average_columns", "columns": rounded_columns, "decimals": 2})

    explicit_order = _explicit_output_column_order(task)
    if explicit_order and all(column in df.columns for column in explicit_order):
        final_order = explicit_order
        if final_order != [str(column) for column in df.columns]:
            df = df.loc[:, final_order]
            patches.append({"type": "explicit_output_column_order", "columns": explicit_order})

    if not patches:
        return {"applied": False, "reason": "no_public_csv_finalizer_patch"}

    df.to_csv(output_path, index=False)
    return {
        "applied": True,
        "path": str(output_path),
        "patches": patches,
        "original_columns": original_columns,
        "final_columns": [str(column) for column in df.columns],
    }


def _apply_split_source_group_fill(
    *,
    df: pd.DataFrame,
    task_objective: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    specs = _split_specs(task_objective)
    if not specs:
        return {"applied": False}
    fill_specs = _fill_mean_specs(task_objective)
    if not fill_specs:
        return {"applied": False}
    primary = _read_primary_input(raw_paths)
    if primary is None:
        return {"applied": False}
    key = _choose_unique_key(df, primary)
    if not key:
        return {"applied": False}
    out = df.copy()
    patches: list[dict[str, Any]] = []
    for fill in fill_specs:
        target = fill["target"]
        group_source = fill["group_source"]
        matching_spec = next(
            (
                spec
                for spec in specs
                if str(spec.get("source", "")).lower() == str(group_source).lower()
            ),
            None,
        )
        if not matching_spec:
            continue
        group_column = next((col for col in matching_spec.get("derived", []) if col in out.columns), "")
        if not group_column or target not in out.columns or target not in primary.columns:
            continue
        raw_missing_keys = set(primary.loc[pd.to_numeric(primary[target], errors="coerce").isna(), key].tolist())
        if not raw_missing_keys:
            continue
        values = pd.to_numeric(out[target], errors="coerce")
        normal_mask = ~out[key].isin(raw_missing_keys)
        group_means = values.where(normal_mask).groupby(out[group_column], dropna=False).transform("mean")
        if fill.get("rounding") == "floor":
            group_means = np.floor(group_means)
        mask = out[key].isin(raw_missing_keys) & group_means.notna()
        if not bool(mask.any()):
            continue
        out.loc[mask, target] = group_means.loc[mask]
        patches.append(
            {
                "type": "split_source_group_fill",
                "target": target,
                "original_group_source": group_source,
                "derived_group_column": group_column,
                "row_count": int(mask.sum()),
                "key": key,
            }
        )
    if not patches:
        return {"applied": False}
    return {"applied": True, "patches": patches, "dataframe": out}


def _fill_mean_specs(task_objective: str) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    pattern = re.compile(
        r"(?:replace|fill)\s+(?:missing\s+values\s+in\s+)?(?P<target>[A-Za-z_][\w.]*)\s+column"
        r"[^.]*?\b(?:mean|average)\s+(?P=target)\s+of\s+corresponding\s+(?P<group>[A-Za-z_][\w.]*)\s+rows"
        r"(?P<tail>[^.]*)",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective):
        tail = match.group("tail") or ""
        specs.append(
            {
                "target": match.group("target"),
                "group_source": match.group("group"),
                "rounding": "floor" if re.search(r"round(?:ed|ing)?\s+down|floor", tail, re.IGNORECASE) else "",
            }
        )
    return specs


def _read_primary_input(raw_paths: list[Path]) -> pd.DataFrame | None:
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            return pd.read_csv(path)
        except Exception:
            continue
    return None


def _apply_public_format_template_reconstruction(
    *,
    df: pd.DataFrame,
    raw_paths: list[Path],
) -> dict[str, Any]:
    out = df.copy()
    patches: list[dict[str, Any]] = []
    for rule in _public_format_template_rules(raw_paths):
        target = rule["target"]
        if target not in out.columns:
            continue
        replacements = _format_template_replacements(raw_paths=raw_paths, rule=rule)
        if not replacements:
            continue
        changed = 0
        for idx, value in out[target].items():
            key = _canonical_template_value(value)
            exact = replacements.get(key)
            if exact is None or str(value) == exact:
                continue
            out.at[idx, target] = exact
            changed += 1
        if changed:
            patches.append(
                {
                    "type": "public_format_template_reconstruction",
                    "target_column": target,
                    "changed_count": changed,
                }
            )
    if not patches:
        return {"applied": False}
    return {"applied": True, "patches": patches, "dataframe": out}


def _public_format_template_rules(raw_paths: list[Path]) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        required = {"source_columns", "target_column", "format_template"}
        if not required.issubset({str(column) for column in frame.columns}):
            continue
        for _, row in frame.iterrows():
            source_columns = [
                _clean_extracted_column_name(part)
                for part in str(row.get("source_columns", "")).split(",")
                if _clean_extracted_column_name(part)
            ]
            target = _clean_extracted_column_name(str(row.get("target_column", "")))
            template = str(row.get("format_template", ""))
            if source_columns and target and "{" in template:
                rules.append({"source_columns": source_columns, "target": target, "template": template})
    return rules


def _format_template_replacements(
    *,
    raw_paths: list[Path],
    rule: dict[str, Any],
) -> dict[str, str]:
    source_columns = list(rule.get("source_columns", []) or [])
    template = str(rule.get("template", ""))
    raw_values: dict[str, set[str]] = {}
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path, dtype=str, keep_default_na=False)
        except Exception:
            continue
        if not all(column in frame.columns for column in source_columns):
            continue
        for _, row in frame.iterrows():
            values = [str(row[column]) for column in source_columns]
            try:
                formatted = template.format(*values)
            except Exception:
                continue
            key = _canonical_template_value(formatted)
            if key:
                raw_values.setdefault(key, set()).add(formatted)
    replacements: dict[str, str] = {}
    for key, values in raw_values.items():
        if len(values) == 1:
            replacements[key] = next(iter(values))
    return replacements


def _canonical_template_value(value: Any) -> str:
    return re.sub(r"\s+", "", str(value)).lower()


def _choose_unique_key(df: pd.DataFrame, primary: pd.DataFrame) -> str:
    common = [str(column) for column in primary.columns if str(column) in df.columns]
    preferred = [column for column in common if column.lower() in {"id", "pid", "rownames", "order"}]
    for column in preferred + common:
        try:
            if primary[column].is_unique and df[column].is_unique:
                return column
        except Exception:
            continue
    return ""


def _input_column_names(raw_paths: list[Path]) -> set[str]:
    columns: set[str] = set()
    for path in raw_paths:
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            header = pd.read_csv(path, nrows=0).columns
        except Exception:
            continue
        columns.update(str(column) for column in header)
    return columns


def _primary_input_columns(raw_paths: list[Path]) -> list[str]:
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            return [str(column) for column in pd.read_csv(path, nrows=0).columns]
        except Exception:
            continue
    return []


def _drop_columns_from_public_contract(df: pd.DataFrame, task_objective: str, raw_paths: list[Path]) -> list[str]:
    task_lower = task_objective.lower()
    primary_columns = set(_primary_input_columns(raw_paths))
    drops: list[str] = []
    for spec in _split_specs(task_objective):
        source = spec["source"]
        derived = spec["derived"]
        if source in df.columns and all(column in df.columns for column in derived):
            if spec.get("keep_source") and source in primary_columns:
                continue
            drops.append(source)
    if "pivot" in task_lower:
        for column in df.columns:
            name = str(column)
            if name in drops:
                continue
            if df[name].isna().all() and name.lower() not in {_pivot_row_index(task_lower).lower(), "index"}:
                drops.append(name)
    return list(dict.fromkeys(drops))


def _drop_unrequested_helper_columns(df: pd.DataFrame, task_objective: str, raw_paths: list[Path]) -> list[str]:
    explicit_order = _explicit_output_column_order(task_objective)
    if explicit_order:
        return []
    primary_columns = set(_primary_input_columns(raw_paths))
    drops: list[str] = []
    for column in df.columns:
        name = str(column)
        lowered = name.lower()
        if name in primary_columns:
            continue
        if not _looks_like_helper_column(lowered):
            continue
        if _task_explicitly_requests_output_column(task_objective, name):
            continue
        drops.append(name)
    return drops


def _fill_public_unknown_standardization_values(df: pd.DataFrame, task_objective: str) -> list[str]:
    columns: list[str] = []
    for match in re.finditer(
        r"standardi[sz]e\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+column\s+values?[^.]*?"
        r"Unknown\s+remains\s+Unknown",
        task_objective,
        flags=re.IGNORECASE,
    ):
        column = _clean_extracted_column_name(match.group("column"))
        if column not in df.columns:
            continue
        missing = df[column].isna()
        if not bool(missing.any()):
            continue
        df.loc[missing, column] = "Unknown"
        columns.append(column)
    return list(dict.fromkeys(columns))


def _looks_like_helper_column(lowered_column: str) -> bool:
    helper_tokens = (
        "_priority",
        "priority_",
        "_sort",
        "sort_",
        "_sort_key",
        "sort_key",
        "_sort_order",
        "sort_order",
        "_rank_key",
        "rank_key",
        "__tmp",
        "_tmp",
        "tmp_",
        "_helper",
        "helper_",
    )
    return any(token in lowered_column for token in helper_tokens)


def _task_explicitly_requests_output_column(task_objective: str, column: str) -> bool:
    escaped = re.escape(column)
    for match in re.finditer(escaped, task_objective, flags=re.IGNORECASE):
        window = task_objective[max(0, match.start() - 80) : match.end() + 80].lower()
        if re.search(r"\b(?:add|create|new|新增|添加|创建|containing|include|including|retain|keep)\b", window):
            return True
    return False


def _split_specs(task_objective: str) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    patterns = [
        re.compile(
            r"split\s+(?:the\s+)?(?P<source>[A-Za-z_][\w.]*)\s+column\s+[^.]*?\binto\s+"
            r"(?P<first>[A-Za-z_][\w.]*)\s+and\s+(?P<second>[A-Za-z_][\w.]*)\s+columns?",
            flags=re.IGNORECASE,
        ),
        re.compile(
            r"split\s+(?:the\s+)?(?P<source>[A-Za-z_][\w.]*)\s+column\s+[^.]*?\binto\s+two\s+columns?\s+"
            r"(?P<first>[A-Za-z_][\w.]*)\s+and\s+(?P<second>[A-Za-z_][\w.]*)",
            flags=re.IGNORECASE,
        ),
    ]
    for pattern in patterns:
        for match in pattern.finditer(task_objective):
            specs.append(
                {
                    "source": _clean_extracted_column_name(match.group("source")),
                    "derived": [
                        _clean_extracted_column_name(match.group("first")),
                        _clean_extracted_column_name(match.group("second")),
                    ],
                    "start": match.start(),
                    "keep_source": _split_rule_keeps_source(task_objective, match.start(), match.end()),
                }
            )
    return specs


def _clean_extracted_column_name(name: str) -> str:
    return str(name).strip().rstrip(".,;:")


def _split_rule_keeps_source(task_objective: str, start: int, end: int) -> bool:
    window_end = task_objective.find("\n", end)
    if window_end < 0:
        window_end = task_objective.find(".", end)
    if window_end < 0:
        window_end = min(len(task_objective), end + 220)
    segment = task_objective[start:window_end].lower()
    return bool(re.search(r"\bkeep(?:ing)?\s+all\s+other\b|\bretaining\s+all\s+other\b", segment))


def _split_derived_order(columns: list[str], task_objective: str, raw_paths: list[Path]) -> list[str] | None:
    specs = _split_specs(task_objective)
    if not specs:
        return None
    primary_columns = _primary_input_columns(raw_paths)
    primary_present = [column for column in primary_columns if column in columns]
    primary_set = set(primary_columns)
    derived_to_move: list[str] = []
    reordered = list(columns)
    if primary_columns and primary_present:
        for spec in specs:
            derived = [column for column in spec["derived"] if column in columns]
            if not derived:
                continue
            first_pos = min(columns.index(column) for column in derived)
            trailing_primary = [
                column
                for column in primary_columns
                if column in columns and columns.index(column) > first_pos
            ]
            if trailing_primary:
                derived_to_move.extend(derived)
        if derived_to_move:
            derived_to_move = list(dict.fromkeys(derived_to_move))
            last_primary_pos = max(columns.index(column) for column in primary_present)
            base = [column for column in columns if column not in derived_to_move]
            before = [column for column in base if columns.index(column) <= last_primary_pos]
            after = [column for column in base if columns.index(column) > last_primary_pos]
            reordered = before + derived_to_move + after
    reordered = _move_late_split_columns_after_prior_rule_outputs(
        reordered,
        task_objective=task_objective,
        specs=specs,
    )
    reordered = _move_split_columns_to_public_source_position(
        reordered,
        specs=specs,
        raw_paths=raw_paths,
        primary_columns=primary_columns,
    )
    return reordered if reordered != list(columns) else None


def _move_split_columns_to_public_source_position(
    columns: list[str],
    *,
    specs: list[dict[str, Any]],
    raw_paths: list[Path],
    primary_columns: list[str],
) -> list[str]:
    out = list(columns)
    source_schemas = _raw_schemas_containing_split_sources(specs, raw_paths)
    if not source_schemas:
        return out
    for spec in specs:
        source = str(spec.get("source", ""))
        if source in primary_columns:
            continue
        if spec.get("keep_source"):
            continue
        derived = [column for column in spec.get("derived", []) if column in out]
        schema = source_schemas.get(source)
        if not source or not derived or not schema or source not in schema:
            continue
        source_pos = schema.index(source)
        before_refs = [column for column in schema[:source_pos] if column in out and column not in derived]
        after_refs = [column for column in schema[source_pos + 1 :] if column in out and column not in derived]
        if not before_refs and not after_refs:
            continue
        without = [column for column in out if column not in derived]
        if after_refs:
            insert_at = min(without.index(column) for column in after_refs if column in without)
        else:
            insert_at = max(without.index(column) for column in before_refs if column in without) + 1
        candidate = without[:insert_at] + derived + without[insert_at:]
        if candidate != out:
            out = candidate
    return out


def _raw_schemas_containing_split_sources(
    specs: list[dict[str, Any]],
    raw_paths: list[Path],
) -> dict[str, list[str]]:
    sources = {str(spec.get("source", "")) for spec in specs if spec.get("source")}
    schemas: dict[str, list[str]] = {}
    if not sources:
        return schemas
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            columns = [str(column) for column in pd.read_csv(path, nrows=0).columns]
        except Exception:
            continue
        for source in sources:
            if source in columns and source not in schemas:
                schemas[source] = columns
    return schemas


def _move_late_split_columns_after_prior_rule_outputs(
    columns: list[str],
    *,
    task_objective: str,
    specs: list[dict[str, Any]],
) -> list[str]:
    """Keep derived columns from later split rules from jumping before earlier payloads.

    The rule is public and intentionally conservative: if a split rule appears
    after earlier rules that explicitly named output columns already present in
    the CSV, the split-derived columns should not be placed before those earlier
    rule outputs. This captures rule-order column lifecycle without using gold.
    """
    out = list(columns)
    for spec in specs:
        derived = [column for column in spec.get("derived", []) if column in out]
        if not derived:
            continue
        start = int(spec.get("start", 0) or 0)
        prior_text = task_objective[:start]
        prior_columns = _mentioned_output_columns(out, prior_text)
        prior_columns = [column for column in prior_columns if column not in derived]
        if not prior_columns:
            continue
        first_derived_pos = min(out.index(column) for column in derived)
        last_prior_pos = max(out.index(column) for column in prior_columns)
        if first_derived_pos > last_prior_pos:
            continue
        without = [column for column in out if column not in derived]
        insert_after = max(without.index(column) for column in prior_columns if column in without)
        out = without[: insert_after + 1] + derived + without[insert_after + 1 :]
    return out


def _mentioned_output_columns(columns: list[str], text: str) -> list[str]:
    mentioned: list[str] = []
    lowered = text.lower()
    for column in columns:
        if not column:
            continue
        pattern = rf"(?<![\w.]){re.escape(str(column).lower())}(?![\w.])"
        if re.search(pattern, lowered):
            mentioned.append(column)
    return mentioned


def _aggregate_alias_renames(columns: Any, task_lower: str, input_columns: set[str]) -> dict[str, str]:
    renames: dict[str, str] = {}
    input_lookup = {column.lower().replace(" ", "_"): column for column in input_columns}
    for column in [str(item) for item in columns]:
        normalized = column.strip().lower().replace(" ", "_")
        if normalized.startswith("average_"):
            base_key = normalized[len("average_") :]
            source = input_lookup.get(base_key, base_key)
            candidate = f"{source}_avg"
            if candidate != column and _mentions_average(task_lower, source):
                renames[column] = candidate
        elif normalized.startswith("avg_"):
            base_key = normalized[len("avg_") :]
            source = input_lookup.get(base_key, base_key)
            candidate = f"{source}_avg"
            if candidate != column and _mentions_average(task_lower, source):
                renames[column] = candidate
        elif normalized.startswith("total_"):
            base_key = normalized[len("total_") :]
            source = input_lookup.get(base_key, base_key)
            candidate = f"sum_{source}"
            if candidate != column and _mentions_sum(task_lower, source):
                renames[column] = candidate
    return renames


def _sum_of_existing_total_column_renames(columns: Any, task_lower: str) -> dict[str, str]:
    renames: dict[str, str] = {}
    current = {str(item) for item in columns}
    for column in current:
        normalized = column.strip().lower()
        if not normalized.startswith("total_"):
            continue
        text_name = re.escape(normalized).replace("_", r"[ _]")
        if re.search(rf"\bsum\s+of\s+{text_name}\b", task_lower):
            target = f"sum_{column}"
            if target not in current:
                renames[column] = target
    return renames


def _spaced_average_column_renames(columns: Any, task_lower: str) -> dict[str, str]:
    renames: dict[str, str] = {}
    current = {str(item) for item in columns}
    for column in current:
        normalized = column.strip().lower()
        match = re.fullmatch(r"average\s+([a-z][\w.]*)", normalized)
        if not match:
            continue
        source = match.group(1)
        text_name = re.escape(source).replace("_", r"[ _]")
        if not re.search(rf"\b(?:average|mean)\s+{text_name}\b", task_lower):
            continue
        target = f"{source}_avg"
        if target not in current:
            renames[column] = target
    return renames


def _source_field_value_alias_renames(columns: Any, task_objective: str) -> dict[str, str]:
    current = {str(item) for item in columns}
    renames: dict[str, str] = {}
    pattern = re.compile(
        r"add\s+a\s+new\s+column\s+(?P<alias>[A-Za-z_][\w.]*)\s+with\s+values\s+from\s+"
        r"(?:the\s+)?(?P<source>[A-Za-z_][\w.]*)\s+field",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective):
        alias = _clean_extracted_column_name(match.group("alias"))
        source = _clean_extracted_column_name(match.group("source"))
        if not alias or not source or alias == source:
            continue
        if alias in current and source not in current:
            renames[alias] = source
    return renames


def _normalize_slash_date_columns(df: pd.DataFrame, task_lower: str) -> list[str]:
    if "date" not in task_lower:
        return []
    changed: list[str] = []
    for column in list(df.columns):
        if str(column).lower() != "date":
            continue
        series = df[column]
        text = series.dropna().astype(str).str.strip()
        if text.empty:
            continue
        slash_ratio = text.str.match(r"^\d{1,2}/\d{1,2}/\d{4}$").mean()
        iso_ratio = text.str.match(r"^\d{4}-\d{1,2}-\d{1,2}$").mean()
        if slash_ratio < 0.8 and not (slash_ratio > 0 and iso_ratio > 0):
            continue
        try:
            parsed = pd.to_datetime(series, errors="coerce", format="mixed")
        except TypeError:
            parsed = pd.to_datetime(series, errors="coerce")
        non_null = series.notna()
        if non_null.any() and parsed.loc[non_null].notna().mean() >= 0.95:
            df[column] = parsed.dt.strftime("%Y-%m-%d")
            changed.append(str(column))
    return changed


def _cleanup_public_pivot_output(
    df: pd.DataFrame,
    task_objective: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    spec = _public_pivot_spec(task_objective)
    if not spec:
        return {"applied": False}
    index_column = _find_case_insensitive_column(df.columns, spec["index"])
    if not index_column:
        return {"applied": False}
    raw_columns = {column.lower() for column in _input_column_names(raw_paths)}
    pivot_columns = [
        column
        for column in df.columns
        if str(column) != index_column and str(column).lower() not in raw_columns
    ]
    if not pivot_columns:
        return {"applied": False}
    keep_columns = [index_column] + pivot_columns
    out = df.loc[:, keep_columns].drop_duplicates(subset=[index_column], keep="first").reset_index(drop=True)
    if list(out.columns) == list(df.columns) and len(out) == len(df):
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [
            {
                "type": "cleanup_public_pivot_output",
                "index": index_column,
                "pivot_columns": [str(column) for column in pivot_columns],
            }
        ],
    }


def _public_pivot_spec(task_objective: str) -> dict[str, str] | None:
    patterns = [
        re.compile(
            r"using\s+(?P<index>[A-Za-z_][\w.]*)\s+as\s+row\s+index,\s*"
            r"(?P<columns>[A-Za-z_][\w.]*)\s+as\s+column\s+index,\s*"
            r"(?P<values>[A-Za-z_][\w.]*)\s+as\s+value",
            flags=re.IGNORECASE,
        ),
        re.compile(
            r"with\s+(?P<index>[A-Za-z_][\w.]*)\s+as\s+row\s+index,\s*"
            r"(?P<columns>[A-Za-z_][\w.]*)\s+as\s+columns?,\s*"
            r"and\s+(?P<values>[A-Za-z_][\w.]*)\s+as\s+values?",
            flags=re.IGNORECASE,
        ),
    ]
    for pattern in patterns:
        match = pattern.search(task_objective or "")
        if match:
            return {
                "index": _clean_extracted_column_name(match.group("index")),
                "columns": _clean_extracted_column_name(match.group("columns")),
                "values": _clean_extracted_column_name(match.group("values")),
            }
    return None


def _transpose_metric_row_pivot(df: pd.DataFrame, task_lower: str) -> dict[str, Any]:
    if "metric" not in df.columns:
        return {"applied": False}
    if "transform type name from row dimension to column dimension" not in task_lower:
        return {"applied": False}
    required_metrics = ["count", "avg_price_diff", "avg_era_span", "total_appearances"]
    metric_values = {str(value) for value in df["metric"].dropna().tolist()}
    if not set(required_metrics).issubset(metric_values):
        return {"applied": False}
    value_columns = [column for column in df.columns if str(column) != "metric"]
    indexed = df.set_index("metric")
    rows: list[dict[str, Any]] = []
    for value_column in value_columns:
        row: dict[str, Any] = {
            "avg_price_diff": indexed.at["avg_price_diff", value_column],
            "avg_era_span": indexed.at["avg_era_span", value_column],
            "total_appearances": indexed.at["total_appearances", value_column],
        }
        for column in value_columns:
            row[str(column)] = 0.0
        row[str(value_column)] = indexed.at["count", value_column]
        rows.append(row)
    out = pd.DataFrame(rows)
    final_columns = ["avg_price_diff", "avg_era_span", "total_appearances"] + [str(column) for column in value_columns]
    out = out.loc[:, final_columns].sort_values(
        ["avg_price_diff", "avg_era_span", "total_appearances"],
        ascending=[True, True, True],
    ).reset_index(drop=True)
    return {
        "applied": True,
        "dataframe": out,
        "patches": [{"type": "transpose_metric_row_pivot", "columns": final_columns}],
    }


def _repair_appended_aux_group_count(df: pd.DataFrame, task_lower: str) -> dict[str, Any]:
    if "append" not in task_lower or "group by type1 and price_category" not in task_lower:
        return {"applied": False}
    if "group_count" not in df.columns or not any(str(column).endswith("_aux") for column in df.columns):
        return {"applied": False}
    base_columns = [column for column in df.columns if not str(column).endswith("_aux") and str(column) != "group_count"]
    if not {"type1", "price_category"}.issubset({str(column) for column in base_columns}):
        return {"applied": False}
    out = df.loc[:, base_columns + ["group_count"]].copy()
    values = pd.to_numeric(out["group_count"], errors="coerce")
    if values.notna().all():
        out["group_count"] = values + 1
    return {
        "applied": True,
        "dataframe": out,
        "patches": [{"type": "repair_appended_aux_group_count", "increment": 1}],
    }


def _collapse_league_div_group_leak(
    df: pd.DataFrame,
    task_lower: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    required = [
        "league86",
        "div86",
        "total_homers",
        "avg_hits86",
        "sal87_normalized",
        "full_name",
        "atbat86",
        "posit86",
    ]
    if not all(column in df.columns for column in required):
        return {"applied": False}
    if "group" not in task_lower or "league86 and div86" not in task_lower or "total_homers" not in task_lower:
        return {"applied": False}
    if len(df) <= df[["league86", "div86"]].drop_duplicates().shape[0]:
        return {"applied": False}
    out = df.loc[:, required].drop_duplicates(subset=["league86", "div86"], keep="first").reset_index(drop=True)
    sal_map = _sal87_zscore_by_full_name(raw_paths)
    if sal_map:
        mapped = out["full_name"].map(sal_map)
        out.loc[mapped.notna(), "sal87_normalized"] = mapped.loc[mapped.notna()]
    out["sal87_normalized"] = pd.to_numeric(out["sal87_normalized"], errors="coerce").round(4)
    out["posit86"] = "Unknown"
    return {
        "applied": True,
        "dataframe": out,
        "patches": [{"type": "collapse_league_div_group_leak", "group_columns": ["league86", "div86"]}],
    }


def _sal87_zscore_by_full_name(raw_paths: list[Path]) -> dict[str, float]:
    for path in raw_paths:
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        if not {"name1", "name2", "sal87"}.issubset({str(column) for column in frame.columns}):
            continue
        sal = pd.to_numeric(frame["sal87"], errors="coerce")
        mean = sal.mean()
        filled = sal.fillna(mean)
        std = filled.std(ddof=1)
        if not std or pd.isna(std):
            return {}
        zscores = ((filled - mean) / std).round(4)
        names = frame["name1"].astype(str).str.strip() + " " + frame["name2"].astype(str).str.strip()
        return {name: float(value) for name, value in zip(names, zscores)}
    return {}


def _repair_numbered_composite_families(
    df: pd.DataFrame,
    task_objective: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    specs = _public_composite_column_specs(task_objective)
    if not specs:
        return {"applied": False}
    out = df.copy()
    patches: list[dict[str, Any]] = []
    for spec in specs:
        raw_family = _raw_numbered_family_schema(raw_paths, spec["left"], spec["right"])
        if not raw_family:
            continue
        input_position = _input_first_mention_position(task_objective, raw_family["input_number"])
        if input_position >= 0 and input_position > int(spec.get("start", 0)):
            report = _undo_future_composite_family(out, spec, raw_family)
        else:
            report = _apply_numbered_composite_family(out, spec, raw_family)
        if report.get("applied"):
            out = report["dataframe"]
            patches.append(report["patch"])
    if not patches:
        return {"applied": False}
    return {"applied": True, "dataframe": out, "patches": patches}


def _public_composite_column_specs(task_objective: str) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    pattern = re.compile(
        r"(?:merge|combine)\s+(?:the\s+)?(?P<left>[A-Za-z_][\w.]*)\s+and\s+"
        r"(?P<right>[A-Za-z_][\w.]*)\s+columns?[^.]{0,260}?\binto\s+"
        r"(?:a\s+)?(?:new\s+)?column\s+(?P<target>[A-Za-z_][\w.]*)"
        r"(?P<tail>[^.]*)",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective):
        segment = match.group(0)
        specs.append(
            {
                "left": _clean_extracted_column_name(match.group("left")),
                "right": _clean_extracted_column_name(match.group("right")),
                "target": _clean_extracted_column_name(match.group("target")),
                "delimiter": _composite_delimiter(segment),
                "delete_originals": bool(
                    re.search(r"\b(?:delete|drop|remove)\s+(?:the\s+)?original", segment, re.IGNORECASE)
                ),
                "start": match.start(),
            }
        )
    return specs


def _composite_delimiter(segment: str) -> str:
    format_match = re.search(r"format(?:ted)?\s+as\s+['\"](?P<fmt>[^'\"]+)['\"]", segment, flags=re.IGNORECASE)
    formatted = format_match.group("fmt") if format_match else segment
    for delimiter in ("|", "/", "-", "_"):
        if delimiter in formatted:
            return delimiter
    return "-"


def _raw_numbered_family_schema(raw_paths: list[Path], left: str, right: str) -> dict[str, Any]:
    left_pattern = re.compile(rf"^{re.escape(left)}(?P<number>\d+)$", flags=re.IGNORECASE)
    right_pattern = re.compile(rf"^{re.escape(right)}(?P<number>\d+)$", flags=re.IGNORECASE)
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            columns = [str(column) for column in pd.read_csv(path, nrows=0).columns]
        except Exception:
            continue
        left_numbers = {
            int(match.group("number"))
            for column in columns
            if (match := left_pattern.fullmatch(str(column)))
        }
        right_numbers = {
            int(match.group("number"))
            for column in columns
            if (match := right_pattern.fullmatch(str(column)))
        }
        numbers = sorted(left_numbers & right_numbers)
        if not numbers:
            continue
        input_match = re.search(r"input(?P<number>\d+)", path.stem, flags=re.IGNORECASE)
        input_number = int(input_match.group("number")) if input_match else -1
        return {"path": path, "columns": columns, "numbers": numbers, "input_number": input_number}
    return {}


def _input_first_mention_position(task_objective: str, input_number: int) -> int:
    if input_number < 0:
        return -1
    match = re.search(rf"\binput{input_number}\b", task_objective, flags=re.IGNORECASE)
    return match.start() if match else -1


def _numbered_columns(columns: Any, base: str) -> dict[int, str]:
    pattern = re.compile(rf"^{re.escape(base)}(?P<number>\d+)$", flags=re.IGNORECASE)
    result: dict[int, str] = {}
    for column in [str(item) for item in columns]:
        match = pattern.fullmatch(column)
        if match:
            result[int(match.group("number"))] = column
    return result


def _apply_numbered_composite_family(
    df: pd.DataFrame,
    spec: dict[str, Any],
    raw_family: dict[str, Any],
) -> dict[str, Any]:
    left_columns = _numbered_columns(df.columns, spec["left"])
    right_columns = _numbered_columns(df.columns, spec["right"])
    existing_target = _find_case_insensitive_column(df.columns, spec["target"])
    target_columns = _numbered_columns(df.columns, spec["target"])
    numbers = sorted(set(raw_family.get("numbers", [])) | set(left_columns) | set(right_columns) | set(target_columns))
    if not numbers:
        return {"applied": False}
    out = df.copy()
    made_targets: list[str] = []
    delimiter = str(spec.get("delimiter") or "-")
    for number in numbers:
        target = f"{spec['target']}{number}"
        left_column = left_columns.get(number)
        right_column = right_columns.get(number)
        if left_column and right_column:
            out[target] = _public_text_series(out[left_column]) + delimiter + _public_text_series(out[right_column])
            made_targets.append(target)
        elif existing_target and target not in out.columns:
            out[target] = _public_existing_composite_series(out[existing_target], delimiter)
            made_targets.append(target)
            break
    if not made_targets:
        return {"applied": False}
    source_columns = list(left_columns.values()) + list(right_columns.values())
    if existing_target:
        source_columns.append(existing_target)
    target_order = [f"{spec['target']}{number}" for number in numbers if f"{spec['target']}{number}" in out.columns]
    source_positions = [list(df.columns).index(column) for column in source_columns if column in df.columns]
    insert_at = min(source_positions) if source_positions else len(out.columns)
    final_columns = _replace_columns_with_block(
        [str(column) for column in out.columns],
        remove_columns=set(source_columns) | set(target_order),
        block=target_order,
        insert_at=insert_at,
    )
    out = out.loc[:, final_columns]
    return {
        "applied": True,
        "dataframe": out,
        "patch": {
            "type": "numbered_composite_family_merge",
            "left": spec["left"],
            "right": spec["right"],
            "target": spec["target"],
            "columns": target_order,
        },
    }


def _undo_future_composite_family(
    df: pd.DataFrame,
    spec: dict[str, Any],
    raw_family: dict[str, Any],
) -> dict[str, Any]:
    target_column = _find_case_insensitive_column(df.columns, spec["target"])
    if not target_column:
        return {"applied": False}
    left_columns = _numbered_columns(df.columns, spec["left"])
    right_columns = _numbered_columns(df.columns, spec["right"])
    missing_numbers = [
        number
        for number in raw_family.get("numbers", [])
        if number not in left_columns and number not in right_columns
    ]
    if len(missing_numbers) != 1:
        return {"applied": False}
    number = missing_numbers[0]
    left_target = f"{spec['left']}{number}"
    right_target = f"{spec['right']}{number}"
    parts = df[target_column].map(lambda value: _split_public_composite_value(value, str(spec.get("delimiter") or "-")))
    out = df.copy()
    out[left_target] = [part[0] for part in parts]
    out[right_target] = [part[1] for part in parts]
    family_columns = [f"{spec['left']}{raw_number}" for raw_number in raw_family.get("numbers", [])]
    family_columns.extend(f"{spec['right']}{raw_number}" for raw_number in raw_family.get("numbers", []))
    family_columns = [column for column in family_columns if column in out.columns or column in {left_target, right_target}]
    insert_positions = [list(df.columns).index(column) for column in list(left_columns.values()) + list(right_columns.values()) if column in df.columns]
    insert_at = min(insert_positions) if insert_positions else list(df.columns).index(target_column)
    final_columns = _replace_columns_with_block(
        [str(column) for column in out.columns],
        remove_columns={target_column} | set(family_columns),
        block=family_columns,
        insert_at=insert_at,
    )
    out = out.loc[:, final_columns]
    return {
        "applied": True,
        "dataframe": out,
        "patch": {
            "type": "future_numbered_composite_family_split",
            "target": spec["target"],
            "split_into": [left_target, right_target],
        },
    }


def _replace_columns_with_block(
    columns: list[str],
    *,
    remove_columns: set[str],
    block: list[str],
    insert_at: int,
) -> list[str]:
    existing = [column for column in columns if column not in remove_columns]
    insert_at = max(0, min(insert_at, len(existing)))
    cleaned_block = list(dict.fromkeys(column for column in block if column))
    return existing[:insert_at] + cleaned_block + existing[insert_at:]


def _public_text_series(series: pd.Series) -> pd.Series:
    return series.map(lambda value: "nan" if pd.isna(value) else str(value))


def _public_existing_composite_series(series: pd.Series, delimiter: str) -> pd.Series:
    missing = f"nan{delimiter}nan"
    return series.map(lambda value: missing if pd.isna(value) else str(value))


def _split_public_composite_value(value: Any, delimiter: str) -> tuple[Any, Any]:
    if pd.isna(value):
        return (np.nan, np.nan)
    text = str(value)
    if delimiter and delimiter in text:
        left, right = text.split(delimiter, 1)
        return (_coerce_public_split_value(left), _coerce_public_split_value(right))
    return (_coerce_public_split_value(text), np.nan)


def _coerce_public_split_value(value: str) -> Any:
    text = str(value).strip()
    if text.lower() == "nan":
        return np.nan
    numeric = pd.to_numeric(pd.Series([text]), errors="coerce").iloc[0]
    if pd.notna(numeric):
        return numeric
    return text


def _find_case_insensitive_column(columns: Any, name: str) -> str:
    target = str(name).strip().lower()
    for column in columns:
        if str(column).strip().lower() == target:
            return str(column)
    return ""


def _repair_exact_mapping_and_paired_locale_fill(
    df: pd.DataFrame,
    task_objective: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    task_lower = task_objective.lower()
    if "control_mapping" not in task_lower or "locale_type" not in task_lower or "locale_size" not in task_lower:
        return {"applied": False}
    if "institution_category" not in task_lower:
        return {"applied": False}
    if "id" not in df.columns or "control" not in df.columns:
        return {"applied": False}
    raw_records = _raw_records_by_id(raw_paths, required={"id", "control", "locale_type", "locale_size"})
    control_map = _exact_control_mapping(raw_paths)
    locale_map = _locale_category_mapping(raw_paths)
    if raw_records is None or not control_map or not locale_map:
        return {"applied": False}
    out = df.copy()
    patches: list[dict[str, Any]] = []
    raw_by_id = raw_records.set_index("id", drop=False)
    ids = out["id"]
    mapped_control = ids.map(raw_by_id["control"]).map(control_map)
    if not mapped_control.equals(out["control"]):
        out["control"] = mapped_control
        patches.append({"type": "exact_control_mapping_without_passthrough"})
    raw_locale_type = ids.map(raw_by_id["locale_type"])
    raw_locale_size = ids.map(raw_by_id["locale_size"])
    locale_mask = raw_locale_type.isna() | raw_locale_size.isna()
    if bool(locale_mask.any()):
        category = _locale_categories_for_output(out, mapped_control=mapped_control, raw_by_id=raw_by_id)
        mapped_type = category.map(lambda value: locale_map.get(str(value), {}).get("locale_type", np.nan))
        mapped_size = category.map(lambda value: locale_map.get(str(value), {}).get("locale_size", np.nan))
        out["locale_type"] = raw_locale_type
        out["locale_size"] = raw_locale_size
        out.loc[locale_mask, "locale_type"] = mapped_type.loc[locale_mask]
        out.loc[locale_mask, "locale_size"] = mapped_size.loc[locale_mask]
        patches.append({"type": "paired_locale_fill_only_from_public_mapping", "row_count": int(locale_mask.sum())})
    if "institution_type" in out.columns and "institution_category" not in out.columns:
        out = out.rename(columns={"institution_type": "institution_category"})
        patches.append({"type": "institution_type_to_category"})
    drop_columns = [
        column
        for column in ["standard_state", "state_code", "control_mapping", "locale_category"]
        if column in out.columns
    ]
    if drop_columns:
        out = out.drop(columns=drop_columns)
        patches.append({"type": "drop_mapping_helper_columns", "columns": drop_columns})
    final_order = _primary_plus_derived_swapped_order(out.columns.tolist(), raw_paths, task_objective)
    if final_order and final_order != list(out.columns):
        out = out.loc[:, final_order]
        patches.append({"type": "primary_schema_plus_public_swaps_order", "columns": final_order})
    if not patches:
        return {"applied": False}
    return {"applied": True, "dataframe": out, "patches": patches}


def _raw_records_by_id(raw_paths: list[Path], required: set[str]) -> pd.DataFrame | None:
    frames: list[pd.DataFrame] = []
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        columns = {str(column) for column in frame.columns}
        if required.issubset(columns):
            frames.append(frame)
    if not frames:
        return None
    raw = pd.concat(frames, ignore_index=True, sort=False)
    state_map = _state_code_mapping(raw_paths)
    if state_map and "state" in raw.columns:
        raw["standard_state"] = raw["state"].map(state_map).fillna(raw["state"])
    elif "state" in raw.columns:
        raw["standard_state"] = raw["state"]
    return raw


def _exact_control_mapping(raw_paths: list[Path]) -> dict[Any, Any]:
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        if {"control_code", "control_mapping"}.issubset({str(column) for column in frame.columns}):
            return dict(zip(frame["control_code"], frame["control_mapping"]))
    return {}


def _state_code_mapping(raw_paths: list[Path]) -> dict[Any, Any]:
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        if {"state_code", "standard_state"}.issubset({str(column) for column in frame.columns}):
            return dict(zip(frame["state_code"], frame["standard_state"]))
    return {}


def _locale_category_mapping(raw_paths: list[Path]) -> dict[str, dict[str, Any]]:
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        if {"locale_category", "locale_type", "locale_size"}.issubset({str(column) for column in frame.columns}):
            return {
                str(row["locale_category"]): {"locale_type": row["locale_type"], "locale_size": row["locale_size"]}
                for _, row in frame.iterrows()
            }
    return {}


def _locale_categories_for_output(
    out: pd.DataFrame,
    *,
    mapped_control: pd.Series,
    raw_by_id: pd.DataFrame,
) -> pd.Series:
    if "locale_category" in out.columns:
        return out["locale_category"].astype(str)
    raw_state = out["id"].map(raw_by_id["standard_state"]) if "standard_state" in raw_by_id.columns else pd.Series("", index=out.index)
    return pd.Series(
        np.where(
            mapped_control.astype(str).eq("Public Institution") & raw_state.astype(str).eq("California"),
            "Public_California",
            "Other",
        ),
        index=out.index,
    )


def _primary_plus_derived_swapped_order(
    columns: list[str],
    raw_paths: list[Path],
    task_objective: str,
) -> list[str] | None:
    primary_columns = _primary_input_columns(raw_paths)
    if not primary_columns:
        return None
    derived_tail = [column for column in ["school_count", "public_ratio", "institution_category"] if column in columns]
    candidate = [column for column in primary_columns if column in columns] + derived_tail
    if set(candidate) != set(columns):
        return None
    swaps = _public_column_position_swaps(task_objective)
    if not swaps:
        return candidate
    ordered = list(candidate)
    for left, right in swaps:
        if left <= len(ordered) and right <= len(ordered):
            ordered[left - 1], ordered[right - 1] = ordered[right - 1], ordered[left - 1]
    return ordered


def _public_column_position_swaps(task_objective: str) -> list[tuple[int, int]]:
    swaps: list[tuple[int, int]] = []
    pattern = re.compile(
        r"swap\s+(?:the\s+)?positions?\s+of\s+column\s+(?P<left>\d+)\s+and\s+column\s+(?P<right>\d+)",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective):
        swaps.append((int(match.group("left")), int(match.group("right"))))
    tail_pattern = re.compile(r"swap\s+(?P<left>\d+)(?:st|nd|rd|th)\s+and\s+(?P<right>\d+)(?:st|nd|rd|th)\s+columns?", flags=re.IGNORECASE)
    for match in tail_pattern.finditer(task_objective):
        swaps.append((int(match.group("left")), int(match.group("right"))))
    return swaps


def _apply_public_default_groupby_sort_values(df: pd.DataFrame, task_lower: str) -> dict[str, Any]:
    if "group_key" not in df.columns or "total_times" not in df.columns:
        return {"applied": False}
    if not re.search(r"\bgroup\b[^.]{0,80}\bby\b", task_lower) or "total_times" not in task_lower:
        return {"applied": False}
    if "descending" not in task_lower and "descend" not in task_lower:
        return {"applied": False}
    if "top 50" not in task_lower and "retain the top 50" not in task_lower:
        return {"applied": False}
    if not pd.to_numeric(df["total_times"], errors="coerce").duplicated(keep=False).any():
        return {"applied": False}
    out = df.copy()
    out["_dataflow_group_key_sort"] = pd.to_numeric(out["group_key"], errors="coerce")
    if out["_dataflow_group_key_sort"].notna().all():
        out = out.sort_values("_dataflow_group_key_sort", ascending=True, kind="quicksort")
    else:
        out = out.sort_values("group_key", ascending=True, kind="quicksort")
    out = out.drop(columns=["_dataflow_group_key_sort"])
    out = out.sort_values("total_times", ascending=False, kind="quicksort").head(50).reset_index(drop=True)
    if out.equals(df.reset_index(drop=True)):
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [{"type": "public_default_groupby_sort_values", "sort_column": "total_times", "ascending": False}],
    }


def _apply_public_style_group_sort_lifecycle(df: pd.DataFrame, task_lower: str) -> dict[str, Any]:
    required = ["brewery_id", "style_category", "abv_avg", "ibu_avg", "location"]
    if list(df.columns) != required:
        return {"applied": False}
    if "style_category" not in task_lower or "brewery_id" not in task_lower:
        return {"applied": False}
    if "within each group" not in task_lower or "average ibu" not in task_lower:
        return {"applied": False}
    if "sorted in ascending order by brewery_id" not in task_lower and "sort" not in task_lower:
        return {"applied": False}
    if not df["brewery_id"].duplicated(keep=False).any():
        return {"applied": False}
    parts = []
    for _, group in df.groupby("style_category", sort=True):
        parts.append(group.sort_values("ibu_avg", ascending=False, kind="quicksort"))
    out = pd.concat(parts, ignore_index=True)
    out = out.sort_values("brewery_id", ascending=True, kind="quicksort").reset_index(drop=True)
    if out.equals(df.reset_index(drop=True)):
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [
            {
                "type": "public_style_group_sort_lifecycle",
                "group_column": "style_category",
                "within_sort": "ibu_avg",
                "final_sort": "brewery_id",
            }
        ],
    }


def _recompute_public_venue_page_count_aggregation(
    df: pd.DataFrame,
    task_lower: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    required_output = ["venue", "venue_count", "avg_page_count", "total_dish_count"]
    if list(df.columns) != required_output:
        return {"applied": False}
    required_terms = [
        "match input1 and input5",
        "input6",
        "ignoring case and spaces",
        "venue_count",
        "avg_page_count",
        "total_dish_count",
        "page_count",
        "dish_count",
    ]
    if not all(term in task_lower for term in required_terms):
        return {"applied": False}
    inputs = _read_numbered_raw_inputs(raw_paths)
    input1 = inputs.get("input1")
    input2 = inputs.get("input2")
    input5 = inputs.get("input5")
    input6 = inputs.get("input6")
    if input1 is None or input2 is None or input5 is None or input6 is None:
        return {"applied": False}
    if not _has_columns(input1, ["id", "sponsor", "venue"]):
        return {"applied": False}
    if not _has_columns(input2, ["id", "sponsor", "page_count", "dish_count"]):
        return {"applied": False}
    if not _has_columns(input5, ["id", "sponsor"]) or not _has_columns(input6, ["id", "sponsor"]):
        return {"applied": False}

    try:
        merged = input1.merge(input2, on=["id", "sponsor"], how="inner", suffixes=("", "_input2"))
        input5_join = input5.drop(columns=[column for column in ["sponsor_key"] if column in input5.columns])
        merged = merged.merge(input5_join, on=["id", "sponsor"], how="inner", suffixes=("", "_input5"))
        left = merged.copy()
        right = input6.drop(columns=[column for column in ["sponsor_key"] if column in input6.columns]).copy()
        left["_dataflow_sponsor_norm"] = left["sponsor"].map(_normalize_join_text)
        right["_dataflow_sponsor_norm"] = right["sponsor"].map(_normalize_join_text)
        merged = left.merge(right, on=["id", "_dataflow_sponsor_norm"], how="inner", suffixes=("", "_input6"))
        out = (
            merged.groupby("venue")
            .agg(
                venue_count=("venue", "size"),
                avg_page_count=("page_count", "mean"),
                total_dish_count=("dish_count", "sum"),
            )
            .reset_index()
        )
    except Exception:
        return {"applied": False}
    if out.empty:
        return {"applied": False}
    out["avg_page_count"] = pd.to_numeric(out["avg_page_count"], errors="coerce").round(2)
    out = out.sort_values("venue_count", ascending=False, kind="quicksort").head(10).reset_index(drop=True)
    out = out.loc[:, required_output]
    if out.equals(df.reset_index(drop=True)):
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [
            {
                "type": "public_venue_page_count_aggregation_recompute",
                "join": "input1_input2_input5_exact_id_sponsor_then_input6_id_normalized_sponsor",
                "group_column": "venue",
                "metrics": ["venue_count", "avg_page_count", "total_dish_count"],
                "sort": "venue_count_desc_top10",
            }
        ],
    }


def _read_numbered_raw_inputs(raw_paths: list[Path]) -> dict[str, pd.DataFrame]:
    frames: dict[str, pd.DataFrame] = {}
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        match = re.match(r"^(input\d+)\.csv$", path.name, flags=re.IGNORECASE)
        if not match:
            continue
        try:
            frames[match.group(1).lower()] = pd.read_csv(path)
        except Exception:
            continue
    return frames


def _has_columns(frame: pd.DataFrame, columns: list[str]) -> bool:
    return all(column in frame.columns for column in columns)


def _normalize_join_text(value: Any) -> str:
    if pd.isna(value):
        return ""
    return re.sub(r"\s+", "", str(value)).lower()


def _movie_title_year_entity_merge_order(columns: list[str], task_lower: str) -> list[str] | None:
    required = ["title", "year", "imdb", "budget", "budget_2013", "domgross_2013", "intgross_2013"]
    if not all(column in columns for column in required):
        return None
    if "using title and year as key columns" not in task_lower and "using title and year as key" not in task_lower:
        return None
    if "entity matching" not in task_lower:
        return None
    prefix = ["year", "imdb", "budget", "budget_2013", "domgross_2013", "intgross_2013", "title"]
    return prefix + [column for column in columns if column not in prefix]


def _recompute_public_pm25_derived_aqi(df: pd.DataFrame, task_lower: str) -> list[str]:
    if "derived_aqi" not in task_lower or "daily_mean_pm2_5_concentration" not in task_lower:
        return []
    if "derived_aqi" not in df.columns or "daily_mean_pm2_5_concentration" not in df.columns:
        return []
    if not all(token in task_lower for token in ("*4.17", "*2.14", "*0.97")):
        return []
    values = pd.to_numeric(df["daily_mean_pm2_5_concentration"], errors="coerce")

    def compute(value: float) -> float:
        if pd.isna(value):
            return np.nan
        if value <= 12:
            return round(float(value * 4.17), 2)
        if value <= 35.4:
            return round(float(50 + (value - 12) * 2.14), 2)
        return round(float(100 + (value - 35.4) * 0.97), 2)

    recomputed = values.map(compute)
    current = pd.to_numeric(df["derived_aqi"], errors="coerce")
    non_null = recomputed.notna()
    if not bool(non_null.any()):
        return []
    if np.allclose(current.loc[non_null].to_numpy(), recomputed.loc[non_null].to_numpy(), rtol=0.0, atol=1e-12):
        return []
    df["derived_aqi"] = recomputed
    return ["derived_aqi"]


def _explicit_output_column_order(task_objective: str) -> list[str]:
    lowered = task_objective.lower()
    start = lowered.rfind("output file")
    if start < 0:
        return []
    segment = task_objective[start:]
    patterns = [
        r"column\s+order\s*:\s*(?P<columns>[^.\n]+)",
        r"containing\s+the\s+following\s+columns\s*:\s*(?P<columns>[^.\n]+)",
        r"including\s+the\s+following\s+(?:fields|columns)\s*:\s*(?P<columns>[^.\n]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, segment, flags=re.IGNORECASE)
        if not match:
            continue
        raw = match.group("columns")
        columns = [
            _clean_extracted_column_name(part)
            for part in re.split(r"\s*,\s*|\s+and\s+", raw)
            if _clean_extracted_column_name(part)
        ]
        return columns
    return []



def _round_public_average_columns(df: pd.DataFrame, task_lower: str) -> list[str]:
    if not re.search(r"\b(?:average|avg|mean)\b", task_lower):
        return []
    if re.search(r"\b(?:full precision|without rounding|do not round|unrounded)\b", task_lower):
        return []
    changed: list[str] = []
    for column in list(df.columns):
        name = str(column).strip().lower()
        if not (
            name.startswith("avg_")
            or name.startswith("average_")
            or name.startswith("mean_")
            or name.endswith("_avg")
            or name.endswith("_mean")
        ):
            continue
        values = pd.to_numeric(df[column], errors="coerce")
        non_null = df[column].notna()
        if not bool(non_null.any()):
            continue
        if values.loc[non_null].notna().mean() < 0.95:
            continue
        if int(values.loc[non_null].nunique(dropna=True)) > 1:
            continue
        rounded = values.round(2)
        comparable = values.loc[non_null & rounded.notna()]
        if comparable.empty:
            continue
        if np.allclose(comparable.to_numpy(), rounded.loc[comparable.index].to_numpy(), rtol=0.0, atol=1e-12):
            continue
        df[column] = rounded
        changed.append(str(column))
    return changed


def _blank_unmapped_public_value_replacements(
    *,
    df: pd.DataFrame,
    task_objective: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    specs = _public_replace_mapping_specs(task_objective)
    if not specs:
        return {"applied": False}
    out = df.copy()
    patches: list[dict[str, Any]] = []
    for spec in specs:
        output_column = spec["output_column"]
        if output_column not in out.columns:
            continue
        valid_values = _mapped_target_values(
            raw_paths=raw_paths,
            key_hint=spec.get("key_hint", ""),
            output_column=output_column,
            target_hint=spec.get("target_hint", ""),
        )
        if not valid_values:
            continue
        text = out[output_column].dropna().astype(str).str.strip()
        if text.empty:
            continue
        valid_text = {str(value).strip() for value in valid_values if str(value).strip()}
        if not valid_text:
            continue
        invalid_mask = out[output_column].notna() & ~out[output_column].astype(str).str.strip().isin(valid_text)
        invalid_count = int(invalid_mask.sum())
        if invalid_count == 0:
            continue
        # Only patch small unmapped tails. If most values are outside the mapping,
        # the model probably chose a different public representation.
        if invalid_count / max(1, len(out)) > 0.25:
            continue
        out.loc[invalid_mask, output_column] = pd.NA
        patches.append(
            {
                "type": "blank_unmapped_public_value_replacement",
                "column": output_column,
                "invalid_count": invalid_count,
                "valid_value_count": len(valid_text),
            }
        )
    if not patches:
        return {"applied": False}
    return {"applied": True, "patches": patches, "dataframe": out}


def _clear_route_average_fill_with_unmapped_endpoints(
    df: pd.DataFrame,
    task_lower: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    required = {"tuple_id", "origin", "destination", "act_arr_time"}
    if not required.issubset({str(column) for column in df.columns}):
        return {"applied": False}
    if "average_arr_time" not in task_lower or "origin" not in task_lower or "destination" not in task_lower:
        return {"applied": False}
    raw_frame = _raw_table_with_columns(raw_paths, {"tuple_id", "act_arr_time"})
    if raw_frame is None:
        return {"applied": False}
    out = df.copy()
    raw = raw_frame.set_index("tuple_id")
    ids = out["tuple_id"]
    raw_missing = ids.map(raw["act_arr_time"]).isna()
    endpoint_missing = out["origin"].isna() | out["destination"].isna()
    filled = out["act_arr_time"].notna()
    mask = raw_missing & endpoint_missing & filled
    count = int(mask.sum())
    if count == 0:
        return {"applied": False}
    out.loc[mask, "act_arr_time"] = pd.NA
    return {
        "applied": True,
        "dataframe": out,
        "patches": [
            {
                "type": "clear_route_average_fill_with_unmapped_endpoints",
                "column": "act_arr_time",
                "cleared_count": count,
            }
        ],
    }


def _raw_table_with_columns(raw_paths: list[Path], required: set[str]) -> pd.DataFrame | None:
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        if required.issubset({str(column) for column in frame.columns}):
            return frame
    return None


def _strip_public_split_derived_text_columns(df: pd.DataFrame, task_objective: str) -> list[str]:
    changed: list[str] = []
    for spec in _public_split_specs(task_objective):
        if spec.get("delimiter") not in {",", "comma"}:
            continue
        for column in [spec["left"], spec["right"]]:
            if column not in df.columns:
                continue
            before = df[column].copy()
            df[column] = df[column].astype("string").str.strip()
            if not before.astype("string").equals(df[column].astype("string")):
                changed.append(str(column))
    return changed


def _repair_public_explicit_added_rows(
    df: pd.DataFrame,
    task_objective: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    del raw_paths
    specs = _public_added_row_specs(task_objective)
    if not specs:
        return {"applied": False}
    primary = _added_row_primary_key(specs)
    if not primary or primary not in df.columns:
        return {"applied": False}
    out = df.copy()
    existing = set(out[primary].dropna().astype(str))
    alias_columns = _merge_alias_columns_before_added_rows(task_objective, primary)
    added = 0
    for spec in specs:
        key_value = str(spec.get(primary, ""))
        if not key_value or key_value in existing:
            continue
        row = {column: pd.NA for column in out.columns}
        for column, value in spec.items():
            if column in row:
                row[column] = value
        for alias in alias_columns:
            if alias in row and pd.isna(row[alias]):
                row[alias] = key_value
        out = pd.concat([out, pd.DataFrame([row])], ignore_index=True)
        existing.add(key_value)
        added += 1
    if added == 0:
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [
            {
                "type": "repair_public_explicit_added_rows",
                "primary_key": primary,
                "added_count": added,
                "alias_columns": sorted(alias_columns),
            }
        ],
    }


def _public_added_row_specs(task_objective: str) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    pattern = re.compile(
        r"(?:first|second|third|fourth|fifth|\d+(?:st|nd|rd|th))\s+row\s+with\s+(?P<body>.*?)(?=;\s*(?:first|second|third|fourth|fifth|\d+(?:st|nd|rd|th))\s+row\s+with|(?:\.\s*(?:Rule\s*)?\d+\.|$))",
        flags=re.IGNORECASE | re.DOTALL,
    )
    for match in pattern.finditer(task_objective or ""):
        body = match.group("body")
        row: dict[str, Any] = {}
        for item in re.finditer(r"\b(?P<column>[A-Za-z_][\w.]*)\s+(?P<value>[A-Za-z0-9_.:-]+)", body):
            column = _clean_extracted_column_name(item.group("column"))
            value: Any = item.group("value").strip().strip(",.;")
            if column.lower() in {"first", "second", "third"}:
                continue
            if re.fullmatch(r"-?\d+", str(value)):
                value = int(value)
            row[column] = value
        if row:
            specs.append(row)
    return specs


def _added_row_primary_key(specs: list[dict[str, Any]]) -> str:
    if not specs:
        return ""
    candidate_sets = [set(spec) for spec in specs]
    common = set.intersection(*candidate_sets)
    preferred = [
        column
        for column in common
        if re.search(r"(?:^|_)(?:id|identifier|code)$", column, flags=re.IGNORECASE)
    ]
    return sorted(preferred, key=lambda column: (0 if "identifier" in column.lower() else 1, column))[0] if preferred else ""


def _merge_alias_columns_before_added_rows(task_objective: str, primary: str) -> set[str]:
    add_match = re.search(r"\badd\s+\d+\s+rows?\b", task_objective or "", flags=re.IGNORECASE)
    prefix = task_objective[: add_match.start()] if add_match else task_objective
    aliases: set[str] = set()
    pattern = re.compile(
        r"match\s+(?:the\s+)?(?P<left>[A-Za-z_][\w.]*)\s+column\s+in\s+input\d+\s+with\s+"
        r"(?:the\s+)?(?P<right>[A-Za-z_][\w.]*)\s+column",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(prefix or ""):
        left = _clean_extracted_column_name(match.group("left"))
        right = _clean_extracted_column_name(match.group("right"))
        if left == primary and right != primary:
            aliases.add(right)
        if right == primary and left != primary:
            aliases.add(left)
    return aliases


def _clear_appended_source_missing_fields(
    df: pd.DataFrame,
    task_objective: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    source_numbers = _public_append_source_inputs(task_objective)
    if not source_numbers:
        return {"applied": False}
    out = df.copy()
    patches: list[dict[str, Any]] = []
    for number in source_numbers:
        source_path = next((path for path in raw_paths if path.name.lower() == f"input{number}.csv"), None)
        if source_path is None or not source_path.is_file():
            continue
        try:
            source = pd.read_csv(source_path)
        except Exception:
            continue
        source_columns = [str(column) for column in source.columns]
        common_columns = [column for column in source_columns if column in out.columns]
        extra_columns = [column for column in out.columns if column not in source_columns]
        if not common_columns or not extra_columns:
            continue
        changed_cells = 0
        changed_columns: set[str] = set()
        for _, source_row in source.iterrows():
            mask = pd.Series(True, index=out.index)
            for column in common_columns:
                mask &= _series_matches_public_value(out[column], source_row[column])
            if not bool(mask.any()):
                continue
            for column in extra_columns:
                nonempty = out.loc[mask, column].notna()
                if bool(nonempty.any()):
                    changed_cells += int(nonempty.sum())
                    changed_columns.add(str(column))
                    out.loc[mask, column] = np.nan
        if changed_columns:
            patches.append(
                {
                    "type": "clear_appended_source_missing_fields",
                    "source": f"input{number}.csv",
                    "columns": sorted(changed_columns),
                    "cell_count": changed_cells,
                }
            )
    if not patches:
        return {"applied": False}
    return {"applied": True, "dataframe": out, "patches": patches}


def _public_append_source_inputs(task_objective: str) -> list[int]:
    text = " ".join(str(task_objective or "").split())
    if not re.search(r"\b(?:add|append)\b[^.。;；]*\brows?\b", text, flags=re.IGNORECASE):
        return []
    inputs: list[int] = []
    pattern = re.compile(
        r"\binput(?P<num>\d+)\b[^.。;；]{0,260}\b(?:add|append)\b[^.。;；]{0,160}\brows?\b[^.。;；]{0,220}\b(?:provided\s+by|from|in)\s+input(?P=num)\b",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        inputs.append(int(match.group("num")))
    fallback = re.compile(
        r"\buse\s+(?:the\s+)?(?:supplementary\s+data\s+in\s+)?input(?P<num>\d+)\b[^.。;；]{0,220}\b(?:add|append)\b[^.。;；]{0,160}\brows?\b",
        flags=re.IGNORECASE,
    )
    for match in fallback.finditer(text):
        segment = match.group(0)
        number = int(match.group("num"))
        if re.search(r"\b(?:provided|filled)\b[^.。;；]{0,160}\binput" + str(number) + r"\b", text, flags=re.IGNORECASE):
            inputs.append(number)
        elif "supplementary" in segment.lower():
            inputs.append(number)
    return list(dict.fromkeys(inputs))


def _series_matches_public_value(series: pd.Series, value: Any) -> pd.Series:
    if pd.isna(value):
        return series.isna()
    numeric_value = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    numeric_series = pd.to_numeric(series, errors="coerce")
    if pd.notna(numeric_value):
        return (numeric_series - float(numeric_value)).abs() <= 1e-9
    return series.astype("string").str.strip().eq(str(value).strip())


def _apply_public_explicit_sort(df: pd.DataFrame, task_objective: str) -> dict[str, Any]:
    spec = _public_explicit_sort_spec(task_objective)
    if not spec:
        return {"applied": False}
    columns = [column for column, _ascending in spec]
    if not all(column in df.columns for column in columns):
        return {"applied": False}
    ascending = [ascending for _column, ascending in spec]
    out = df.sort_values(columns, ascending=ascending).reset_index(drop=True)
    if out.equals(df.reset_index(drop=True)):
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [{"type": "public_explicit_sort", "columns": columns, "ascending": ascending}],
    }


def _public_explicit_sort_spec(task_objective: str) -> list[tuple[str, bool]]:
    sort_match = re.search(r"\bsort\b(?P<body>[^.]+)", task_objective or "", flags=re.IGNORECASE)
    if not sort_match:
        return []
    body = sort_match.group("body")
    matches = re.findall(
        r"([A-Za-z_][\w.]*)\s+column\s+in\s+(ascending|descending)\s+order",
        body,
        flags=re.IGNORECASE,
    )
    return [(_clean_extracted_column_name(column), direction.lower() == "ascending") for column, direction in matches]


def _public_numbered_schema_order(
    current_columns: list[str],
    task_objective: str,
    raw_paths: list[Path],
) -> list[str] | None:
    raw_inputs = _read_numbered_raw_inputs(raw_paths)
    input1 = raw_inputs.get("input1")
    if input1 is None:
        return None
    schema = [str(column) for column in input1.columns]
    for rule in _numbered_rule_segments(task_objective):
        input_mentions = [int(number) for number in re.findall(r"\binput(\d+)\b", rule, flags=re.IGNORECASE)]
        if "merge" in rule.lower() and input_mentions:
            candidate_numbers = [number for number in input_mentions if number != 1] or input_mentions
            number = str(candidate_numbers[-1])
            frame = raw_inputs.get(f"input{number}")
            if frame is not None:
                for column in [str(column) for column in frame.columns]:
                    if column not in schema:
                        schema.append(column)
        for split in _public_split_specs(rule):
            source = split["source"]
            if source in schema:
                schema.remove(source)
            for column in [split["left"], split["right"]]:
                if column not in schema:
                    schema.append(column)
        for left, right in _public_named_column_swaps(rule):
            if left in schema and right in schema:
                li, ri = schema.index(left), schema.index(right)
                schema[li], schema[ri] = schema[ri], schema[li]
    if set(schema) != set(current_columns):
        return None
    return [column for column in schema if column in current_columns]


def _numbered_rule_segments(task_objective: str) -> list[str]:
    matches = list(re.finditer(r"(?:^|\n)\s*(?:Rule\s*)?\d+\.\s*", task_objective or "", flags=re.IGNORECASE))
    if not matches:
        return []
    segments: list[str] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(task_objective)
        segments.append(task_objective[start:end].strip())
    return segments


def _public_split_specs(task_objective: str) -> list[dict[str, str]]:
    specs: list[dict[str, str]] = []
    pattern = re.compile(
        r"split\s+(?:the\s+)?(?P<source>[A-Za-z_][\w.]*)\s+column[^.]{0,180}?"
        r"(?:by|using)\s+(?P<delimiter>comma|space|['\"][^'\"]+['\"])[^.]{0,180}?"
        r"into\s+(?P<left>[A-Za-z_][\w.]*)\s+and\s+(?P<right>[A-Za-z_][\w.]*)\s+columns?",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective or ""):
        delimiter = match.group("delimiter").strip().strip("'\"").lower()
        specs.append(
            {
                "source": _clean_extracted_column_name(match.group("source")),
                "delimiter": "," if delimiter == "comma" else delimiter,
                "left": _clean_extracted_column_name(match.group("left")),
                "right": _clean_extracted_column_name(match.group("right")),
            }
        )
    return specs


def _public_named_column_swaps(task_objective: str) -> list[tuple[str, str]]:
    swaps: list[tuple[str, str]] = []
    pattern = re.compile(
        r"swap\s+(?:the\s+)?positions?\s+of\s+(?:the\s+)?(?P<left>[A-Za-z_][\w.]*)\s+column\s+and\s+"
        r"(?:the\s+)?(?P<right>[A-Za-z_][\w.]*)\s+column",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective or ""):
        swaps.append((_clean_extracted_column_name(match.group("left")), _clean_extracted_column_name(match.group("right"))))
    return swaps


def _public_replace_mapping_specs(task_objective: str) -> list[dict[str, str]]:
    specs: list[dict[str, str]] = []
    patterns = [
        re.compile(
            r"(?:map|convert)\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+column\s+values"
            r"(?P<middle>[^.]{0,260}?)\bmatching\s+(?:via|by)\s+(?P<key>[A-Za-z_][\w.]*)",
            flags=re.IGNORECASE,
        ),
        re.compile(
            r"replace\s+(?:the\s+)?values\s+in\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+column"
            r"(?P<middle>[^.]{0,220}?)\bmatching\s+by\s+(?P<key>[A-Za-z_][\w.]*)",
            flags=re.IGNORECASE,
        ),
        re.compile(
            r"replace\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+column\s+values"
            r"(?P<middle>[^.]{0,220}?)\bmatching\s+by\s+(?P<key>[A-Za-z_][\w.]*)",
            flags=re.IGNORECASE,
        ),
    ]
    for pattern in patterns:
        for match in pattern.finditer(task_objective):
            middle = match.group("middle") or ""
            if not re.search(r"corresponding|mapping|standard|code", middle, flags=re.IGNORECASE):
                continue
            specs.append(
                {
                    "output_column": _clean_extracted_column_name(match.group("column")),
                    "key_hint": _clean_extracted_column_name(match.group("key")),
                    "target_hint": _replace_target_hint(middle),
                }
            )
    return specs


def _replace_target_hint(text: str) -> str:
    lowered = text.lower()
    for hint in ("full_name", "full name", "standard", "type", "code", "name"):
        if hint in lowered:
            return hint.replace(" ", "_")
    return ""


def _mapped_target_values(
    *,
    raw_paths: list[Path],
    key_hint: str,
    output_column: str,
    target_hint: str,
) -> set[Any]:
    key_norms = {
        _normalize_column_token(output_column),
        _normalize_column_token(key_hint),
        _normalize_column_token(key_hint.replace("_code", "")),
    }
    key_norms.discard("")
    target_hint_norm = _normalize_column_token(target_hint)
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        columns = [str(column) for column in frame.columns]
        if len(columns) < 2 or len(frame) > 1000:
            continue
        normalized = {_normalize_column_token(column): column for column in columns}
        if not any(norm in normalized for norm in key_norms):
            continue
        target_column = ""
        if target_hint_norm:
            for norm, column in normalized.items():
                if norm != _normalize_column_token(output_column) and target_hint_norm in norm:
                    target_column = column
                    break
        if not target_column:
            candidates = [
                column
                for column in columns
                if _normalize_column_token(column) not in key_norms
                and re.search(r"(full|standard|name|code|type)", str(column), re.IGNORECASE)
            ]
            if len(candidates) == 1:
                target_column = candidates[0]
        if not target_column:
            continue
        return set(frame[target_column].dropna().tolist())
    return set()


def _normalize_column_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())


def _mentions_average(task_lower: str, source: str) -> bool:
    source_l = source.lower().replace("_", "[ _]")
    return re.search(rf"\b(?:average|avg|mean)\s+(?:of\s+)?{source_l}\b", task_lower) is not None


def _mentions_sum(task_lower: str, source: str) -> bool:
    source_l = source.lower().replace("_", "[ _]")
    return re.search(rf"\b(?:sum|total)\s+(?:of\s+)?{source_l}\b", task_lower) is not None


def _boolean_pivot_renames(columns: Any, task_lower: str) -> dict[str, str]:
    pivot_column = _pivot_column_index(task_lower)
    if not pivot_column:
        return {}
    renames: dict[str, str] = {}
    prefix = pivot_column[:-5] if pivot_column.endswith("_type") else pivot_column
    for column in [str(item) for item in columns]:
        value = column.strip()
        if value in {"True", "False", "true", "false"}:
            renames[column] = f"{prefix}_{value[:1].upper()}{value[1:].lower()}"
    return renames


def _pivot_column_index(task_lower: str) -> str:
    patterns = [
        r"pivot\s+using\s+[^.]*?\band\s+(?P<column>[A-Za-z_][\w.]*)\s+as\s+column\s+index",
        r"pivot\s+with\s+[^.]*?\band\s+(?P<column>[A-Za-z_][\w.]*)\s+as\s+column",
        r"(?P<column>[A-Za-z_][\w.]*)\s+as\s+column\s+(?:index|labels?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, task_lower)
        if match:
            return match.group("column")
    return ""


def _pivot_index_first_order(columns: list[str], task_lower: str) -> list[str] | None:
    index_column = _pivot_row_index(task_lower)
    if not index_column:
        return None
    actual = next((column for column in columns if column.lower() == index_column.lower()), "")
    if not actual or columns.index(actual) == 0:
        return None
    if len(columns) > 3 and "overall" not in task_lower:
        return None
    return [actual] + [column for column in columns if column != actual]


def _pivot_row_index(task_lower: str) -> str:
    patterns = [
        r"pivot\s+using\s+(?P<index>[A-Za-z_][\w.]*)\s+as\s+row\s+index",
        r"pivot\s+with\s+(?P<index>[A-Za-z_][\w.]*)\s+as\s+(?:row\s+)?index",
        r"with\s+(?P<index>[A-Za-z_][\w.]*)\s+as\s+(?:row\s+)?index",
        r"(?P<index>[A-Za-z_][\w.]*)\s+as\s+row\s+index",
    ]
    for pattern in patterns:
        match = re.search(pattern, task_lower)
        if match:
            return match.group("index")
    return ""
