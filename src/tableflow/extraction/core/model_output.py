"""Tolerant transport parsing with typed, non-authoritative model metadata."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


def completion_usage(body: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize OpenAI-compatible usage without treating missing usage as free.

    Native protocols must first use the existing protocol adapter. Cached input
    is a subset of input here, not an additional token count or a price estimate.
    """
    raw = body.get('usage')
    raw = dict(raw) if isinstance(raw, Mapping) else {}

    def count(value):
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return int(value)
        return None

    def first(*values):
        return next((value for value in values if value is not None), None)

    inputs = count(first(raw.get('prompt_tokens'), raw.get('input_tokens')))
    outputs = count(first(raw.get('completion_tokens'), raw.get('output_tokens')))
    details = raw.get('prompt_tokens_details')
    details = details if isinstance(details, Mapping) else {}
    cached = count(first(details.get('cached_tokens'), raw.get('prompt_cache_hit_tokens')))
    total = count(raw.get('total_tokens'))
    return {
        'input_tokens': inputs or 0,
        'output_tokens': outputs or 0,
        'cached_input_tokens': cached or 0,
        'cached_input_known': cached is not None,
        'total_tokens': total if total is not None else (inputs or 0) + (outputs or 0),
        'usage_known': inputs is not None and outputs is not None,
        'raw': raw,
    }


def completion_response(body: Mapping[str, Any]) -> dict[str, Any]:
    """Read one already assembled completion; never repair or invent its text."""
    if not isinstance(body, Mapping):
        raise ValueError('Expected a completion object.')
    choices = body.get('choices')
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise ValueError('Completion is missing its first choice.')
    choice = choices[0]
    message = choice.get('message')
    if not isinstance(message, Mapping):
        raise ValueError('Completion is missing its assistant message.')
    content = message.get('content')
    if content is not None and not isinstance(content, str):
        raise ValueError('Expected text content from the compatible completion endpoint.')
    return {'content': content or '', 'finish_reason': choice.get('finish_reason'),
            'reported_model': body.get('model'), 'usage': completion_usage(body)}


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
