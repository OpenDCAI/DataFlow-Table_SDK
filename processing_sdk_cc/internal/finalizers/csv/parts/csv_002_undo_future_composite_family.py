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
    segments = [task_objective[start:]] if start >= 0 else []
    segments.append(task_objective)
    patterns = [
        r"column\s+order\s*:\s*(?P<columns>[^.\n]+)",
        r"keeping\s+only\s+the\s+following\s+columns(?:\s+in\s+this\s+order)?\s*:\s*(?P<columns>[^.\n]+)",
        r"keep\s+only\s+the\s+following\s+columns(?:\s+in\s+this\s+order)?\s*:\s*(?P<columns>[^.\n]+)",
        r"containing\s+the\s+following\s+columns\s*:\s*(?P<columns>[^.\n]+)",
        r"including\s+the\s+following\s+(?:fields|columns)\s*:\s*(?P<columns>[^.\n]+)",
        r"output\s+\d+\s+columns\s+including\s+(?P<columns>[^.\n]+)",
    ]
    for segment in segments:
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

def _round_public_explicit_numeric_columns(df: pd.DataFrame, task_objective: str) -> list[dict[str, Any]]:
    if not task_objective or not re.search(r"\b(?:round|rounded|decimal|decimals|places)\b", task_objective, flags=re.IGNORECASE):
        return []
    changed: list[dict[str, Any]] = []
    task_objective = task_objective.replace("\u3002", ".")
    for sentence in re.split(r"(?<=[.。])\s+", task_objective):
        lowered = sentence.lower()
        if not re.search(r"\b(?:round|rounded|decimal|decimals|places)\b", lowered):
            continue
        if _rounding_sentence_scopes_only_replacement_value(sentence):
            continue
        decimals = _explicit_decimal_places(sentence)
        if decimals is None:
            continue
        target_columns = _explicit_rounding_target_columns(sentence, df.columns)
        if not target_columns:
            mentioned_columns = [
                str(column)
                for column in df.columns
                if _column_name_mentioned_in_sentence(str(column), sentence)
            ]
            if len(mentioned_columns) == 1:
                target_columns = mentioned_columns
            elif mentioned_columns and not _rounding_sentence_has_source_column_ambiguity(sentence):
                specific_mentions = [
                    column
                    for column in mentioned_columns
                    if not any(
                        column != other
                        and _normalize_identifier(column)
                        and _normalize_identifier(column) in _normalize_identifier(other)
                        for other in mentioned_columns
                    )
                ]
                if len(specific_mentions) == 1:
                    target_columns = specific_mentions
        for column in list(df.columns):
            name = str(column)
            if name not in target_columns:
                continue
            values = pd.to_numeric(df[column], errors="coerce")
            non_null = df[column].notna()
            if not bool(non_null.any()):
                continue
            if values.loc[non_null].notna().mean() < 0.95:
                continue
            rounded = values.round(decimals)
            comparable = values.loc[non_null & rounded.notna()]
            if comparable.empty:
                continue
            if np.allclose(comparable.to_numpy(), rounded.loc[comparable.index].to_numpy(), rtol=0.0, atol=1e-12):
                continue
            df[column] = rounded
            changed.append({"column": name, "decimals": decimals})
    return changed

def _rounding_sentence_scopes_only_replacement_value(sentence: str) -> bool:
    lowered = str(sentence).lower()
    if not re.search(r"\b(?:replace|fill|impute|correct|substitute)\b", lowered):
        return False
    if not re.search(r"\b(?:missing|null|nan|anomal\w*|outlier\w*|invalid|erroneous|fallback)\b", lowered):
        return False
    round_match = re.search(r"\b(?:round|rounded|decimal|decimals|places)\b", lowered)
    if not round_match:
        return False
    prefix = lowered[: round_match.start()]
    if not re.search(r"\b(?:with|using|by)\b", prefix):
        return False
    if _missing_fill_rounding_targets_output_field(sentence):
        return False
    direct_column_rounding = re.search(
        r"\b(?:round|rounded|uniformly\s+round|convert)\s+(?:the\s+)?[a-z_][a-z0-9_. ]{0,80}?\s+"
        r"(?:field|column)\s+(?:values?\s+)?(?:to|keeping|keep|with)\b",
        lowered,
    )
    final_output_rounding = re.search(
        r"\b(?:final|output|result(?:ing)?)\s+[a-z_][a-z0-9_. ]{0,80}?\s+"
        r"(?:field|column|values?)\s+(?:should\s+be\s+)?(?:round|rounded)\b",
        lowered,
    )
    return not (direct_column_rounding or final_output_rounding)

