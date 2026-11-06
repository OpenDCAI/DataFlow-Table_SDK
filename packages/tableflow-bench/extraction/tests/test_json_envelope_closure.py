"""Optional serialization recovery never supplies missing values or SQL text."""

import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location('envelope_closure_test', ROOT / 'src/tableflow/extraction/core/model_output.py')
output = importlib.util.module_from_spec(spec)
spec.loader.exec_module(output)


def completion(content, known=True):
    body = {'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]}
    if known:
        body['usage'] = {'prompt_tokens': 10, 'completion_tokens': 5}
    return body


@pytest.mark.parametrize('sql', ["SELECT 1", "SELECT '{x}' AS value", 'SELECT "name" FROM t',
    "SELECT 'escaped\\value'", "SELECT '} {'", "SELECT 'a''b'", 'SELECT 1 -- { comment }',
    "SELECT '\"}\\{' AS value"])
@pytest.mark.parametrize('missing', [1, 2])
def test_complete_sql_value_is_preserved_exactly(sql, missing):
    expected = {'action': 'submit_sql', 'arguments': {'sql': sql}}
    encoded = json.dumps(expected, ensure_ascii=False)
    result, count = output._close_complete_object_values(encoded[:-missing])
    assert result == expected and result['arguments']['sql'].encode() == sql.encode()
    assert count == missing


@pytest.mark.parametrize('text', [
        '{"sql":"SELECT', '{"sql":', '{"sql":"SELECT 1",',
    '{"sql":"SELECT 1"',
])
def test_strict_default_still_rejects_incomplete_responses(text):
    with pytest.raises(output.StructuredOutputError):
        output.request_json_completion(lambda *a: completion(text), [], max_tokens=500)


@pytest.mark.parametrize('text', [
    '{"sql":"SELECT', '{"sql":"SELECT \\"', '{"sql":', '{"sql":"SELECT 1",',
    '{"sql":1', '{"sql":tru', '{"sql":null', '{"sql":[]', '{"sql":["x"',
    '{"sql":"bad\nnewline"', '{"sql":"x","sql":"y"', '{"sql":"x"]',
    '{"sql":{"x":NaN}', '{"sql":"x"}\n{"sql":"y"',
])
def test_ambiguous_values_arrays_duplicate_fields_or_syntax_are_not_repaired(text):
    with pytest.raises(ValueError):
        output._close_complete_object_values(text)


def test_opt_in_recovery_is_accounted_and_does_not_make_another_model_call():
    calls = []
    def request(messages, limit):
        calls.append(limit)
        return completion('{"action":"submit_sql","arguments":{"sql":"SELECT 1"')
    value, reply = output.request_json_completion(request, [], max_tokens=500, allow_eof_object_closure=True)
    assert value['arguments']['sql'] == 'SELECT 1' and calls == [500]
    assert reply['usage']['json_object_closures'] == 2 and reply['usage']['input_tokens'] == 10
    assert reply['content'].endswith('"') and not reply['content'].endswith('}')


def test_unknown_usage_cannot_be_hidden_by_serialization_recovery():
    calls = []
    def request(*args):
        calls.append(True)
        return completion('{"sql":"SELECT 1"', known=False)
    with pytest.raises(output.StructuredOutputError):
        output.request_json_completion(request, [], max_tokens=500, allow_eof_object_closure=True)
    assert len(calls) == 1


def test_restored_envelope_still_must_pass_the_callers_action_validator():
    calls = []
    def request(*args):
        calls.append(True)
        return completion('{"action":"unavailable","arguments":{"sql":"SELECT 1"')
    def reject(payload):
        raise ValueError('Action is not allowed.')
    with pytest.raises(output.StructuredOutputError) as error:
        output.request_json_completion(request, [], max_tokens=500, validate=reject, allow_eof_object_closure=True)
    assert len(calls) == 2 and error.value.category == 'schema_validation'
    assert error.value.usage['input_tokens'] == 20 and error.value.usage['json_object_closures'] == 4


@pytest.mark.parametrize('value', ['false', 'true', 1, 0, None])
def test_policy_must_be_an_explicit_boolean(value):
    with pytest.raises(ValueError, match='boolean'):
        output.request_json_completion(lambda *a: pytest.fail('No request expected'), [], max_tokens=500,
                                       allow_eof_object_closure=value)
