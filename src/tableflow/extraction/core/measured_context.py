"""Observed column distributions, without assigning anonymous fields a meaning."""

from __future__ import annotations

import math

import pandas as pd


def observed_integer_sequence(series, limit: int = 128) -> dict | None:
    values = series.iloc[:max(0, limit)].dropna()
    if len(values) < 3 or pd.api.types.is_bool_dtype(values.dtype):
        return None
    numeric = pd.to_numeric(values.astype(str), errors='coerce')
    if numeric.isna().any() or any(not math.isfinite(value) or value != int(value) for value in numeric):
        return None
    integers = [int(value) for value in numeric]
    steps = {right - left for left, right in zip(integers, integers[1:])}
    if len(steps) == 1 and next(iter(steps)) in {-1, 1}:
        return {'step': next(iter(steps)), 'observed_values': len(integers)}
    return None


def column_measurements(frame: pd.DataFrame, limit: int = 128) -> dict:
    sample = frame.iloc[:max(0, limit)]
    columns = []
    for name in sample.columns:
        values = sample[name].dropna()
        item = {'column': str(name), 'non_null': len(values),
                'distinct': int(values.astype(str).nunique())}
        sequence = observed_integer_sequence(sample[name], limit)
        if sequence:
            item['observed_integer_sequence'] = sequence
        if len(values) and not pd.api.types.is_bool_dtype(values.dtype):
            numeric = pd.to_numeric(values.astype(str), errors='coerce')
            if numeric.notna().all():
                low, high = numeric.min(), numeric.max()
                if math.isfinite(low) and math.isfinite(high):
                    item['numeric_range'] = [str(low), str(high)]
        columns.append(item)
    return {'sample_rows': len(sample), 'complete': len(sample) == len(frame), 'columns': columns}
