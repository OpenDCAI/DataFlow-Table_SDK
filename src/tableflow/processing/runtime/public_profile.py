"""Public-only profiling for tabular planning and validation.

The profile is deliberately descriptive rather than prescriptive.  It gives
the planner enough evidence to reason about types, nulls, keys, joins, and
resource cost from the supplied input files.
"""

from __future__ import annotations

import csv
import math
import re
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .workbook_public_profile import profile_workbook


def lightweight_workspace_profile(inputs, hashes, supplied=None):
    """Cheap projection for the SWE controller; dimensions are not content facts.

    Reuse fingerprint-bound extents when supplied. For small packages scan
    physical OOXML cells once with the existing streaming reader, never expand
    a declared rectangle. Large packages report unknown rather than a fake bound.
    """
    from openpyxl import load_workbook
    from .ooxml_preflight import OOXML_SUFFIXES
    from .workbook_streaming import StreamingWorkbook
    import zipfile
    result = []
    for name, path in inputs.items():
        item = {'path': name}
        cached = (supplied or {}).get('by_sha256', {}).get(hashes[name], {})
        if path.suffix.lower() in OOXML_SUFFIXES:
            # A bounded light profile, not a mandatory full scan of giant books.
            with zipfile.ZipFile(path) as archive:
                scan_bytes=sum(p.file_size for p in archive.infolist()
                    if p.filename.startswith('xl/worksheets/') or p.filename=='xl/sharedStrings.xml')
            extents={}
            if scan_bytes<=8*1024*1024:
                with StreamingWorkbook(path) as reader:
                    for title in reader.sheet_paths:
                        cached_sheet=cached.get('sheets',{}).get(title,{})
                        if 'content_used_range' not in cached_sheet:
                            extents[title]=reader.actual_sheet_extent(title)
            wb = load_workbook(path, read_only=True, data_only=False)
            try:
                sheets = []
                for ws in wb.worksheets:
                    try:
                        stored = ws.calculate_dimension()
                    except ValueError:
                        stored = None
                    sheet = {'sheet': ws.title, 'stored_range': stored,
                             'range_source': 'stored_dimension' if stored else 'unknown',
                             'stored_range_kind':'declared_dimension'}
                    bound=cached.get('sheets',{}).get(ws.title,{})
                    if 'content_used_range' in bound:
                        sheet['content_used_range']=bound['content_used_range']
                        sheet['content_range_source']='supplied_profile'
                    elif ws.title in extents:
                        sheet['content_used_range']=extents[ws.title]['content_used_range']
                        sheet['style_used_range']=extents[ws.title]['style_used_range']
                        sheet['merge_range_extent']=extents[ws.title]['merge_range_extent']
                        sheet['content_range_source']='complete_physical_ooxml_scan'
                    else:
                        sheet['content_used_range']=None
                        sheet['content_range_source']='unknown_large_package_not_scanned'
                    sheets.append(sheet)
                item['sheets'] = sheets
            finally:
                wb.close()
        elif path.suffix.lower() in {'.csv', '.tsv'}:
            with path.open(encoding='utf-8-sig', newline='') as stream:
                item['columns'] = next(csv.reader(stream, delimiter='\t' if path.suffix.lower() == '.tsv' else ','), [])
        result.append(item)
    return {'inputs':result,'sheet_catalog_complete':True,'cell_facts_included':False,
            'range_note':'content_used_range is the observed nonempty-cell extent. Choose edit ranges from the task. Stored dimensions can include styled blanks. A missing extent means unknown; inspect relevant ranges with view_xlsx or Python.'}


_KEY_NAME_RE = re.compile(r"(?:^|_)(?:id|key|code|name|rownames?|number|no|uuid)(?:$|_)", re.IGNORECASE)
_DATE_NAME_RE = re.compile(r"date|time|year|month|day|timestamp", re.IGNORECASE)


def _json_scalar(value: Any) -> Any:
    if value is None or value is pd.NA:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:
            pass
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _normalized_text(series: pd.Series) -> pd.Series:
    values = series.dropna().astype(str).str.strip().str.casefold()
    values = values[values.ne("")]
    return values.str.replace(r"[^0-9a-z]+", "", regex=True)


