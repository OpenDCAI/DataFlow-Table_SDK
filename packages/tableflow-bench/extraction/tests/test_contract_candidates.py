"""Grounded expression alternatives must be bounded, atomic and executable."""

import json
from unittest.mock import patch

import pytest

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.contract_candidates import apply_documented_edits, requirement_texts, review_reasons
from tableflow.extraction.tools.core_tools import CoreToolContext


RULE = 'For active orders use the full amount without a discount.'
SQL = 'SELECT SUM(CASE WHEN active=1 THEN amount*0.5 ELSE 0 END) AS total FROM orders'
EDIT = {'before': 'amount*0.5', 'after': 'amount', 'requirement_quote': RULE}


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


def test_requirements_come_from_question_and_descriptions_not_sql_proposals():
    doc = json.dumps({'description': RULE, 'untrusted_sql_proposal': 'Invent an unsupported special-case business rule.',
                      'models': [{'columns': [{'description': 'Always preserve the original order amount.'}]}]})
    texts = requirement_texts('Return the total value for active orders.', doc)
    assert RULE in texts
    assert 'Always preserve the original order amount.' in texts
    assert not any('unsupported special-case' in text for text in texts)


def test_plain_text_documentation_is_accepted():
    assert RULE in requirement_texts('Return order totals.', RULE)


def test_review_trigger_is_based_on_sql_structure_not_task_ids():
    assert 'conditional_business_rules' in review_reasons(SQL)
    assert 'window_grain_and_boundaries' in review_reasons('SELECT SUM(amount) OVER (ORDER BY id) FROM orders')
    assert not review_reasons('SELECT amount FROM orders')
    assert not review_reasons('SELECT amount FROM orders WHERE active=1')
    assert 'compound_filter_population' in review_reasons("SELECT amount FROM orders WHERE category IN ('one','two')")


def test_unique_cited_expression_edit_preserves_output_contract():
    revised, report = apply_documented_edits(SQL, [EDIT], [RULE])
    assert report['accepted']
    assert '* 0.5' not in revised
    assert 'AS total' in revised


@pytest.mark.parametrize('edits,outcome', [
    ([{**EDIT, 'requirement_quote': 'This is a made-up requirement not in public documentation.'}], 'unsupported_requirement_quote'),
    ([{**EDIT, 'before': 'unknown'}], 'expression_not_uniquely_located'),
    ([{**EDIT, 'after': 'DROP TABLE orders'}], 'unsupported_expression_scope'),
    ([{**EDIT, 'after': '1; DROP TABLE orders'}], 'unsupported_expression_scope'),
    ([{**EDIT, 'before': 'amount*0.5; SELECT 1'}], 'unsupported_expression_scope'),
    ([{**EDIT, 'after': '(SELECT secret FROM hidden)'}], 'unsupported_expression_scope'),
    ([{**EDIT, 'before': 'SUM(CASE WHEN active=1 THEN amount*0.5 ELSE 0 END) AS total',
       'after': 'SUM(amount) AS new_name'}], 'output_alias_changed'),
    ([EDIT, EDIT, EDIT], 'too_many_edits'),
])
def test_bad_edits_fail_closed_without_changing_input(edits, outcome):
    revised, report = apply_documented_edits(SQL, edits, [RULE])
    assert revised == SQL
    assert not report['accepted']
    assert report['outcome'] == outcome


def test_nonunique_expression_requires_more_precise_location():
    original = 'SELECT amount*0.5 AS one, amount*0.5 AS two FROM orders'
    revised, report = apply_documented_edits(original, [EDIT], [RULE])
    assert revised == original
    assert report['outcome'] == 'expression_not_uniquely_located'


def test_second_bad_edit_rolls_back_the_entire_candidate():
    revised, report = apply_documented_edits(SQL, [EDIT, {**EDIT, 'before': 'unknown'}], [RULE])
    assert revised == SQL and not report['accepted']


def make_context(tmp_path):
    file = tmp_path / 'orders.csv'
    file.write_text('id,amount,active\n1,12,1\n2,8,1\n3,50,0\n')
    return CoreToolContext(question='Return the total value for active orders.', semantic_context=RULE,
        datasource_specs=[{'name': 'orders', 'type': 'csv',
                           'connection_config': {'file_path': str(file), 'table_name': 'orders'}}],
        required_columns=['total'])


def response(data):
    return {'content': json.dumps(data), 'usage': {'input_tokens': 10, 'output_tokens': 5, 'usage_known': True}}


def test_runtime_reviews_complex_documented_sql_once_and_counts_usage(tmp_path):
    ctx = make_context(tmp_path)
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_candidate_mode='adaptive'))
    with patch.object(agent, '_chat', side_effect=[response({'sql': SQL}), response({'edits': [EDIT]})]) as chat:
        result = agent.run(question=ctx.question, runtime=ctx)
    assert result['query_result_data']['data'] == [{'total': 20.0}]
    assert chat.call_count == 2
    assert chat.call_args.kwargs['max_tokens'] == 900
    assert result['llm_input_tokens'] == 20
    assert result['candidate_selection_history'][0]['selected'] == 'alternative'


def test_invalid_replacement_execution_preserves_primary(tmp_path):
    ctx = make_context(tmp_path)
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_candidate_mode='adaptive'))
    with patch.object(agent, '_chat', side_effect=[response({'sql': SQL}), response({'edits': [{**EDIT, 'after': 'unknown'}]})]):
        result = agent.run(question=ctx.question, runtime=ctx)
    assert result['success']
    assert result['query_result_data']['data'] == [{'total': 10.0}]
    assert not result['candidate_selection_history'][0]['accepted']


def test_no_review_of_simple_sql_or_when_feature_is_off(tmp_path):
    ctx = make_context(tmp_path)
    for mode, sql in [('adaptive', 'SELECT amount AS total FROM orders'), ('off', SQL)]:
        agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_candidate_mode=mode))
        with patch.object(agent, '_chat', return_value=response({'sql': sql})) as chat:
            result = agent.run(question=ctx.question, runtime=ctx)
        chat.assert_called_once()
        assert result['success'] and result['candidate_selection_history'] == []


def test_no_third_candidate_after_an_execution_rejected_alternative(tmp_path):
    ctx = make_context(tmp_path)
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_candidate_mode='adaptive'))
    with patch.object(agent, '_chat', return_value=response({'sql': SQL,
            'alternative_sql': 'SELECT missing AS total FROM orders',
            'ambiguity': 'Compare documented discount interpretations.'})) as chat:
        result = agent.run(question=ctx.question, runtime=ctx)
    chat.assert_called_once()
    assert result['success'] and len(result['sql_history']) == 2
    assert len(result['candidate_selection_history']) == 1
