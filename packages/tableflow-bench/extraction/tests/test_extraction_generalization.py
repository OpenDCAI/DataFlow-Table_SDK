"""Generic product regressions; no benchmark IDs, gold answers or network."""

import json
from unittest.mock import patch

import pytest

from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent, _json_from_text
from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
from tableflow.extraction.agents.sql_agent import ClaudeSQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.model_output import generation_plan
from tableflow.extraction.core.evidence_policy import compact_planning_evidence, planning_evidence_policy
from tableflow.extraction.core.query_contract import inspect_query_contract, query_requirements
from tableflow.extraction.core.validation import validate_candidate_sql
from tableflow.extraction.tools.core_tools import CoreToolContext


@pytest.fixture(autouse=True)
def offline_only():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Unexpected network request')):
        yield


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'measurements.csv'
    path.write_text('label,value\nA,10\nB,20\nA,10\n', encoding='utf-8')
    return {'name': 'measurements', 'type': 'csv', 'connection_config': {
        'file_path': str(path), 'table_name': 'measurements',
    }}


def response(sql, **fields):
    return {'content': json.dumps({'sql': sql, **fields}), 'usage': {
        'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2,
    }}


def test_parse_first_object_with_nested_values_and_trailing_example():
    text = 'Here is the answer:\n```json\n{"sql":"SELECT 1", "nested":{"x":1}}\n```\nExample: {"sql":"wrong"}'
    assert _json_from_text(text) == {'sql': 'SELECT 1', 'nested': {'x': 1}}


@pytest.mark.parametrize('bindings', [None, 4, True, 'unknown', ['name'], [{'invalid': 'shape'}]])
def test_advisory_metadata_cannot_crash_extraction(bindings):
    plan = generation_plan({'selected_tables': 'measurements', 'column_bindings': bindings, 'join_keys': None})
    assert plan['selected_tables'] == ['measurements']
    assert plan['column_bindings'] == {}


def test_normalize_column_binding_records():
    plan = generation_plan({'column_bindings': [{'alias': 'result', 'table': 'measurements', 'column': 'value'}]})
    assert plan['column_bindings'] == {'result': 'measurements.value'}


def test_public_default_handles_list_metadata_and_preserves_duplicate_rows(source, tmp_path):
    entry = ExtractionEntry(base_savedir=str(tmp_path / 'runs'), fast_api_base='http://offline.invalid', fast_api_key='offline')
    with patch.object(OpenAISQLAgent, '_chat', return_value=response(
        'SELECT label FROM measurements', column_bindings=['name'], selected_tables='measurements'
    )):
        result = entry.extract(question='List the labels for all measurements.', datasource_specs=[source], required_columns=['label'])
    assert result['success']
    assert result['query_result_data']['data'] == [{'label': 'A'}, {'label': 'B'}, {'label': 'A'}]
    assert result['generation_plan']['selected_tables'] == ['measurements']


@pytest.mark.parametrize('sql', [
    "SELECT 'DROP TABLE example' AS note",
    'SELECT updated_at FROM update_log',
    'WITH data AS (SELECT 1 AS n) SELECT n FROM data',
])
def test_read_only_validation_uses_syntax_not_keyword_substrings(sql):
    assert validate_candidate_sql({'question': 'Retrieve data', 'candidate_sql': sql, 'datasource_specs': []})['valid']


@pytest.mark.parametrize('sql', [
    'SELECT 1; DROP TABLE example',
    'WITH x AS (DELETE FROM example RETURNING *) SELECT * FROM x',
    'SELECT * INTO copied FROM example',
    'UPDATE example SET value=1',
])
def test_mutation_is_rejected_before_execution(sql):
    assert not validate_candidate_sql({'question': 'Retrieve data', 'candidate_sql': sql, 'datasource_specs': []})['valid']


def test_explicit_output_requirements_feed_execution_repair(source):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=2), api_base='http://offline.invalid', api_key='offline')
    answers = [response('SELECT label, value FROM measurements'),
               response('SELECT label, value FROM measurements ORDER BY value DESC LIMIT 2')]
    with patch.object(agent, '_chat', side_effect=answers) as chat:
        result = agent.run(question='Return the top 2 measurements sorted descending.', datasource_specs=[source])
    assert result['success']
    assert result['query_result_data']['row_count'] == 2
    assert 'ORDER BY' in chat.call_args.args[0][-1]['content']
    assert result['sql_history'][0]['error_type'] == 'semantic_contract_violation'


