"""Tolerant transport parsing with typed, non-authoritative model metadata."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


def json_object(content: Any) -> dict[str, Any]:
    if isinstance(content, Mapping):
        return dict(content)
    text = str(content or '').strip()
    decoder = json.JSONDecoder()
    # Read one object, rather than greedily joining it with trailing examples.
    for offset, char in enumerate(text):
        if char != '{':
            continue
        try:
            value, _ = decoder.raw_decode(text, offset)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError('Model did not return a valid JSON action object.')


def generation_plan(payload: Mapping[str, Any]) -> dict[str, Any]:
    def sequence(value: Any) -> list:
        if isinstance(value, str):
            return [value] if value.strip() else []
        if isinstance(value, Mapping):
            return [dict(value)]
        return list(value) if isinstance(value, (list, tuple)) else []

    bindings = payload.get('column_bindings')
    if isinstance(bindings, Mapping):
        bindings = dict(bindings)
    else:
        normalized = {}
        for row in bindings if isinstance(bindings, list) else []:
            if not isinstance(row, Mapping):
                continue
            alias = row.get('alias') or row.get('output') or row.get('required_column')
            column = row.get('source') or row.get('column') or row.get('physical_column')
            if isinstance(alias, str) and isinstance(column, str):
                table = row.get('table')
                normalized[alias] = f'{table}.{column}' if table and '.' not in column else column
        bindings = normalized
    return {
        'selected_tables': [str(value) for value in sequence(payload.get('selected_tables')) if isinstance(value, str)],
        'column_bindings': bindings,
        'join_keys': sequence(payload.get('join_keys')),
        'confidence': payload.get('confidence'),
    }
