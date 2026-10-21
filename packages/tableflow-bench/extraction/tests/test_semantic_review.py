"""Conditional review uses public evidence, accounts for calls and retains valid work."""

import json
from unittest.mock import patch

import pytest
import requests

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig


def reply(sql, **extra):
    return {'content': json.dumps({'sql': sql, **extra}),
            'usage': {'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12}}


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'data.csv'
    path.write_text('col_1,col_2\n1,20\n2,40\n', encoding='utf-8')
    return {'name': 'data', 'type': 'csv', 'connection_config': {
        'file_path': str(path), 'table_name': 'data'}}


def test_review_corrects_a_binding_with_one_additional_accounted_request(source):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_semantic_review=True))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline')), \
            patch.object(agent, '_chat', side_effect=[reply('SELECT col_1 AS value FROM data'),
                reply('SELECT col_2 AS value FROM data', decision='revise', issue='col_1 is the row identifier.')]) as chat:
        result = agent.run(question='List the recorded values.', datasource_specs=[source], required_columns=['value'])
    assert result['query_result_data']['data'] == [{'value': 20}, {'value': 40}]
    assert result['sdk_num_turns'] == 2 and result['llm_input_tokens'] == 20
    assert chat.call_count == 2 and chat.call_args.kwargs == {'max_tokens': 1800}
    packet = json.loads(chat.call_args.args[0][1]['content'])
    assert packet['current_rows_preview'] == [{'value': 1}, {'value': 2}]
    assert packet['observed_profiles'][0]['values'][1] == ['col_2', 2, 2, ['20', '40']]
    assert result['semantic_review_history'][0]['outcome'] == 'revised'


@pytest.mark.parametrize('proposal', [
    reply('SELECT missing AS value FROM data', decision='revise', issue='Try the other column.'),
    reply('DELETE FROM data', decision='revise', issue='Try changing rows.'),
    reply('SELECT col_2 AS wrong_alias FROM data', decision='revise', issue='Change the binding.'),
    reply('SELECT col_2 AS value FROM data WHERE false', decision='revise', issue='Change the filter.'),
    {'content': 'Invalid reviewer output', 'usage': {'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12}},
])
def test_failed_review_preserves_success_and_accounts_for_attempt(source, proposal):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_semantic_review=True))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline')), \
            patch.object(agent, '_chat', side_effect=[reply('SELECT col_1 AS value FROM data'), proposal]):
        result = agent.run(question='List values.', datasource_specs=[source], required_columns=['value'])
    assert result['success'] and result['last_sql'] == 'SELECT col_1 AS value FROM data'
    assert result['query_result_data']['data'] == [{'value': 1}, {'value': 2}]
    assert not result['semantic_review_history'][0]['accepted']
    assert result['sdk_num_turns'] == 2


def test_clear_schema_skips_review(tmp_path):
    path = tmp_path / 'sales.csv'
    path.write_text('label,amount\nA,20\n', encoding='utf-8')
    spec = {'name': 'sales', 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': 'sales'}}
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_semantic_review=True))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline')), \
            patch.object(agent, '_chat', return_value=reply('SELECT label,amount FROM sales')) as chat:
        result = agent.run(question='List sales labels and amounts.', datasource_specs=[spec],
                           required_columns=['label', 'amount'])
    assert chat.call_count == 1 and result['sdk_num_turns'] == 1
    assert result['semantic_review_history'] == []


def test_review_reuses_initial_samples_without_reading_source_again(source):
    from tableflow.extraction.tools.core_tools import CoreToolContext
    ctx = CoreToolContext(question='List values.', datasource_specs=[source], required_columns=['value'])
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_context_mode='off', fast_semantic_review=True))
    with patch('tableflow.extraction.tools.core_tools.load_native_tables', side_effect=AssertionError('Repeated read')), \
            patch.object(agent, '_chat', side_effect=[reply('SELECT col_1 AS value FROM data'),
                reply('SELECT col_1 AS value FROM data', decision='keep')]):
        result = agent.run(question=ctx.question, runtime=ctx)
    assert result['success'] and result['sdk_num_turns'] == 2


def test_cached_sample_is_bounded_and_does_not_claim_full_coverage(tmp_path):
    from tableflow.extraction.tools.core_tools import CoreToolContext
    path = tmp_path / 'large.csv'
    path.write_text('value\n' + '\n'.join(str(i) for i in range(200)), encoding='utf-8')
    ctx = CoreToolContext(question='List values.', datasource_specs=[{'name': 'large', 'type': 'csv',
        'connection_config': {'file_path': str(path), 'table_name': 'large'}}])
    assert len(ctx.profile_samples['large']) == 128
    profile = ctx.measured_profiles()[0]
    assert profile['sample_rows'] == 128 and not profile['complete']


def test_optional_review_timeout_retains_answer_and_marks_unknown_usage(source):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_semantic_review=True))
    with patch.object(agent, '_chat', side_effect=[reply('SELECT col_2 AS value FROM data'),
                                                  requests.ReadTimeout('review timeout')]):
        result = agent.run(question='List recorded values.', datasource_specs=[source], required_columns=['value'])
    assert result['success'] and result['query_result_data']['data'] == [{'value': 20}, {'value': 40}]
    assert result['semantic_review_history'][0]['outcome'] == 'transport_failure_kept'
    assert result['sdk_num_turns'] == 2 and not result['llm_usage_complete']
    assert result['llm_input_tokens'] == 10


def test_request_timeout_is_explicit_and_keeps_product_default():
    agent = OpenAISQLAgent(ExtractionConfig(), api_base='http://offline.invalid', api_key='offline')
    with patch('requests.post') as transport:
        transport.return_value.status_code = 200
        transport.return_value.json.return_value = {'choices': [{'message': {'content': '{"sql":"SELECT 1"}'}}]}
        agent._chat([{'role': 'user', 'content': 'test'}])
    assert transport.call_args.kwargs['timeout'] == (15, 90)
    with pytest.raises(ValueError, match='positive'):
        from tableflow.extraction import ExtractionEntry
        ExtractionEntry(fast_request_timeout_seconds=0)
