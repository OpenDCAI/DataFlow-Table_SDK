"""Tolerant transport parsing with typed, non-authoritative model metadata."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Callable, Sequence


class StructuredOutputError(ValueError):
    """Accounted model-format failure, distinct from transport/budget exceptions."""

    def __init__(self, usages, finish_reason, *, category='json_content'):
        super().__init__('Model did not return a valid JSON action object.')
        self.usage = combine_completion_usage(usages)
        self.finish_reason = finish_reason
        self.category = category


def combine_completion_usage(rows):
    rows = list(rows)
    if not rows:
        raise ValueError('At least one completion usage record is required.')
    closures = sum(row.get('json_object_closures', 0) for row in rows)
    return {**rows[-1],
            **{key: sum(row[key] for row in rows) for key in
               ('input_tokens', 'output_tokens', 'cached_input_tokens', 'total_tokens')},
            'usage_known': all(row['usage_known'] for row in rows),
            'cached_input_known': all(row['cached_input_known'] for row in rows),
            'attempt_usage': [row['raw'] for row in rows],
            **({'json_object_closures': closures} if closures else {})}


def _close_complete_object_values(content: str) -> tuple[dict[str, Any], int]:
    """Experimental EOF-only envelope closure; never complete a value or a field."""
    text = content.strip()
    start = text.find('{')
    if start < 0 or not text.endswith(('"', '}')):
        raise ValueError('Not a complete value at an object boundary.')
    try:
        json.JSONDecoder().raw_decode(text, start)
    except json.JSONDecodeError as error:
        if error.pos != len(text) or error.msg != "Expecting ',' delimiter":
            raise ValueError('The error is not missing object closure at EOF.') from error
    else:
        raise ValueError('The object already parses; closure is not needed.')
    stack, quoted, escaped = [], False, False
    for character in text[start:]:
        if quoted:
            if escaped:
                escaped = False
            elif character == '\\':
                escaped = True
            elif character == '"':
                quoted = False
        elif character == '"':
            quoted = True
        elif character in '{[':
            stack.append(character)
        elif character in '}]':
            expected = '{' if character == '}' else '['
            if not stack or stack.pop() != expected:
                raise ValueError('Mismatched JSON containers.')
    if quoted or not stack or len(stack) > 16 or any(value != '{' for value in stack):
        raise ValueError('An unfinished value or non-object container cannot be restored.')
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate fields make envelope restoration ambiguous.')
            result[key] = value
        return result
    def reject_constant(value):
        raise ValueError('Non-finite constants are not valid JSON values.')
    return json.loads(text[start:] + '}' * len(stack), object_pairs_hook=unique_object,
                      parse_constant=reject_constant), len(stack)


def request_json_completion(
    request: Callable, messages: Sequence[Mapping[str, Any]], *, max_tokens: int | None,
    retry_max_tokens: int | None = None,
    validate: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    allow_eof_object_closure: bool = False,
):
    """At most one format retry through the caller's existing accounted transport.

    Only an explicit length finish can widen a configured output window.
    None preserves a caller's provider-default policy, without inventing a cap.
    Transport and call-budget exceptions propagate; incomplete SQL is never
    completed locally. Missing billed usage prevents automatic retry.
    """
    if type(allow_eof_object_closure) is not bool:
        raise ValueError('The experimental EOF closure policy must be an explicit boolean.')
    if (max_tokens is not None and (type(max_tokens) is not int or max_tokens <= 0)) or (
        retry_max_tokens is not None and (type(retry_max_tokens) is not int or retry_max_tokens <= 0)
    ):
        raise ValueError('Positive integer output limits are required.')
    attempts, outgoing, limit = [], list(messages), max_tokens
    for attempt in range(2):
        category = 'json_content'
        try:
            body = request(outgoing, limit)
        except Exception as error:
            if attempts:
                error.previous_completion_usage = combine_completion_usage(attempts)
            raise
        try:
            if isinstance(body, Mapping) and body.get('error'):
                raise ValueError('Completion endpoint returned an error envelope.')
            reply = completion_response(body)
        except ValueError as error:
            usage = completion_usage(body) if isinstance(body, Mapping) else completion_usage({})
            raise StructuredOutputError([*attempts, usage], None, category='completion_envelope') from error
        attempts.append(reply['usage'])
        try:
            # Do not salvage a nested object from an unfinished outer command.
            try:
                payload = json_object(reply['content'], first_object_only=True)
            except ValueError:
                if not allow_eof_object_closure or not reply['usage']['usage_known']:
                    raise
                payload, closures = _close_complete_object_values(reply['content'])
                reply['usage']['json_object_closures'] = closures
            if validate is not None:
                category = 'schema_validation'
                payload = validate(payload)
        except ValueError as error:
            if attempt == 1 or not reply['usage']['usage_known']:
                raise StructuredOutputError(attempts, reply['finish_reason'], category=category) from error
            if reply['finish_reason'] == 'length' and max_tokens is not None and retry_max_tokens is not None:
                limit = max(max_tokens, retry_max_tokens)
            correction = (
                'Return the complete JSON object only. No prose or Markdown. '
                'Do not omit its closing quotes or delimiters. '
                'Obey all required fields and allowed actions in the original request.')
            if category == 'schema_validation':
                correction += ' Validation issue: ' + str(error)[:500]
            outgoing = [*messages, {'role': 'user', 'content': correction}]
            continue
        return payload, {**reply, 'usage': combine_completion_usage(attempts),
                         'protocol_attempts': len(attempts)}
    raise AssertionError('Bounded format recovery unexpectedly ended.')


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


def json_object(content: Any, *, first_object_only: bool = False) -> dict[str, Any]:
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
            if first_object_only:
                break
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