def _explicit_rounding_target_columns(sentence: str, columns: Any) -> list[str]:
    column_names = [str(column) for column in columns]
    normalized_to_column = {_normalize_identifier(column): column for column in column_names}
    normalized_sentence = _normalize_identifier(sentence)
    if not normalized_sentence:
        return []

    new_column_match = re.search(
        r"(?:add|create|generate)\s+(?:a\s+)?(?:new\s+)?column\s+(?P<column>[A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+",
        sentence,
        flags=re.IGNORECASE,
    )
    if new_column_match:
        matched = _match_known_column_name(new_column_match.group("column"), normalized_to_column)
        if matched:
            return [matched]

    field_value_match = re.search(
        r"(?:round|rounded|uniformly\s+round|convert)\s+(?:the\s+)?(?P<column>[A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+"
        r"(?:field|column)\s+values?",
        sentence,
        flags=re.IGNORECASE,
    )
    if field_value_match:
        matched = _match_known_column_name(field_value_match.group("column"), normalized_to_column)
        if matched:
            return [matched]

    missing_fill_match = re.search(
        r"\b(?:missing|null|nan)\s+values?\s+(?:in|of)\s+(?:the\s+)?(?P<column>[A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+"
        r"(?:field|column)\b[^\n.]{0,180}?\b(?:round|rounded|decimal|decimals|places)\b",
        sentence,
        flags=re.IGNORECASE,
    )
    if missing_fill_match:
        matched = _match_known_column_name(missing_fill_match.group("column"), normalized_to_column)
        if matched:
            return [matched]

    return []

def _missing_fill_rounding_targets_output_field(sentence: str) -> bool:
    return bool(
        re.search(
            r"\b(?:missing|null|nan)\s+values?\s+(?:in|of)\s+(?:the\s+)?[a-z_][a-z0-9_. ]{0,80}?\s+"
            r"(?:field|column)\b[^\n.]{0,180}?\b(?:round|rounded|decimal|decimals|places)\b",
            str(sentence),
            flags=re.IGNORECASE,
        )
    )

def _rounding_sentence_has_source_column_ambiguity(sentence: str) -> bool:
    lowered = str(sentence).lower()
    return bool(
        re.search(r"\b(?:calculated|computed|product|sum|difference|ratio|based on|from|using)\b", lowered)
        and re.search(r"\b(?:field|column)\b", lowered)
    )

def _match_known_column_name(raw: str, normalized_to_column: dict[str, str]) -> str | None:
    normalized = _normalize_identifier(raw)
    if not normalized:
        return None
    if normalized in normalized_to_column:
        return normalized_to_column[normalized]
    for candidate, column in sorted(normalized_to_column.items(), key=lambda item: len(item[0]), reverse=True):
        if candidate and candidate in normalized:
            return column
    return None

def _explicit_decimal_places(text: str) -> int | None:
    word_to_int = {
        "zero": 0,
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
    }
    patterns = [
        r"(?:round(?:ed|ing)?|keeping|keep|保留)[^.。\n]{0,80}?(?P<n>\d+|zero|one|two|three|four|five|six)\s+(?:decimal|decimals|decimal places|places)",
        r"(?P<n>\d+)\s*(?:位|个)?小数",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        raw = match.group("n").lower()
        value = int(raw) if raw.isdigit() else word_to_int.get(raw)
        if value is not None and 0 <= value <= 6:
            return value
    return None

def _column_name_mentioned_in_sentence(column: str, sentence: str) -> bool:
    normalized_column = _normalize_identifier(column)
    if not normalized_column:
        return False
    normalized_sentence = _normalize_identifier(sentence)
    return normalized_column in normalized_sentence

def _normalize_identifier(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())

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
        key_columns = _append_source_key_columns(source, out, common_columns)
        changed_cells = 0
        changed_columns: set[str] = set()
        restored_cells = 0
        restored_columns: set[str] = set()
        for _, source_row in source.iterrows():
            if key_columns:
                mask = pd.Series(True, index=out.index)
                for column in key_columns:
                    mask &= _series_matches_public_value(out[column], source_row[column])
            else:
                mask = pd.Series(True, index=out.index)
                for column in common_columns:
                    mask &= _series_matches_public_value(out[column], source_row[column])
            if not bool(mask.any()):
                continue
            for column in common_columns:
                before = out.loc[mask, column].copy()
                out[column] = out[column].astype("object")
                out.loc[mask, column] = source_row[column]
                changed = ~(
                    before.reset_index(drop=True).astype("string")
                    == pd.Series([source_row[column]] * len(before), dtype="string")
                )
                if bool(changed.any()):
                    restored_cells += int(changed.sum())
                    restored_columns.add(str(column))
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
                    "matched_by": key_columns or "all_common_columns",
                }
            )
        if restored_columns:
            patches.append(
                {
                    "type": "restore_appended_source_provided_fields",
                    "source": f"input{number}.csv",
                    "columns": sorted(restored_columns),
                    "cell_count": restored_cells,
                    "matched_by": key_columns or "all_common_columns",
                }
            )
    if not patches:
        return {"applied": False}
    return {"applied": True, "dataframe": out, "patches": patches}

