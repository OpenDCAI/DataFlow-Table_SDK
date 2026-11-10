"""Offline safeguards for bounded, gold-blind candidate selection."""

import json
from unittest.mock import patch

import pytest

from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.extraction.core.query_contract import explicit_operator_diagnostics


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


@pytest.fixture
def context(tmp_path):
    file = tmp_path / 'people.csv'
    file.write_text('id,name,active\n1,Ada,1\n2,Bo,0\n', encoding='utf-8')
    ctx = CoreToolContext(question='List active people.', required_columns=['name'],
        semantic_context='Active means active=1. Preserve each person.',
        datasource_specs=[{'name': 'people', 'type': 'csv',
                           'connection_config': {'file_path': str(file), 'table_name': 'people'}}])
    ctx.resolved_tool_policy = 'direct_fast'
    return ctx


def agent():
    return OpenAISQLAgent(ExtractionConfig(fast_candidate_mode='adaptive', max_turns=1))


def payload(sql='SELECT name FROM people', alternative='SELECT name FROM people WHERE active=1'):
    return {'sql': sql, 'alternative_sql': alternative,
            'ambiguity': 'All people versus the explicitly documented active subset.'}


def response(data):
    return {'content': json.dumps(data), 'usage': {'input_tokens': 10, 'output_tokens': 5, 'usage_known': True}}


def select(ctx, data, decision=None):
    a = agent()
    ctx.execute_sql(data['sql'])
    usage = []
    with patch.object(a, '_chat', return_value=response(decision or {'selected': 'primary', 'evidence': 'Keep it.'})) as chat:
        result, report = a._select_candidate(ctx, a._schema_context(ctx), [], data, usage)
    return result, report, usage, chat


def test_execution_failure_falls_back_to_valid_alternative_without_extra_request(context):
    result, report, usage, chat = select(context, payload(sql='SELECT missing FROM people'))
    assert report['selected'] == 'alternative'
    assert context.last_success['data'] == [{'name': 'Ada'}]
    assert result['sql'] == context.last_sql
    assert not usage
    chat.assert_not_called()


@pytest.mark.parametrize('alternative', [
    'SELECT missing FROM people', 'SELECT id FROM people', 'DROP TABLE people',
    'SELECT name FROM secret_answers',
])
def test_bad_alternative_cannot_erase_primary(context, alternative):
    result, report, usage, chat = select(context, payload(alternative=alternative))
    assert report['selected'] == 'primary'
    assert context.last_success['data'] == [{'name': 'Ada'}, {'name': 'Bo'}]
    assert context.last_error == ''
    assert context.last_sql == result['sql']
    assert not usage
    chat.assert_not_called()


def test_identical_observed_results_keep_primary_without_review(context):
    _, report, usage, chat = select(context, payload(alternative='SELECT name FROM people WHERE id>0'))
    assert report['outcome'] == 'equivalent_observed_results'
    assert not usage
    chat.assert_not_called()


@pytest.mark.parametrize('evidence,selected', [('Active means active=1 in public documentation.', 'alternative'),
                                           ('', 'primary')])
def test_differing_valid_results_need_evidence_and_record_review_usage(context, evidence, selected):
    result, report, usage, chat = select(context, payload(), {'selected': 'alternative', 'evidence': evidence})
    assert report['selected'] == selected
    assert context.last_sql == result['sql']
    assert len(usage) == 1
    assert chat.call_args.kwargs['max_tokens'] == 600
    assert 'reference answer' in chat.call_args.args[0][-1]['content']


def test_optional_review_transport_failure_preserves_primary_and_unknown_usage(context):
    a, data = agent(), payload()
    context.execute_sql(data['sql'])
    usage = []
    with patch.object(a, '_chat', side_effect=RuntimeError('Synthetic failed request')):
        _, report = a._select_candidate(context, a._schema_context(context), [], data, usage)
    assert report['outcome'] == 'comparison_unavailable_primary_retained'
    assert context.last_success['row_count'] == 2
    assert not a._sum_usage(usage)['llm_usage_complete']


def test_main_generation_integrates_two_candidates_and_usage(context):
    a = agent()
    with patch.object(a, '_chat', side_effect=[response(payload()), response({
        'selected': 'alternative', 'evidence': 'The task explicitly requires active people.'})]) as chat:
        result = a.run(question=context.question, runtime=context)
    assert result['success']
    assert result['query_result_data']['data'] == [{'name': 'Ada'}]
    assert result['llm_input_tokens'] == 20
    assert result['sdk_num_turns'] == 2
    assert result['candidate_selection_history'][0]['selected'] == 'alternative'
    assert len(result['sql_history']) == 2
    assert chat.call_count == 2


def test_second_construction_accepts_a_rationale_without_claiming_ambiguity(context):
    data = payload()
    del data['ambiguity']
    data['candidate_rationale'] = 'Derive the same active subset through its documented indicator.'
    result, report, usage, chat = select(context, data, {
        'selected': 'alternative', 'evidence': 'The public requirement defines the active subset.'})
    assert report['selected'] == 'alternative'
    assert len(usage) == 1 and result['sql'] == context.last_sql