def test_output_budget_is_explicit_and_propagated_without_an_extra_generation(source):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_max_output_tokens=2400))
    with patch.object(agent, '_chat', return_value=response('SELECT label FROM measurements')) as chat:
        result = agent.run(question='List all measurement labels.', datasource_specs=[source])
    assert result['success'] and chat.call_count == 1
    assert chat.call_args.kwargs == {'max_tokens': 2400}


@pytest.mark.parametrize('budget', [0, -1, 1.5, True])
def test_invalid_output_budget_is_rejected_before_a_request(budget):
    with pytest.raises(ValueError, match='positive integer'):
        ExtractionEntry(fast_max_output_tokens=budget)


def test_distinct_without_explicit_request_is_advisory(source):
    ctx = CoreToolContext(question='List measurement labels.', datasource_specs=[source])
    result = json.loads(ctx.execute_sql('SELECT DISTINCT label FROM measurements')['content'][0]['text'])
    assert result['success']
    assert result['query_contract']['warnings']
    assert not result['query_contract']['blocking_violations']


def test_ranked_cutoff_is_not_forced_to_use_limit():
    result = inspect_query_contract('Return the top 2 measurements.',
        'SELECT * FROM measurements QUALIFY ROW_NUMBER() OVER (ORDER BY value DESC) <= 2')
    assert not result['blocking_violations']


@pytest.mark.parametrize('question', [
    'Show purchases in the last 12 months.',
    'Extract the first 3 characters of each label.',
    'The first 4 strings of the event date values represent the year.',
    'The last 6 substrings encode the category.',
    'Count events in the first 2 days of each month.',
])
def test_time_ranges_and_text_slices_are_not_row_limits(question):
    assert query_requirements(question)['explicit_limit'] is None


def test_text_slice_documentation_does_not_reject_a_singular_answer():
    result = inspect_query_contract(
        'Who has the lowest score? The first 4 strings of each identifier encode a year.',
        'SELECT label FROM measurements ORDER BY value ASC LIMIT 1')
    assert not result['blocking_violations']


def test_explicit_entity_row_caps_still_apply():
    assert query_requirements('Return the first 4 customers.')['explicit_limit'] == 4
    result = inspect_query_contract('Return the first 4 customers.', 'SELECT id FROM customers LIMIT 1')
    assert result['blocking_violations']


def test_failed_new_query_cannot_reuse_old_success(source):
    ctx = CoreToolContext(question='List labels.', datasource_specs=[source])
    ctx.execute_sql('SELECT label FROM measurements')
    assert ctx.last_success
    ctx.execute_sql('SELECT missing FROM measurements')
    assert ctx.last_success is None


def test_semantic_observe_mode_preserves_execution(source):
    ctx = CoreToolContext(question='Return top 2 measurements.', datasource_specs=[source], semantic_contract_mode='observe')
    payload = json.loads(ctx.execute_sql('SELECT * FROM measurements')['content'][0]['text'])
    assert payload['success']
    assert payload['query_contract']['blocking_violations']


def test_failed_sql_is_not_reexecuted(source):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=3), api_base='http://offline.invalid', api_key='offline')
    answers = [response('SELECT unknown FROM measurements'), response('SELECT unknown FROM measurements'),
               response('SELECT label FROM measurements')]
    original = CoreToolContext.execute_sql
    calls = []
    def counted(ctx, sql):
        calls.append(sql)
        return original(ctx, sql)
    with patch.object(agent, '_chat', side_effect=answers), patch.object(CoreToolContext, 'execute_sql', counted):
        result = agent.run(question='List labels.', datasource_specs=[source])
    assert result['success']
    assert len(calls) == 2


@pytest.mark.parametrize('agent', [OpenAISQLAgent, ClaudeSQLAgent, ClaudeRepairAgent])
def test_general_semantic_guidance_reaches_every_sql_agent(agent):
    prompt = agent._system_prompt()
    assert 'Preserve row multiplicity' in prompt
    assert 'DISTINCT to hide an uncertain JOIN' in prompt


def table(name, *columns):
    return {'name': name, 'columns': [{'name': column} for column in columns]}


def test_table_count_alone_does_not_expand_context():
    tables = [table('measurements', 'label', 'value')] + [table(f'archive_{n}', f'old_{n}') for n in range(8)]
    policy = planning_evidence_policy('List measurement labels.', ['label'], tables, [])
    assert policy['aspects'] == ['intent']


def test_simple_join_uses_existing_schema_hints():
    tables = [table('customers', 'customer_id', 'customer_name'), table('orders', 'order_id', 'amount')]
    policy = planning_evidence_policy('Join customers and orders.', ['customer_name', 'amount'], tables,
                                      ['customers.customer_id = orders.customer_id'])
    assert policy['aspects'] == ['intent']