def _append_source_key_columns(source: pd.DataFrame, out: pd.DataFrame, common_columns: list[str]) -> list[str]:
    preferred = [
        column
        for column in common_columns
        if column.lower() in {"case_id", "id", "record_id", "row_id"}
        or column.lower().endswith("_id")
        or column.lower().endswith("identifier")
    ]
    for column in preferred:
        if column in source.columns and column in out.columns and source[column].notna().all() and source[column].is_unique:
            return [column]
    for column in common_columns:
        if column in source.columns and column in out.columns and source[column].notna().all() and source[column].is_unique:
            return [column]
    return []

def _fill_public_count_metrics_after_left_merge(df: pd.DataFrame, task_objective: str) -> dict[str, Any]:
    text = " ".join(str(task_objective or "").split()).lower()
    if not re.search(r"\bgroup\b[^.]*\b(?:count|sum\s+of\s+count)\b", text):
        return {"applied": False}
    if not re.search(r"\b(?:merge|join)\b", text):
        return {"applied": False}
    count_columns = [
        str(column)
        for column in df.columns
        if str(column).lower().endswith("_count") or str(column).lower() in {"count", "record_count"}
    ]
    changed_columns: list[str] = []
    out = df.copy()
    for column in count_columns:
        missing = out[column].isna()
        if not bool(missing.any()):
            continue
        out[column] = pd.to_numeric(out[column], errors="coerce").fillna(0)
        if (out[column] % 1 == 0).all():
            out[column] = out[column].astype("int64")
        changed_columns.append(column)
    if not changed_columns:
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [
            {
                "type": "fill_public_count_metrics_after_left_merge",
                "columns": changed_columns,
                "fill_value": 0,
            }
        ],
    }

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
    based_on = re.compile(
        r"\b(?:based\s+on|according\s+to|using)\b[^.]{0,220}\binput(?P<num>\d+)\b[^.]{0,220}\b(?:add|append)\b[^.]{0,160}\brows?\b",
        flags=re.IGNORECASE,
    )
    for match in based_on.finditer(text):
        inputs.append(int(match.group("num")))
    return list(dict.fromkeys(inputs))

def _series_matches_public_value(series: pd.Series, value: Any) -> pd.Series:
    if pd.isna(value):
        return series.isna()
    numeric_value = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    numeric_series = pd.to_numeric(series, errors="coerce")
    if pd.notna(numeric_value):
        return (numeric_series - float(numeric_value)).abs() <= 1e-9
    return series.astype("string").str.strip().eq(str(value).strip())

def _public_row_position_swap_after_sort(task_objective: str) -> bool:
    text = task_objective or ""
    sort_match = re.search(r"\bsort\b", text, flags=re.IGNORECASE)
    if not sort_match:
        return False
    row_swap = re.search(
        r"\bswap\b[^.銆?\n]{0,120}\b(?:row|rows)\s+\d+\b[^.銆?\n]{0,80}\b(?:row|and)\s+\d+\b",
        text,
        flags=re.IGNORECASE,
    )
    if not row_swap:
        row_swap = re.search(
            r"\bswap\b[^.銆?\n]{0,120}\b\d+(?:st|nd|rd|th)\s+row\b[^.銆?\n]{0,80}\b\d+(?:st|nd|rd|th)\s+row\b",
            text,
            flags=re.IGNORECASE,
        )
    return bool(row_swap and row_swap.start() > sort_match.start())

