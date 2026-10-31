import pytest

from analyze_proposal_influence import production_body


def test_production_parser_accepts_existing_fences_and_reasoning_prefix_without_sql_repair():
    body = {'choices': [{'finish_reason': 'stop', 'message': {
        'content': 'Planning text.\n```json\n{"sql":"SELECT id FROM base"}\n```'}}]}
    normalized = production_body(body, ['id'])
    assert normalized['choices'][0]['message']['content'] == '{"sql": "SELECT id FROM base"}'
    assert body['choices'][0]['message']['content'].startswith('Planning text.')


def test_truncated_response_is_not_salvaged_by_parser():
    body = {'choices': [{'finish_reason': 'length', 'message': {'content': '{"sql":"select 1"}'}}]}
    with pytest.raises(ValueError, match='Truncation'):
        production_body(body, [])