@pytest.mark.parametrize('tables,required,reason', [
    ([table('t', 'col_1')], ['label'], 'opaque_column_names'),
    ([table('a', 'name'), table('b', 'name')], ['name'], 'ambiguous_output_binding'),
    ([table('a', 'label')], ['description'], 'unresolved_output_binding'),
])
def test_ambiguous_schema_still_gets_semantic_evidence(tables, required, reason):
    policy = planning_evidence_policy('List results.', required, tables, [])
    assert 'semantics' in policy['aspects']
    assert reason in policy['reasons']


def test_uncertain_join_gets_datasource_evidence():
    policy = planning_evidence_policy('Join customers and orders.', [],
                                     [table('customers', 'name'), table('orders', 'amount')], [])
    assert 'datasources' in policy['aspects']


def test_context_modes_remain_available():
    assert planning_evidence_policy('', [], [], [], 'off')['aspects'] == []
    assert planning_evidence_policy('', [], [], [], 'full')['aspects'] == ['intent', 'semantics', 'datasources']


def test_evidence_does_not_repeat_schema_and_full_candidates():
    row = {'table': 't', 'physical_column': 'label', 'sample_values': ['a', 'b', 'c'],
           'unused_explanation': 'not needed'}
    payload = {'recommended_plan_evidence': {'output_column_candidates': [row], 'join_candidates': [row]},
               'evidence': {'semantics': {'column_candidates': [row, row]},
                            'datasources': {'join_hints': ['already in schema']}}}
    compact = compact_planning_evidence(payload, {'aspects': ['semantics']})
    assert len(compact['column_candidates']) == 1
    assert compact['column_candidates'][0]['sample_values'] == ['a', 'b']
    assert 'output_column_candidates' not in compact['recommended_plan']
    assert 'join_hints' not in compact


@pytest.mark.parametrize('question', [
    'Show the top 10 percent of customers.', 'Show the top 10% of customers.',
    'Extract the first 2 words from each label.', 'How many customers are in the top 5?',
    'List at least the first 5 customers.', 'List records tagged "top 5".',
    '最近30天的订单',
])
def test_non_row_count_requests_do_not_get_global_caps(question):
    assert query_requirements(question)['explicit_limit'] is None


def test_chinese_explicit_row_limit_and_sorting():
    requirements = query_requirements('按金额降序返回前3条记录')
    assert requirements['explicit_limit'] == 3
    assert requirements['explicit_order']


def test_global_cap_does_not_replace_group_rank():
    question = 'Return the top 2 measurements per category sorted descending.'
    sql = 'SELECT * FROM measurements QUALIFY ROW_NUMBER() OVER (PARTITION BY category ORDER BY value DESC) <= 2'
    result = inspect_query_contract(question, sql)
    assert not result['blocking_violations']
    assert not result['warnings']
    wrong = inspect_query_contract(question, 'SELECT * FROM measurements ORDER BY value DESC LIMIT 2')
    assert wrong['warnings']
    unpartitioned = inspect_query_contract(question,
        'SELECT * FROM measurements QUALIFY ROW_NUMBER() OVER (ORDER BY value DESC) <= 2')
    assert unpartitioned['warnings']


@pytest.mark.parametrize('sql', ['SELECT * FROM measurements LIMIT 5',
                               'SELECT * FROM measurements FETCH FIRST 5 ROWS ONLY'])
def test_wrong_numeric_cap_returns_feedback(sql):
    assert inspect_query_contract('Return the top 2 measurements.', sql)['blocking_violations']


def test_unbounded_window_does_not_satisfy_top_n():
    result = inspect_query_contract('Return the top 2 measurements.',
        'SELECT *, ROW_NUMBER() OVER (ORDER BY value DESC) AS rank FROM measurements')
    assert result['blocking_violations']


def test_nested_top_n_is_advisory_when_semantics_are_uncertain():
    result = inspect_query_contract('Return the top 2 measurements.',
        'SELECT * FROM (SELECT * FROM measurements LIMIT 2) AS subset')
    assert not result['blocking_violations']
    assert result['warnings']


def test_counting_sorted_subset_does_not_require_ordering_the_scalar_result():
    result = inspect_query_contract('How many measurements are in the top 2 sorted descending?',
        'SELECT COUNT(*) FROM (SELECT * FROM measurements ORDER BY value DESC LIMIT 2) AS subset')
    assert not result['blocking_violations']
    assert result['warnings']


@pytest.mark.parametrize('question', ['Do not sort the measurements.', '不用排序，返回所有数据'])
def test_negated_sort_request_is_not_enforced(question):
    assert not query_requirements(question)['explicit_order']