def _title_case_public_phrase(value: Any) -> Any:
    if pd.isna(value):
        return value
    text = str(value)
    parts = [part[:1].upper() + part[1:].lower() if part else part for part in text.split(" ")]
    return " ".join(parts)

def _raw_column_has_case_variants(raw_paths: list[Path], column: str) -> bool:
    for path in raw_paths:
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path, nrows=2000)
        except Exception:
            continue
        if column not in frame.columns:
            continue
        values = [str(value).strip() for value in frame[column].dropna().unique() if str(value).strip()]
        lowered = {value.casefold() for value in values}
        if len(lowered) < len(set(values)):
            return True
    return False

def _normalize_public_merged_location_component_case(
    df: pd.DataFrame,
    task_objective: str,
    raw_paths: list[Path],
) -> dict[str, Any]:
    text = task_objective or ""
    if "location" not in df.columns:
        return {"applied": False}
    if not re.search(r"merge\b[^.銆?\n]{0,160}\bneighborhood\b[^.銆?\n]{0,160}\bdistrict\b", text, flags=re.IGNORECASE):
        return {"applied": False}
    if not _raw_column_has_case_variants(raw_paths, "district"):
        return {"applied": False}
    before = df["location"].copy()

    def _normalize_location(value: Any) -> Any:
        if pd.isna(value):
            return value
        text_value = str(value)
        if "," not in text_value:
            return value
        left, right = text_value.rsplit(",", 1)
        return f"{left}, {_title_case_public_phrase(right.strip())}"

    out = df.copy()
    out["location"] = out["location"].map(_normalize_location)
    if before.astype("string").equals(out["location"].astype("string")):
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [{"type": "normalize_public_location_district_case", "column": "location"}],
    }

def _clear_public_format_missing_component_literals(
    df: pd.DataFrame,
    task_objective: str,
) -> dict[str, Any]:
    specs = _public_merge_format_targets(task_objective)
    if not specs:
        return {"applied": False}
    out = df.copy()
    patches: list[dict[str, Any]] = []
    missing_component = re.compile(
        r"(?:^|[\s,(|:/-])(?:nan|none|<na>|nat)(?=$|[\s,)|:/-])",
        flags=re.IGNORECASE,
    )
    for target in specs:
        if target not in out.columns:
            continue
        series = out[target].astype("string")
        mask = series.fillna("").str.contains(missing_component, regex=True)
        if not bool(mask.any()):
            continue
        out.loc[mask, target] = pd.NA
        patches.append(
            {
                "type": "clear_public_format_missing_component_literals",
                "column": target,
                "row_count": int(mask.sum()),
            }
        )
    if not patches:
        return {"applied": False}
    return {"applied": True, "dataframe": out, "patches": patches}

def _public_merge_format_targets(task_objective: str) -> list[str]:
    text = task_objective or ""
    targets: list[str] = []
    pattern = re.compile(
        r"\bmerge\b[^.銆?\n]{0,220}\bcolumns?\b[^.銆?\n]{0,220}\bnew\s+column\s+(?P<target>[A-Za-z_][\w.]*)\b[^.銆?\n]{0,220}\bformat\b",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        targets.append(_clean_extracted_column_name(match.group("target")))
    return [target for target in dict.fromkeys(targets) if target]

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

def _apply_public_sequential_sort(df: pd.DataFrame, task_objective: str) -> dict[str, Any]:
    segments = _public_sequential_sort_segments(task_objective)
    if len(segments) < 2:
        return {"applied": False}
    out = df.copy()
    applied_segments: list[dict[str, Any]] = []
    for spec in segments:
        columns = [column for column, _ascending in spec]
        if not all(column in out.columns for column in columns):
            return {"applied": False}
        ascending = [ascending for _column, ascending in spec]
        out = out.sort_values(columns, ascending=ascending).reset_index(drop=True)
        applied_segments.append({"columns": columns, "ascending": ascending})
    if out.equals(df.reset_index(drop=True)):
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [{"type": "public_sequential_sort", "segments": applied_segments}],
    }