def _parseable_ratio(series: pd.Series, parser: str) -> float:
    values = series.dropna()
    if pd.api.types.is_object_dtype(values.dtype) or pd.api.types.is_string_dtype(values.dtype):
        values = values.astype(str).str.strip()
        values = values[values.ne("")]
    if values.empty:
        return 0.0
    sample = values.head(5000)
    if parser == "numeric":
        parsed = pd.to_numeric(sample, errors="coerce")
    elif parser == "datetime":
        try:
            parsed = pd.to_datetime(sample, errors="coerce", format="mixed")
        except (TypeError, ValueError):
            parsed = pd.to_datetime(sample, errors="coerce")
    else:
        normalized = sample.astype(str).str.strip().str.casefold()
        parsed = normalized.where(normalized.isin({"true", "false", "yes", "no", "0", "1"}))
    return round(float(parsed.notna().mean()), 4)


def _numeric_summary(series: pd.Series, numeric_ratio: float) -> dict[str, Any]:
    if numeric_ratio < 0.8:
        return {}
    numeric = pd.to_numeric(series, errors="coerce").dropna()
    if numeric.empty:
        return {}
    if pd.api.types.is_bool_dtype(numeric.dtype):
        numeric = numeric.astype(float)
    quantiles = numeric.quantile([0.25, 0.5, 0.75]).to_dict()
    decimal_places: list[int] = []
    for value in numeric.head(5000):
        try:
            text = np.format_float_positional(float(value), trim="-")
        except (TypeError, ValueError):
            continue
        decimal_places.append(min(12, len(text.rsplit(".", 1)[1]) if "." in text else 0))
    scale_counts = pd.Series(decimal_places, dtype="int64").value_counts() if decimal_places else pd.Series(dtype="int64")
    fractional_counts = scale_counts[scale_counts.index > 0]
    decimal_scale = {
        "sample_count": len(decimal_places),
        "dominant_decimal_places": int(scale_counts.index[0]) if not scale_counts.empty else 0,
        "dominant_non_integer_decimal_places": int(fractional_counts.index[0]) if not fractional_counts.empty else 0,
        "max_observed_decimal_places": max(decimal_places, default=0),
        "distribution": {str(int(key)): int(value) for key, value in scale_counts.sort_index().items()},
        "policy": "public display-scale evidence only; arithmetic rounding still requires task language or an explicit output-format contract",
    }
    return {
        "min": _json_scalar(numeric.min()),
        "max": _json_scalar(numeric.max()),
        "mean": _json_scalar(numeric.mean()),
        "std": _json_scalar(numeric.std(ddof=1)) if len(numeric) > 1 else 0.0,
        "quantiles": {str(key): _json_scalar(value) for key, value in quantiles.items()},
        "zero_count": int(numeric.eq(0).sum()),
        "negative_count": int(numeric.lt(0).sum()),
        "decimal_scale": decimal_scale,
    }


def _column_profile(series: pd.Series, name: str, row_count: int) -> dict[str, Any]:
    non_null = series.dropna()
    strings = non_null.astype(str) if not non_null.empty else pd.Series(dtype="object")
    stripped = strings.str.strip() if not strings.empty else strings
    blank_count = int(stripped.eq("").sum()) if not stripped.empty else 0
    distinct = int(series.nunique(dropna=True))
    non_blank_count = max(0, int(non_null.shape[0]) - blank_count)
    uniqueness = (distinct / non_blank_count) if non_blank_count else 0.0
    name_hint = 1.0 if _KEY_NAME_RE.search(name) else 0.0
    completeness = (non_blank_count / row_count) if row_count else 0.0
    key_score = min(1.0, 0.58 * uniqueness + 0.27 * completeness + 0.15 * name_hint)
    numeric_ratio = _parseable_ratio(series, "numeric")
    datetime_ratio = 0.0
    if _DATE_NAME_RE.search(name) or (not stripped.empty and stripped.head(50).str.contains(r"[-/:]", regex=True).mean() >= 0.4):
        datetime_ratio = _parseable_ratio(series, "datetime")
    boolean_ratio = _parseable_ratio(series, "boolean")
    top_values = []
    for value, count in series.value_counts(dropna=False).head(8).items():
        top_values.append(
            {
                "value": _json_scalar(value),
                "count": int(count),
                "ratio": round(float(count / row_count), 4) if row_count else 0.0,
            }
        )
    lengths = stripped.str.len() if not stripped.empty else pd.Series(dtype="float64")
    return {
        "name": name,
        "physical_dtype": str(series.dtype),
        "row_count": row_count,
        "non_null_count": int(non_null.shape[0]),
        "null_count": int(series.isna().sum()),
        "blank_string_count": blank_count,
        "distinct_count": distinct,
        "uniqueness_ratio": round(uniqueness, 4),
        "duplicate_factor": round(non_blank_count / distinct, 4) if distinct else None,
        "key_likelihood": round(key_score, 4),
        "parseability": {
            "numeric": numeric_ratio,
            "datetime": datetime_ratio,
            "boolean": boolean_ratio,
        },
        "numeric_summary": _numeric_summary(series, numeric_ratio),
        "string_summary": {
            "min_length": int(lengths.min()) if not lengths.empty else None,
            "max_length": int(lengths.max()) if not lengths.empty else None,
            "trim_changed_count": int(strings.ne(stripped).sum()) if not strings.empty else 0,
            "casefold_collision_count": max(0, distinct - int(stripped.str.casefold().nunique())) if not stripped.empty else 0,
        },
        "ordered": {
            "ascending": bool(series.dropna().is_monotonic_increasing),
            "descending": bool(series.dropna().is_monotonic_decreasing),
        },
        "top_values": top_values,
    }


