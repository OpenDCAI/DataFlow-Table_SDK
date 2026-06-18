"""
Schema utilities for the Analysis module.
Provides schema extraction, formatting, and enhanced data profiling.
"""

import json
from typing import Any, Dict, List

import pandas as pd


def get_schema(df: pd.DataFrame) -> List[Dict[str, Any]]:
    """
    Extract schema from a DataFrame.

    Args:
        df: Input DataFrame.

    Returns:
        List of dicts, each with "name", "dtype", "nullable", "nunique", "missing_rate".
    """
    schema = []
    for col in df.columns:
        dtype = str(df[col].dtype)
        missing_rate = float(df[col].isna().mean())
        nullable = bool(df[col].isna().any())
        # Handle unhashable types (list, dict) gracefully
        try:
            nunique = int(df[col].nunique())
        except TypeError:
            nunique = -1  # indicates unhashable type
        sample_values = []
        for val in df[col].dropna().head(5):
            try:
                hash(val)
                sample_values.append(val)
            except TypeError:
                sample_values.append(repr(val)[:50])
        schema.append({
            "name": col,
            "dtype": dtype,
            "nullable": nullable,
            "nunique": nunique,
            "missing_rate": missing_rate,
            "sample_values": sample_values,
        })
    return schema


def schema_to_str(schema: List[Dict[str, Any]]) -> str:
    """
    Convert schema list to a human-readable string for LLM prompts.

    Args:
        schema: List of column dicts from get_schema().
               Supports partial dicts (e.g., DB columns with only name/type).

    Returns:
        Multi-line string representation.
    """
    lines = []
    for col in schema:
        nunique = col.get("nunique")
        sample_values = col.get("sample_values", [])
        if nunique is not None and "dtype" in col:
            nunique_str = (
                f"{nunique} unique"
                if nunique <= 20
                else f"{nunique} unique (sampled)"
            )
            sample_str = ""
            if sample_values:
                samples = sample_values[:5]
                sample_str = f", samples: {samples}"
            lines.append(
                f"  - {col['name']}: {col['dtype']}, "
                f"{nunique_str}, "
                f"missing: {col.get('missing_rate', 0):.1%}"
                f"{sample_str}"
            )
        else:
            # Partial schema (e.g., DB columns: name + type only)
            col_type = col.get("type", col.get("dtype", "UNKNOWN"))
            lines.append(f"  - {col['name']}: {col_type}")
    return "\n".join(lines) if lines else "(empty schema)"


def get_enhanced_data_profile(df: pd.DataFrame) -> str:
    """
    Generate an enhanced data profile as a JSON string.
    Includes richer statistics than basic profiling.

    Args:
        df: Input DataFrame.

    Returns:
        JSON string with detailed statistics.
    """
    profile = {
        "n_rows": len(df),
        "n_columns": len(df.columns),
        "column_names": df.columns.tolist(),
        "dtypes": {col: str(dtype) for col, dtype in df.dtypes.items()},
        "missing_rates": {
            col: float(df[col].isna().mean())
            for col in df.columns
        },
        "numeric_columns": [],
        "categorical_columns": [],
        "datetime_columns": [],
    }

    for col in df.columns:
        if pd.api.types.is_numeric_dtype(df[col]):
            profile["numeric_columns"].append(col)
        elif pd.api.types.is_datetime64_any_dtype(df[col]):
            profile["datetime_columns"].append(col)
        else:
            profile["categorical_columns"].append(col)

    return json.dumps(profile, ensure_ascii=False, indent=2)