def test_selected_alternative_does_not_inherit_primary_query_annotations(context):
    data = {**payload(), 'selected_tables': ['wrong_source'], 'column_bindings': {'name': 'wrong_source.label'},
            'join_keys': ['wrong.id=other.id'], 'confidence': 0.99, 'final_answer': 'The primary answer.'}
    result, report, _, _ = select(context, data, {'selected': 'alternative',
                                                 'evidence': 'The task specifies the active subset.'})
    assert report['selected'] == 'alternative'
    assert result['sql'] == context.last_sql
    assert result['selected_tables'] == [] and result['column_bindings'] == {}
    assert result['join_keys'] == [] and result['confidence'] is None and result['final_answer'] == ''


def test_feature_off_does_not_execute_alternative_or_add_calls(context):
    a = OpenAISQLAgent(ExtractionConfig(max_turns=1))
    with patch.object(a, '_chat', return_value=response(payload())) as chat:
        result = a.run(question=context.question, runtime=context)
    assert result['query_result_data']['row_count'] == 2
    assert len(result['sql_history']) == 1
    assert result['candidate_selection_history'] == []
    chat.assert_called_once()


@pytest.mark.parametrize('mode', ['wrong', '', True])
def test_public_entry_rejects_invalid_candidate_mode(mode):
    with pytest.raises(ValueError, match='fast_candidate_mode'):
        ExtractionEntry(fast_candidate_mode=mode)


def test_public_entry_accepts_opt_in_candidate_mode():
    assert ExtractionEntry(fast_candidate_mode='adaptive').config.fast_candidate_mode == 'adaptive'


def test_candidate_output_contract_does_not_simultaneously_forbid_alternatives():
    prompt = OpenAISQLAgent._system_prompt(candidate_mode=True)
    assert 'alternative_sql, candidate_rationale' in prompt
    assert 'omit reasoning and alternative plans' not in prompt
    assert 'omit reasoning and alternative plans' in OpenAISQLAgent._system_prompt()


@pytest.mark.parametrize('question', [
    'Use a partial title match.', 'Join using substring matching.',
    'Match titles using a partial case insensitive match.',
])
def test_explicit_partial_match_is_not_implemented_by_equality(question):
    findings = explicit_operator_diagnostics(question, 'SELECT * FROM a JOIN b ON lower(a.title)=lower(b.title)')
    assert len(findings) == 1
    assert findings[0]['certainty'].startswith('advisory')


@pytest.mark.parametrize('question', [
    'Do not use a partial title match.', 'Avoid substring matching.',
    'Use an exact, not partial match.', 'Return the label "partial title match".',
    'Return partial results for exact title matching.', 'List the titles.',
])
def test_text_requirement_diagnostic_avoids_negation_and_quoted_literals(question):
    assert not explicit_operator_diagnostics(question, 'SELECT * FROM a JOIN b ON a.title=b.title')


@pytest.mark.parametrize('predicate', [
    "a.title LIKE '%' || b.title || '%'", "a.title ILIKE '%' || b.title || '%'",
    'contains(a.title, b.title)', 'strpos(a.title, b.title)>0',
])
def test_observed_pattern_predicate_does_not_trigger_review(predicate):
    assert not explicit_operator_diagnostics('Use partial title matching.', 'SELECT * FROM a JOIN b ON ' + predicate)


def test_public_operator_review_is_bounded_and_uses_existing_executor(context):
    context.question = 'List people with a partial name match on Ada.'
    a = agent()
    with patch.object(a, '_chat', side_effect=[response({'sql': "SELECT name FROM people WHERE name='Ada'"}),
        response({'decision': 'revise', 'issue': 'Partial name match requires a pattern.',
                  'sql': "SELECT name FROM people WHERE name LIKE '%Ada%'"})]) as chat:
        result = a.run(question=context.question, runtime=context)
    # A text filter repair cannot silently change an existing WHERE under the
    # current conservative review scope. It remains an auditable rejected candidate.
    assert result['success']
    assert chat.call_count == 2
    assert result['candidate_selection_history'][0]['outcome'] == 'rejected_review_scope'


def test_public_operator_review_accepts_only_the_relationship_change(context):
    context.question = 'Self join using partial name matching; return the left name.'
    original = 'SELECT a.name AS name FROM people a JOIN people b ON a.name=b.name'
    revised = "SELECT a.name AS name FROM people a JOIN people b ON a.name LIKE '%' || b.name || '%'"
    a = agent()
    with patch.object(a, '_chat', side_effect=[response({'sql': original}),
        response({'decision': 'revise', 'issue': 'Explicit partial matching in the relationship.', 'sql': revised})]) as chat:
        result = a.run(question=context.question, runtime=context)
    assert result['success']
    assert result['candidate_selection_history'][0]['selected'] == 'alternative'
    assert result['last_sql'] == revised
    assert result['sdk_num_turns'] == 2