def _compound_key_profiles(frame: pd.DataFrame, column_profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = sorted(
        column_profiles,
        key=lambda item: float(item.get("key_likelihood") or 0),
        reverse=True,
    )
    candidate_names = [
        str(item["name"])
        for item in ranked[:8]
        if float(item.get("key_likelihood") or 0) >= 0.45
    ]
    result: list[dict[str, Any]] = []
    for width in (2, 3):
        for names in combinations(candidate_names, width):
            subset = frame[list(names)].dropna(how="any")
            non_null_rows = int(subset.shape[0])
            if not non_null_rows:
                continue
            distinct = int(subset.drop_duplicates().shape[0])
            uniqueness = distinct / non_null_rows
            result.append(
                {
                    "columns": list(names),
                    "width": width,
                    "non_null_rows": non_null_rows,
                    "distinct_count": distinct,
                    "uniqueness_ratio": round(uniqueness, 4),
                    "duplicate_factor": round(non_null_rows / distinct, 4) if distinct else None,
                    "null_row_count": int(frame.shape[0]) - non_null_rows,
                }
            )
    result.sort(key=lambda item: (-float(item["uniqueness_ratio"]), item["width"], item["columns"]))
    return result[:16]


def profile_csv(path: Path) -> dict[str, Any]:
    delimiter = "\t" if path.suffix.casefold() == ".tsv" else ","
    policy = {"encoding": "utf-8", "delimiter": delimiter,
              "type_inference": True, "default_na": True,
              "raw_sample": "CSV lexical strings before pandas inference; not inferred cell types"}
    raw_head = []
    header, raw_rows = [], []
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.reader(stream, delimiter=delimiter)
            header = next(rows, [])
            for _ in range(8):
                row = next(rows, None)
                if row is None:
                    break
                raw_rows.append(row)
                raw_head.append(dict(zip(header, row)))
        frame = pd.read_csv(path, sep=delimiter, low_memory=False)
    except Exception as exc:
        return {"path": str(path), "read_error": repr(exc), "parse_policy": policy,
                "raw_head": raw_head, "raw_columns": header, "raw_rows": raw_rows,
                "status": "read_failed"}
    row_count = int(frame.shape[0])
    head = frame.head(8).astype(object).where(pd.notna(frame.head(8)), None)
    profiles = [_column_profile(frame[column], str(column), row_count) for column in frame.columns]
    return {
        "schema_version": "dataflow.sdk_public_table_profile.v2",
        "path": str(path),
        "shape": [row_count, int(frame.shape[1])],
        "columns": [str(column) for column in frame.columns],
        "dtypes": {str(column): str(dtype) for column, dtype in frame.dtypes.items()},
        "head": head.to_dict(orient="records"),
        "raw_head": raw_head,
        **({"raw_columns": header, "raw_rows": raw_rows}
           if len(set(header)) != len(header) or any(len(row) != len(header) for row in raw_rows)
           else {}),
        "parse_policy": policy,
        "status": "read_complete",
        "null_counts": {str(column): int(value) for column, value in frame.isna().sum().items()},
        "blank_counts": {
            str(column): int(frame[column].dropna().astype(str).str.strip().eq("").sum())
            for column in frame.columns
        },
        "unique_counts": {str(column): int(frame[column].nunique(dropna=True)) for column in frame.columns},
        "duplicate_row_count": int(frame.duplicated().sum()),
        "memory_usage_bytes": int(frame.memory_usage(index=True, deep=True).sum()),
        "column_profiles": profiles,
        "compound_key_profiles": _compound_key_profiles(frame, profiles),
    }


def _column_map(profile: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("name") or "").casefold(): item
        for item in profile.get("column_profiles") or []
        if isinstance(item, dict) and item.get("name")
    }


