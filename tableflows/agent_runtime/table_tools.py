from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pandas as pd

from tableflows.contracts import OutputContract


FORBIDDEN_RUNTIME_PATTERNS = (
    "gold",
    "eval.py",
    "answer",
    "ground_truth",
    "hidden",
    "solution",
    "..",
    "http://",
    "https://",
    "requests",
    "urllib",
    "socket",
    "subprocess",
    "os.system",
    "shutil",
)


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return str(value)


def _truncate(value: Any, limit: int = 160) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[:limit] + f"...[{len(text) - limit} more]"


def _listify(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _quote_query_condition_columns(condition: str, columns: list[Any]) -> str:
    normalized = str(condition or "")
    for column in sorted([str(col) for col in columns], key=len, reverse=True):
        if not column or column.isidentifier() or f"`{column}`" in normalized:
            continue
        if column in normalized:
            normalized = normalized.replace(column, f"`{column}`")
    return normalized


class TableToolRuntime:
    """Public-input-only table tools for the interactive CSV agent prototype."""

    def __init__(self, work_dir: str | Path, *, temp_prefix: str = "_agent_temp") -> None:
        self.work_dir = Path(work_dir).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.temp_prefix = temp_prefix
        self.temp_counter = 0

    def _observation(
        self,
        tool: str,
        ok: bool,
        *,
        summary: str = "",
        data: dict[str, Any] | None = None,
        artifact_path: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        return {
            "tool": tool,
            "ok": ok,
            "summary": summary,
            "data": _jsonable(data or {}),
            "artifact_path": artifact_path,
            "error": error,
        }

    def _resolve_path(self, path: str | Path) -> Path:
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.work_dir / candidate
        resolved = candidate.resolve()
        try:
            resolved.relative_to(self.work_dir)
        except ValueError as exc:
            raise PermissionError(f"path is outside public work_dir: {path}") from exc
        lowered = str(resolved).lower()
        if any(pattern in lowered for pattern in ("gold", "eval.py", "ground_truth", "hidden")):
            raise PermissionError(f"forbidden benchmark-only path: {path}")
        return resolved

    def _read_csv(self, path: str | Path) -> pd.DataFrame:
        resolved = self._resolve_path(path)
        if not resolved.is_file():
            raise FileNotFoundError(str(path))
        return pd.read_csv(resolved)

    def _next_temp_path(self, label: str) -> Path:
        self.temp_counter += 1
        return self.work_dir / f"{self.temp_prefix}_{self.temp_counter:03d}_{label}.csv"

    def _compress_df(self, df: pd.DataFrame, *, n: int = 5) -> dict[str, Any]:
        head = []
        for row in df.head(n).to_dict(orient="records"):
            head.append({str(k): _truncate(v) for k, v in row.items()})
        return {
            "shape": [int(df.shape[0]), int(df.shape[1])],
            "columns": [str(col) for col in df.columns],
            "dtypes": {str(col): str(dtype) for col, dtype in df.dtypes.items()},
            "head": head,
            "null_counts": {str(col): int(df[col].isna().sum()) for col in df.columns},
            "unique_counts": {str(col): int(df[col].nunique(dropna=True)) for col in df.columns},
        }

    def _write_temp(self, df: pd.DataFrame, label: str) -> str:
        path = self._next_temp_path(label)
        df.to_csv(path, index=False)
        return path.name

    def list_input_files(self) -> dict[str, Any]:
        files = [
            path.name
            for path in sorted(self.work_dir.glob("*.csv"))
            if not path.name.startswith(self.temp_prefix) and path.name != "gt.csv"
        ]
        return self._observation("list_input_files", True, summary=f"{len(files)} input csv files", data={"files": files})

    def inspect_table(self, path: str) -> dict[str, Any]:
        try:
            df = self._read_csv(path)
            data = {"path": path, **self._compress_df(df, n=5)}
            return self._observation("inspect_table", True, summary=f"{path}: {df.shape[0]} rows x {df.shape[1]} cols", data=data)
        except Exception as exc:
            return self._observation("inspect_table", False, error=repr(exc))

    def preview_table(self, path: str, n: int = 10) -> dict[str, Any]:
        try:
            df = self._read_csv(path)
            n = max(1, min(int(n), 30))
            data = {"path": path, **self._compress_df(df, n=n)}
            return self._observation("preview_table", True, summary=f"{path}: preview {min(n, len(df))} rows", data=data)
        except Exception as exc:
            return self._observation("preview_table", False, error=repr(exc))

    def profile_columns(self, path: str) -> dict[str, Any]:
        try:
            df = self._read_csv(path)
            columns = []
            for col in df.columns:
                series = df[col]
                non_null = series.dropna()
                columns.append(
                    {
                        "name": str(col),
                        "dtype": str(series.dtype),
                        "nulls": int(series.isna().sum()),
                        "non_null": int(series.notna().sum()),
                        "unique": int(series.nunique(dropna=True)),
                        "unique_ratio": float(series.nunique(dropna=True) / max(len(series), 1)),
                        "sample_values": [_truncate(v, 80) for v in non_null.astype(str).head(5).tolist()],
                    }
                )
            return self._observation(
                "profile_columns",
                True,
                summary=f"{path}: profiled {len(columns)} columns",
                data={"path": path, "columns": [col["name"] for col in columns], "column_profiles": columns},
            )
        except Exception as exc:
            return self._observation("profile_columns", False, error=repr(exc))

    def column_stats(self, path: str, column: str) -> dict[str, Any]:
        try:
            df = self._read_csv(path)
            if column not in df.columns:
                raise KeyError(column)
            series = df[column]
            data: dict[str, Any] = {
                "path": path,
                "column": column,
                "dtype": str(series.dtype),
                "rows": int(len(series)),
                "nulls": int(series.isna().sum()),
                "non_null": int(series.notna().sum()),
                "unique": int(series.nunique(dropna=True)),
            }
            numeric = pd.to_numeric(series, errors="coerce")
            if numeric.notna().any():
                data["numeric"] = {
                    "min": float(numeric.min()),
                    "max": float(numeric.max()),
                    "mean": float(numeric.mean()),
                    "std_ddof0": float(numeric.std(ddof=0)),
                }
            return self._observation("column_stats", True, summary=f"{path}.{column}: stats collected", data=data)
        except Exception as exc:
            return self._observation("column_stats", False, error=repr(exc))

    def value_counts(self, path: str, column: str, top_k: int = 20) -> dict[str, Any]:
        try:
            df = self._read_csv(path)
            if column not in df.columns:
                raise KeyError(column)
            top_k = max(1, min(int(top_k), 100))
            counts = df[column].value_counts(dropna=False).head(top_k)
            values = [{"value": _truncate(idx), "count": int(count)} for idx, count in counts.items()]
            return self._observation(
                "value_counts",
                True,
                summary=f"{path}.{column}: top {len(values)} values",
                data={"path": path, "column": column, "top_k": top_k, "values": values},
            )
        except Exception as exc:
            return self._observation("value_counts", False, error=repr(exc))

    def infer_join_keys(self, left_path: str, right_path: str) -> dict[str, Any]:
        try:
            left = self._read_csv(left_path)
            right = self._read_csv(right_path)
            candidates: list[dict[str, Any]] = []
            for left_col in left.columns[:80]:
                left_values = set(left[left_col].dropna().astype(str).head(5000))
                if not left_values:
                    continue
                for right_col in right.columns[:80]:
                    same_name = str(left_col).lower() == str(right_col).lower()
                    if not same_name and str(left_col).lower().replace("_", "") != str(right_col).lower().replace("_", ""):
                        continue
                    right_values = set(right[right_col].dropna().astype(str).head(5000))
                    if not right_values:
                        continue
                    overlap = len(left_values & right_values)
                    overlap_ratio = overlap / max(min(len(left_values), len(right_values)), 1)
                    left_unique_ratio = float(left[left_col].nunique(dropna=True) / max(len(left), 1))
                    right_unique_ratio = float(right[right_col].nunique(dropna=True) / max(len(right), 1))
                    score = 0.55 * overlap_ratio + 0.25 * float(same_name) + 0.2 * min(left_unique_ratio, right_unique_ratio)
                    candidates.append(
                        {
                            "left_table": left_path,
                            "right_table": right_path,
                            "left_key": str(left_col),
                            "right_key": str(right_col),
                            "score": round(float(score), 4),
                            "overlap_ratio": round(float(overlap_ratio), 4),
                            "left_unique_ratio": round(left_unique_ratio, 4),
                            "right_unique_ratio": round(right_unique_ratio, 4),
                            "overlap_count": int(overlap),
                        }
                    )
            candidates.sort(key=lambda item: item["score"], reverse=True)
            return self._observation(
                "infer_join_keys",
                True,
                summary=f"{left_path} vs {right_path}: {len(candidates[:10])} join key candidates",
                data={"candidate_key_pairs": candidates[:10]},
            )
        except Exception as exc:
            return self._observation("infer_join_keys", False, error=repr(exc))

    def try_join(self, left_path: str, right_path: str, left_key: str | list[str], right_key: str | list[str], how: str = "inner") -> dict[str, Any]:
        try:
            left = self._read_csv(left_path)
            right = self._read_csv(right_path)
            left_keys = [str(key) for key in _listify(left_key)]
            right_keys = [str(key) for key in _listify(right_key)]
            if not left_keys or not right_keys or len(left_keys) != len(right_keys):
                raise ValueError("left_key and right_key must be non-empty and same length")
            merged = left.merge(right, left_on=left_keys, right_on=right_keys, how=how, indicator=False)
            left_tuples = set(map(tuple, left[left_keys].dropna().astype(str).to_numpy().tolist()))
            right_tuples = set(map(tuple, right[right_keys].dropna().astype(str).to_numpy().tolist()))
            left_unmatched = int((~left[left_keys].astype(str).apply(tuple, axis=1).isin(right_tuples)).sum())
            right_unmatched = int((~right[right_keys].astype(str).apply(tuple, axis=1).isin(left_tuples)).sum())
            artifact = self._write_temp(merged, "join")
            data = {
                "operation": {
                    "family": "join",
                    "left_path": left_path,
                    "right_path": right_path,
                    "left_key": left_keys,
                    "right_key": right_keys,
                    "how": how,
                    "artifact_path": artifact,
                },
                "left_rows": int(len(left)),
                "right_rows": int(len(right)),
                "join_rows": int(len(merged)),
                "left_unmatched_rows": left_unmatched,
                "right_unmatched_rows": right_unmatched,
                "columns": [str(col) for col in merged.columns],
                "preview": self._compress_df(merged, n=5),
            }
            return self._observation("try_join", True, summary=f"join produced {len(merged)} rows", data=data, artifact_path=artifact)
        except Exception as exc:
            return self._observation("try_join", False, error=repr(exc))

    def try_groupby(self, path_or_temp_table: str, keys: list[str], aggregations: list[dict[str, Any]]) -> dict[str, Any]:
        try:
            df = self._read_csv(path_or_temp_table)
            keys = [str(key) for key in keys]
            if not keys:
                raise ValueError("groupby keys are required")
            named_aggs: dict[str, tuple[str, str]] = {}
            fallback_aggs: dict[str, str] = {}
            normalized_aggs: list[dict[str, Any]] = []
            for agg in aggregations:
                column = str(agg.get("column") or "")
                func = str(agg.get("function") or agg.get("agg") or "count").lower()
                output_column = str(agg.get("output_column") or agg.get("name") or "")
                if func == "average":
                    func = "mean"
                if not column and func in {"count", "size"}:
                    column = keys[0]
                if not column:
                    raise ValueError(f"aggregation missing column: {agg}")
                if output_column:
                    named_aggs[output_column] = (column, func)
                else:
                    fallback_aggs[column] = func
                normalized_aggs.append({"column": column, "function": func, "output_column": output_column})
            if named_aggs:
                grouped = df.groupby(keys, dropna=False).agg(**named_aggs).reset_index()
            else:
                grouped = df.groupby(keys, dropna=False).agg(fallback_aggs).reset_index()
            artifact = self._write_temp(grouped, "groupby")
            data = {
                "operation": {
                    "family": "aggregation",
                    "source_path": path_or_temp_table,
                    "keys": keys,
                    "aggregations": normalized_aggs,
                    "artifact_path": artifact,
                },
                "input_rows": int(len(df)),
                "group_rows": int(len(grouped)),
                "columns": [str(col) for col in grouped.columns],
                "preview": self._compress_df(grouped, n=5),
            }
            return self._observation("try_groupby", True, summary=f"groupby produced {len(grouped)} groups", data=data, artifact_path=artifact)
        except Exception as exc:
            return self._observation("try_groupby", False, error=repr(exc))

    def try_sort(self, path_or_temp_table: str, keys: list[str], ascending: bool | list[bool] = True) -> dict[str, Any]:
        try:
            df = self._read_csv(path_or_temp_table)
            keys = [str(key) for key in keys]
            if not keys:
                raise ValueError("sort keys are required")
            ascending_values = [bool(value) for value in _listify(ascending)]
            if len(ascending_values) == 1 and len(keys) > 1:
                ascending_values = ascending_values * len(keys)
            sorted_df = df.sort_values(keys, ascending=ascending_values, kind="mergesort")
            artifact = self._write_temp(sorted_df, "sort")
            data = {
                "operation": {
                    "family": "sort",
                    "source_path": path_or_temp_table,
                    "keys": keys,
                    "ascending": ascending_values,
                    "artifact_path": artifact,
                },
                "rows": int(len(sorted_df)),
                "columns": [str(col) for col in sorted_df.columns],
                "preview": self._compress_df(sorted_df, n=5),
            }
            return self._observation("try_sort", True, summary=f"sorted {len(sorted_df)} rows by {keys}", data=data, artifact_path=artifact)
        except Exception as exc:
            return self._observation("try_sort", False, error=repr(exc))

    def try_filter(self, path_or_temp_table: str, condition: str) -> dict[str, Any]:
        try:
            if any(pattern in condition.lower() for pattern in FORBIDDEN_RUNTIME_PATTERNS):
                raise PermissionError("forbidden text in filter condition")
            df = self._read_csv(path_or_temp_table)
            normalized_condition = _quote_query_condition_columns(condition, [str(col) for col in df.columns])
            filtered = df.query(normalized_condition, engine="python")
            artifact = self._write_temp(filtered, "filter")
            data = {
                "operation": {
                    "family": "filter",
                    "source_path": path_or_temp_table,
                    "condition": normalized_condition,
                    "original_condition": condition,
                    "artifact_path": artifact,
                },
                "input_rows": int(len(df)),
                "output_rows": int(len(filtered)),
                "columns": [str(col) for col in filtered.columns],
                "preview": self._compress_df(filtered, n=5),
            }
            return self._observation("try_filter", True, summary=f"filter kept {len(filtered)}/{len(df)} rows", data=data, artifact_path=artifact)
        except Exception as exc:
            return self._observation("try_filter", False, error=repr(exc))

    def _mode_value(self, series: pd.Series, *, tie_policy: str = "first", dropna: bool = True) -> tuple[Any, bool, int]:
        values = series.dropna() if dropna else series
        if values.empty:
            return None, False, 0
        counts = values.value_counts(dropna=not dropna)
        if counts.empty:
            return None, False, 0
        max_count = int(counts.max())
        modes = counts[counts == max_count].index.tolist()
        ambiguous = len(modes) > 1
        if ambiguous and tie_policy == "ambiguous":
            return None, True, max_count
        if tie_policy == "min":
            try:
                return min(modes), ambiguous, max_count
            except Exception:
                return sorted([str(item) for item in modes])[0], ambiguous, max_count
        if tie_policy == "max":
            try:
                return max(modes), ambiguous, max_count
            except Exception:
                return sorted([str(item) for item in modes])[-1], ambiguous, max_count
        return modes[0], ambiguous, max_count

    def diagnose_groupwise_mode(
        self,
        table_ref: str,
        group_keys: list[str],
        value_column: str,
        dropna: bool = True,
        tie_policy: str = "first",
    ) -> dict[str, Any]:
        try:
            df = self._read_csv(table_ref)
            group_keys = [str(key) for key in group_keys]
            if not group_keys:
                raise ValueError("group_keys are required")
            missing = [col for col in [*group_keys, value_column] if col not in df.columns]
            if missing:
                raise KeyError(f"missing columns: {missing}")
            rows = []
            for key, group in df.groupby(group_keys, dropna=False, sort=False):
                key_values = _listify(key)
                value, ambiguous, count = self._mode_value(group[value_column], tie_policy=tie_policy, dropna=dropna)
                row = {group_keys[idx]: key_values[idx] for idx in range(len(group_keys))}
                row.update(
                    {
                        "mode_value": value,
                        "mode_count": count,
                        "group_size": int(len(group)),
                        "null_count": int(group[value_column].isna().sum()),
                        "ambiguous": bool(ambiguous),
                    }
                )
                rows.append(row)
            mode_df = pd.DataFrame(rows)
            artifact = self._write_temp(mode_df, "groupwise_mode")
            ambiguous_count = int(mode_df["ambiguous"].sum()) if "ambiguous" in mode_df.columns else 0
            null_groups = int((mode_df["null_count"] > 0).sum()) if "null_count" in mode_df.columns else 0
            data = {
                "operation": {
                    "family": "groupwise_mode_diagnostic",
                    "source_path": table_ref,
                    "group_keys": group_keys,
                    "value_column": value_column,
                    "dropna": bool(dropna),
                    "tie_policy": tie_policy,
                    "artifact_path": artifact,
                },
                "group_count": int(len(mode_df)),
                "ambiguous_groups": ambiguous_count,
                "null_groups": null_groups,
                "shape": [int(mode_df.shape[0]), int(mode_df.shape[1])],
                "columns": [str(col) for col in mode_df.columns],
                "preview": self._compress_df(mode_df, n=5),
            }
            return self._observation("diagnose_groupwise_mode", True, summary=f"groupwise mode produced {len(mode_df)} groups", data=data, artifact_path=artifact)
        except Exception as exc:
            return self._observation("diagnose_groupwise_mode", False, error=repr(exc))

    def apply_groupwise_mode_fill(
        self,
        table_ref: str,
        group_keys: list[str],
        target_column: str,
        tie_policy: str = "first",
        fallback_value: Any = None,
    ) -> dict[str, Any]:
        try:
            df = self._read_csv(table_ref)
            group_keys = [str(key) for key in group_keys]
            if not group_keys:
                raise ValueError("group_keys are required")
            missing = [col for col in [*group_keys, target_column] if col not in df.columns]
            if missing:
                raise KeyError(f"missing columns: {missing}")

            mode_by_group: dict[tuple[Any, ...], Any] = {}
            ambiguous_groups = 0
            for key, group in df.groupby(group_keys, dropna=False, sort=False):
                key_tuple = tuple(_listify(key))
                value, ambiguous, _count = self._mode_value(group[target_column], tie_policy=tie_policy, dropna=True)
                if ambiguous:
                    ambiguous_groups += 1
                mode_by_group[key_tuple] = fallback_value if value is None and fallback_value is not None else value

            before_null = int(df[target_column].isna().sum())
            filled = df.copy()

            def fill_value(row: pd.Series) -> Any:
                if pd.notna(row[target_column]):
                    return row[target_column]
                key_tuple = tuple(row[key] for key in group_keys)
                value = mode_by_group.get(key_tuple)
                if value is None and fallback_value is not None:
                    return fallback_value
                return value

            filled[target_column] = filled.apply(fill_value, axis=1)
            after_null = int(filled[target_column].isna().sum())
            artifact = self._write_temp(filled, "groupwise_mode_fill")
            data = {
                "operation": {
                    "family": "groupwise_mode_fill",
                    "source_path": table_ref,
                    "group_keys": group_keys,
                    "target_column": target_column,
                    "tie_policy": tie_policy,
                    "fallback_value": fallback_value,
                    "artifact_path": artifact,
                },
                "filled_count": int(before_null - after_null),
                "remaining_null_count": after_null,
                "ambiguous_groups": int(ambiguous_groups),
                "shape": [int(filled.shape[0]), int(filled.shape[1])],
                "columns": [str(col) for col in filled.columns],
                "preview": self._compress_df(filled, n=5),
            }
            return self._observation("apply_groupwise_mode_fill", True, summary=f"filled {before_null - after_null} nulls in {target_column}", data=data, artifact_path=artifact)
        except Exception as exc:
            return self._observation("apply_groupwise_mode_fill", False, error=repr(exc))

    def diagnose_mapping_coverage(self, left_ref: str, right_ref: str, left_key: str | list[str], right_key: str | list[str]) -> dict[str, Any]:
        try:
            left = self._read_csv(left_ref)
            right = self._read_csv(right_ref)
            left_keys = [str(key) for key in _listify(left_key)]
            right_keys = [str(key) for key in _listify(right_key)]
            if not left_keys or len(left_keys) != len(right_keys):
                raise ValueError("left_key/right_key must be same length")
            left_values = set(map(tuple, left[left_keys].dropna().astype(str).to_numpy().tolist()))
            right_values = set(map(tuple, right[right_keys].dropna().astype(str).to_numpy().tolist()))
            overlap = left_values & right_values
            right_dupes = int(right.duplicated(subset=right_keys, keep=False).sum())
            unmatched_left_mask = ~left[left_keys].astype(str).apply(tuple, axis=1).isin(right_values)
            data = {
                "operation": {
                    "family": "mapping_coverage_diagnostic",
                    "left_ref": left_ref,
                    "right_ref": right_ref,
                    "left_key": left_keys,
                    "right_key": right_keys,
                },
                "left_distinct": int(len(left_values)),
                "right_distinct": int(len(right_values)),
                "overlap_count": int(len(overlap)),
                "overlap_ratio": float(len(overlap) / max(len(left_values), 1)),
                "unmatched_left_count": int(unmatched_left_mask.sum()),
                "duplicate_right_key_count": right_dupes,
                "inferred_cardinality": "many_to_one" if right_dupes == 0 else "many_to_many_or_ambiguous",
                "recommended_join_how": "left",
                "left_only_examples": [list(item) for item in sorted(left_values - right_values)[:10]],
                "right_only_examples": [list(item) for item in sorted(right_values - left_values)[:10]],
            }
            return self._observation("diagnose_mapping_coverage", True, summary=f"mapping coverage overlap={data['overlap_ratio']:.3f}", data=data)
        except Exception as exc:
            return self._observation("diagnose_mapping_coverage", False, error=repr(exc))

    def compare_value_sets(self, left_ref: str, left_column: str, right_ref: str, right_column: str) -> dict[str, Any]:
        try:
            left = self._read_csv(left_ref)
            right = self._read_csv(right_ref)
            left_values = set(left[left_column].dropna().astype(str).tolist())
            right_values = set(right[right_column].dropna().astype(str).tolist())
            overlap = left_values & right_values
            data = {
                "operation": {
                    "family": "value_set_comparison",
                    "left_ref": left_ref,
                    "right_ref": right_ref,
                    "left_column": left_column,
                    "right_column": right_column,
                },
                "left_distinct": int(len(left_values)),
                "right_distinct": int(len(right_values)),
                "overlap_count": int(len(overlap)),
                "overlap_ratio": float(len(overlap) / max(min(len(left_values), len(right_values)), 1)),
                "left_only_examples": sorted(left_values - right_values)[:20],
                "right_only_examples": sorted(right_values - left_values)[:20],
            }
            return self._observation("compare_value_sets", True, summary=f"value set overlap={data['overlap_ratio']:.3f}", data=data)
        except Exception as exc:
            return self._observation("compare_value_sets", False, error=repr(exc))

    def diagnose_duplicates(self, table_ref: str, key_columns: list[str]) -> dict[str, Any]:
        try:
            df = self._read_csv(table_ref)
            key_columns = [str(col) for col in key_columns]
            if not key_columns:
                raise ValueError("key_columns are required")
            missing = [col for col in key_columns if col not in df.columns]
            if missing:
                raise KeyError(f"missing columns: {missing}")
            dup_mask = df.duplicated(subset=key_columns, keep=False)
            examples = df.loc[dup_mask, key_columns].head(20).to_dict(orient="records")
            distinct = int(df[key_columns].drop_duplicates().shape[0])
            data = {
                "operation": {
                    "family": "duplicate_key_diagnostic",
                    "source_path": table_ref,
                    "key_columns": key_columns,
                },
                "duplicate_count": int(dup_mask.sum()),
                "duplicate_examples": examples,
                "distinct_key_count": distinct,
                "row_count": int(len(df)),
                "uniqueness_ratio": float(distinct / max(len(df), 1)),
            }
            return self._observation("diagnose_duplicates", True, summary=f"{data['duplicate_count']} duplicate key rows", data=data)
        except Exception as exc:
            return self._observation("diagnose_duplicates", False, error=repr(exc))

    def run_python_cell(self, code: str, timeout: int = 20) -> dict[str, Any]:
        if len(code) > 2400:
            return self._observation(
                "run_python_cell",
                False,
                summary="blocked oversized Python cell",
                data={"code_chars": len(code), "max_code_chars": 2400},
                error="run_python_cell is limited to small exploratory snippets",
            )
        lowered = code.lower()
        blocked = [pattern for pattern in FORBIDDEN_RUNTIME_PATTERNS if pattern != ".." and pattern in lowered]
        parent_access_markers = ("../", "..\\", "path('..", 'path("..', "open('..", 'open("..')
        if any(marker in lowered for marker in parent_access_markers):
            blocked.append("..")
        if blocked:
            return self._observation(
                "run_python_cell",
                False,
                summary="blocked by public-input sandbox guard",
                data={"blocked_patterns": blocked, "code": code},
                error="forbidden runtime access",
            )
        self.temp_counter += 1
        script_name = f"{self.temp_prefix}_{self.temp_counter:03d}_cell.py"
        observation_name = f"{self.temp_prefix}_{self.temp_counter:03d}_cell_observation.json"
        result_name = f"{self.temp_prefix}_{self.temp_counter:03d}_cell_result.csv"
        script = self.work_dir / script_name
        cell_code = textwrap.indent(code.strip(), "    ")
        wrapped = "\n".join(
            [
                "import json",
                "from pathlib import Path",
                "import pandas as pd",
                "",
                'payload = {"artifact_path": None, "shape": None, "columns": [], "warnings": []}',
                "try:",
                cell_code,
                '    if "result" in globals() and isinstance(result, pd.DataFrame):',
                f"        result.to_csv({result_name!r}, index=False)",
                f"        payload['artifact_path'] = {result_name!r}",
                '        payload["shape"] = [int(result.shape[0]), int(result.shape[1])]',
                '        payload["columns"] = [str(col) for col in result.columns]',
                "except Exception as exc:",
                "    payload['error'] = repr(exc)",
                "    raise",
                "finally:",
                f"    Path({observation_name!r}).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')",
                "",
            ]
        )
        script.write_text(wrapped, encoding="utf-8", newline="\n")
        started = time.time()
        try:
            proc = subprocess.run(
                [sys.executable, script.name],
                cwd=str(self.work_dir),
                env={**os.environ, "PYTHONPATH": str(self.work_dir) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")},
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            proc = None
            timed_out = True
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
        else:
            stdout = proc.stdout
            stderr = proc.stderr
        observation_path = self.work_dir / observation_name
        payload = json.loads(observation_path.read_text(encoding="utf-8")) if observation_path.is_file() else {}
        artifact = payload.get("artifact_path")
        ok = bool(proc is not None and proc.returncode == 0 and not timed_out)
        data = {
            "code": code,
            "returncode": None if proc is None else proc.returncode,
            "timed_out": timed_out,
            "elapsed_sec": time.time() - started,
            "stdout_tail": _truncate(stdout, 1000),
            "stderr_tail": _truncate(stderr, 1000),
            **payload,
        }
        return self._observation(
            "run_python_cell",
            ok,
            summary="python cell executed" if ok else "python cell failed",
            data=data,
            artifact_path=artifact,
            error=None if ok else data.get("error") or data.get("stderr_tail"),
        )

    def validate_intermediate(self, path_or_temp_table: str, required_columns: list[str] | None = None) -> dict[str, Any]:
        try:
            df = self._read_csv(path_or_temp_table)
            required_columns = [str(col) for col in (required_columns or [])]
            missing = [col for col in required_columns if col not in df.columns]
            data = {
                "path": path_or_temp_table,
                "shape": [int(df.shape[0]), int(df.shape[1])],
                "columns": [str(col) for col in df.columns],
                "required_columns": required_columns,
                "missing_columns": missing,
            }
            return self._observation(
                "validate_intermediate",
                not missing,
                summary="intermediate validation passed" if not missing else f"missing columns: {missing}",
                data=data,
            )
        except Exception as exc:
            return self._observation("validate_intermediate", False, error=repr(exc))

    def save_final_output(self, df: pd.DataFrame | str, output_path: str = "gt.csv") -> dict[str, Any]:
        try:
            if isinstance(df, pd.DataFrame):
                output_df = df
                source_path = None
            else:
                source_path = df
                output_df = self._read_csv(df)
            resolved = self._resolve_path(output_path)
            output_df.to_csv(resolved, index=False)
            data = {"source_path": source_path, "output_path": resolved.name, **self._compress_df(output_df, n=5)}
            return self._observation("save_final_output", True, summary=f"saved {resolved.name}", data=data, artifact_path=resolved.name)
        except Exception as exc:
            return self._observation("save_final_output", False, error=repr(exc))

    def check_final_schema(self, output_path: str, output_contract: OutputContract) -> dict[str, Any]:
        try:
            df = self._read_csv(output_path)
            expected = list(output_contract.expected_columns or [])
            if output_contract.projection_contract and output_contract.projection_contract.expected_columns:
                expected = list(output_contract.projection_contract.expected_columns)
            actual = [str(col) for col in df.columns]
            missing = [col for col in expected if col not in actual]
            extra = [col for col in actual if col not in expected] if expected and not output_contract.allowed_extra_columns else []
            order_ok = True
            if expected and (output_contract.exact_column_order or (output_contract.projection_contract and output_contract.projection_contract.exact_order)):
                order_ok = actual == expected
            ok = not missing and not extra and order_ok
            data = {
                "output_path": output_path,
                "expected_columns": expected,
                "actual_columns": actual,
                "missing_columns": missing,
                "extra_columns": extra,
                "order_ok": order_ok,
            }
            return self._observation("check_final_schema", ok, summary="final schema passed" if ok else "final schema mismatch", data=data)
        except Exception as exc:
            return self._observation("check_final_schema", False, error=repr(exc))