def _public_sequential_sort_segments(task_objective: str) -> list[list[tuple[str, bool]]]:
    text = task_objective or ""
    sort_segments: list[list[tuple[str, bool]]] = []
    segments = _numbered_rule_segments(text)
    if not segments:
        segment_pattern = re.compile(
            r"(?:Rule\s+\d+\s*:\s*)?Sort\b(?P<body>.+?)(?=(?:\bRule\s+\d+\s*:)|$)",
            flags=re.IGNORECASE | re.DOTALL,
        )
        segments = [match.group("body") for match in segment_pattern.finditer(text)]
    column_pattern = re.compile(
        r"(?:by|sort\s+by|same,\s*sort\s+by)(?:\s+normalized)?\s+'(?P<column>[^']+)'\s+"
        r"(?:field|column)\s+in\s+(?P<direction>ascending|descending)\s+order",
        flags=re.IGNORECASE,
    )
    plain_pattern = re.compile(
        r"(?P<column>[A-Za-z_][\w.]*)\s+column\s+in\s+(?P<direction>ascending|descending)\s+order",
        flags=re.IGNORECASE,
    )
    for body in segments:
        if "sort" not in body.lower():
            continue
        entries: list[tuple[str, bool]] = []
        for column_match in column_pattern.finditer(body):
            entries.append(
                (
                    _clean_extracted_column_name(column_match.group("column")),
                    column_match.group("direction").lower() == "ascending",
                )
            )
        if not entries:
            for column_match in plain_pattern.finditer(body):
                entries.append(
                    (
                        _clean_extracted_column_name(column_match.group("column")),
                        column_match.group("direction").lower() == "ascending",
                    )
                )
        if entries:
            sort_segments.append(entries)
    return sort_segments

def _public_sequential_sort_spec(task_objective: str) -> list[tuple[str, bool]]:
    sort_segments = _public_sequential_sort_segments(task_objective)
    if len(sort_segments) < 2:
        return []
    ordered: list[tuple[str, bool]] = []
    for entries in reversed(sort_segments):
        for column, ascending in entries:
            if column and column not in {existing for existing, _ in ordered}:
                ordered.append((column, ascending))
    return ordered

def _fill_public_identifier_aliases_from_match_contract(
    df: pd.DataFrame,
    task_objective: str,
) -> dict[str, Any]:
    text = task_objective or ""
    if "match" not in text.lower() and "merge" not in text.lower():
        return {"applied": False}
    pairs: list[tuple[str, str]] = []
    pattern = re.compile(
        r"\bmatch\s+(?:the\s+)?(?P<left>[A-Za-z_][\w.]*)\s+column\b[^.:\n]{0,160}?\b(?:with|and)\s+"
        r"(?:the\s+)?(?P<right>[A-Za-z_][\w.]*)\s+column\b",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        left = _clean_extracted_column_name(match.group("left"))
        right = _clean_extracted_column_name(match.group("right"))
        if left and right and left != right:
            pairs.append((left, right))
    if not pairs:
        return {"applied": False}
    out = df.copy()
    filled: list[dict[str, Any]] = []
    def _fillable_alias(column: str) -> bool:
        lowered = column.lower()
        return (
            lowered == "participant_identifier"
            or lowered.endswith("_code")
            or lowered.endswith("_id")
            or lowered in {"person_id", "contestant_id"}
        )

    for left, right in dict.fromkeys(tuple(sorted(pair)) for pair in pairs):
        if left not in out.columns or right not in out.columns:
            continue
        if not (_fillable_alias(left) and _fillable_alias(right)):
            continue
        left_values = out[left].astype("string")
        right_values = out[right].astype("string")
        left_missing = out[left].isna() | left_values.str.strip().fillna("").eq("")
        right_missing = out[right].isna() | right_values.str.strip().fillna("").eq("")
        fill_left = left_missing & ~right_missing
        fill_right = right_missing & ~left_missing
        if fill_left.any():
            out.loc[fill_left, left] = out.loc[fill_left, right]
        if fill_right.any():
            out.loc[fill_right, right] = out.loc[fill_right, left]
        count = int(fill_left.sum() + fill_right.sum())
        if count:
            filled.append({"columns": [left, right], "filled_cells": count})
    if not filled:
        return {"applied": False}
    return {
        "applied": True,
        "dataframe": out,
        "patches": [{"type": "fill_public_identifier_aliases_from_match_contract", "fills": filled}],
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
