"""Unified DataFrame profiling used by all three SDK modules."""

from __future__ import annotations

from typing import Any

import pandas as pd


def profile_dataframe(
    df: pd.DataFrame,
    sample_rows: int = 5,
    include_head: bool = False,
) -> dict[str, Any]:
    """Return a schema summary of a DataFrame.

    Output per column: name, dtype, non_null, nulls, unique, sample_values,
    and min/max/mean for numeric columns. Optionally includes a head preview.
    """
    columns: list[dict[str, Any]] = []
    for col in df.columns:
        series = df[col]
        record: dict[str, Any] = {
            "name": str(col),
            "dtype": str(series.dtype),
            "non_null": int(series.notna().sum()),
            "nulls": int(series.isna().sum()),
            "unique": int(series.nunique(dropna=True)) if len(df) else 0,
        }
        if pd.api.types.is_numeric_dtype(series) and series.notna().any():
            record["min"] = float(series.min())
            record["max"] = float(series.max())
            record["mean"] = round(float(series.mean()), 4)
        if sample_rows > 0:
            sample = series.dropna().head(sample_rows).tolist()
            record["sample_values"] = [
                v.item() if hasattr(v, "item") else v for v in sample
            ]
        columns.append(record)

    result: dict[str, Any] = {"rows": int(len(df)), "columns": columns}
    if include_head:
        result["head"] = df.head(sample_rows).astype(str).to_dict(orient="records")
    return result