def _task_column_mentions(task: str, columns: list[str]) -> set[str]:
    mentions: set[str] = set()
    for column in columns:
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", task, re.IGNORECASE):
            mentions.add(column.casefold())
    return mentions


def _relationship(
    *,
    left_name: str,
    right_name: str,
    left_column: str,
    right_column: str,
    left: pd.Series,
    right: pd.Series,
    left_profile: dict[str, Any],
    right_profile: dict[str, Any],
    left_table_profile: dict[str, Any] | None = None,
    right_table_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    left_norm = _normalized_text(left)
    right_norm = _normalized_text(right)
    left_counts = left_norm.value_counts()
    right_counts = right_norm.value_counts()
    overlap = left_counts.index.intersection(right_counts.index)
    estimated_rows = int(sum(int(left_counts[key]) * int(right_counts[key]) for key in overlap))
    left_distinct = int(left_counts.shape[0])
    right_distinct = int(right_counts.shape[0])
    overlap_count = int(overlap.shape[0])
    left_rows = int(left_profile.get("row_count") or 0)
    right_rows = int(right_profile.get("row_count") or 0)
    left_table = left_table_profile if isinstance(left_table_profile, dict) else {}
    right_table = right_table_profile if isinstance(right_table_profile, dict) else {}
    left_width = int(left_table.get("memory_usage_bytes") or 0) / max(1, left_rows)
    right_width = int(right_table.get("memory_usage_bytes") or 0) / max(1, right_rows)
    estimated_row_width = max(64.0, left_width + right_width)
    estimated_bytes = int(estimated_rows * estimated_row_width)
    return {
        "left_input": left_name,
        "right_input": right_name,
        "left_column": left_column,
        "right_column": right_column,
        "name_similarity": round(SequenceMatcher(None, left_column.casefold(), right_column.casefold()).ratio(), 4),
        "normalized_overlap_distinct": overlap_count,
        "left_overlap_coverage": round(overlap_count / left_distinct, 4) if left_distinct else 0.0,
        "right_overlap_coverage": round(overlap_count / right_distinct, 4) if right_distinct else 0.0,
        "left_rows": left_rows,
        "right_rows": right_rows,
        "left_distinct": left_distinct,
        "right_distinct": right_distinct,
        "left_key_likelihood": left_profile.get("key_likelihood"),
        "right_key_likelihood": right_profile.get("key_likelihood"),
        "left_unique": bool(left_distinct and left_distinct == len(left_norm)),
        "right_unique": bool(right_distinct and right_distinct == len(right_norm)),
        "estimated_inner_rows": estimated_rows,
        "estimated_materialized_bytes_lower_bound": estimated_bytes,
        "estimated_output_row_width_bytes": round(estimated_row_width, 2),
        "many_to_many": bool(
            estimated_rows > max(left_rows, right_rows) * 1.5
            and left_distinct < len(left_norm)
            and right_distinct < len(right_norm)
        ),
    }


def _cross_table_relationships(
    frames: list[tuple[str, pd.DataFrame]],
    profiles: list[dict[str, Any]],
    task_objective: str,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    profile_by_name = {name: profile for (name, _), profile in zip(frames, profiles)}
    all_columns = [str(column) for _, frame in frames for column in frame.columns]
    task_mentions = _task_column_mentions(task_objective or "", all_columns)
    explicit_pairs: set[tuple[str, str]] = set()
    for match in re.finditer(
        r"(?:based\s+on|through|using|on)\s+(?:the\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s+and\s+([A-Za-z_][A-Za-z0-9_.]*)\s+(?:columns?|fields?)",
        task_objective or "",
        re.IGNORECASE,
    ):
        explicit_pairs.add((match.group(1).casefold(), match.group(2).casefold()))
        explicit_pairs.add((match.group(2).casefold(), match.group(1).casefold()))
    for left_index, (left_name, left_frame) in enumerate(frames):
        left_columns = _column_map(profile_by_name[left_name])
        for right_name, right_frame in frames[left_index + 1 :]:
            right_columns = _column_map(profile_by_name[right_name])
            pair_names: set[tuple[str, str]] = set()
            for normalized in set(left_columns) & set(right_columns):
                pair_names.add((left_columns[normalized]["name"], right_columns[normalized]["name"]))
            left_ranked = sorted(left_columns.values(), key=lambda item: float(item.get("key_likelihood") or 0), reverse=True)[:8]
            right_ranked = sorted(right_columns.values(), key=lambda item: float(item.get("key_likelihood") or 0), reverse=True)[:8]
            for left_profile in left_ranked:
                for right_profile in right_ranked:
                    left_col = str(left_profile["name"])
                    right_col = str(right_profile["name"])
                    similarity = SequenceMatcher(None, left_col.casefold(), right_col.casefold()).ratio()
                    explicit_pair = (left_col.casefold(), right_col.casefold()) in explicit_pairs
                    if similarity >= 0.72 or explicit_pair:
                        pair_names.add((left_col, right_col))
                    elif (
                        float(left_profile.get("key_likelihood") or 0) >= 0.72
                        and float(right_profile.get("key_likelihood") or 0) >= 0.72
                    ):
                        # Semantic key discovery is allowed only among columns
                        # that independently look key-like. Value overlap below
                        # decides whether the pair survives.
                        relation = _relationship(
                            left_name=left_name,
                            right_name=right_name,
                            left_column=left_col,
                            right_column=right_col,
                            left=left_frame[left_col],
                            right=right_frame[right_col],
                            left_profile=left_profile,
                            right_profile=right_profile,
                            left_table_profile=profile_by_name[left_name],
                            right_table_profile=profile_by_name[right_name],
                        )
                        if max(relation["left_overlap_coverage"], relation["right_overlap_coverage"]) >= 0.7:
                            pair_names.add((left_col, right_col))
            for left_col, right_col in sorted(pair_names)[:24]:
                relation = _relationship(
                    left_name=left_name,
                    right_name=right_name,
                    left_column=left_col,
                    right_column=right_col,
                    left=left_frame[left_col],
                    right=right_frame[right_col],
                    left_profile=left_columns[left_col.casefold()],
                    right_profile=right_columns[right_col.casefold()],
                    left_table_profile=profile_by_name[left_name],
                    right_table_profile=profile_by_name[right_name],
                )
                if relation["normalized_overlap_distinct"] or left_col.casefold() == right_col.casefold():
                    candidates.append(relation)
    candidates.sort(
        key=lambda item: (
            0 if item["left_column"].casefold() in task_mentions and item["right_column"].casefold() in task_mentions else 1,
            -max(float(item["left_overlap_coverage"]), float(item["right_overlap_coverage"])),
            -float(item["name_similarity"]),
        )
    )
    return candidates[:80]


def build_public_profile(
    manifest: list[dict[str, Any]],
    *,
    task_objective: str = "",
) -> dict[str, Any]:
    profiles: list[dict[str, Any]] = []
    frames: list[tuple[str, pd.DataFrame]] = []
    csv_profiles: list[dict[str, Any]] = []
    for index, item in enumerate(manifest, start=1):
        path = Path(item["workspace_path"])
        suffix = path.suffix.lower()
        if suffix in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
            profile = profile_workbook(path, task_objective=task_objective)
            profile["input_index"] = int(item.get("input_index") or index)
            profile["input_name"] = f"input{profile['input_index']}"
            if isinstance(item.get("sheet_role_policy"), dict):
                profile["sheet_role_policy"] = item["sheet_role_policy"]
            profiles.append(profile)
            continue
        if suffix not in {".csv", ".tsv"}:
            profiles.append({"path": str(path), "suffix": suffix, "profile": "binary_or_unsupported_tabular"})
            continue
        profile = profile_csv(path)
        profile["input_index"] = int(item.get("input_index") or index)
        profile["input_name"] = f"input{profile['input_index']}"
        profiles.append(profile)
        if "read_error" in profile:
            continue
        try:
            frame = pd.read_csv(path, sep=profile["parse_policy"]["delimiter"], low_memory=False)
        except Exception:
            continue
        frames.append((profile["input_name"], frame))
        csv_profiles.append(profile)
    relationships = _cross_table_relationships(frames, csv_profiles, task_objective) if len(frames) > 1 else []
    return {
        "schema_version": "dataflow.sdk_public_data_profile.v2",
        "inputs": profiles,
        "cross_table_relationships": relationships,
        "profile_policy": {
            "source": "public_inputs_only",
            "gold_or_evaluator_used": False,
            "join_estimates": "normalized public value frequencies; advisory until task semantics bind a key",
        },
    }
