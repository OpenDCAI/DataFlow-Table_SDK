import json
from decimal import Decimal
from unittest.mock import patch

import pandas as pd
import pytest

from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.core.metric_equations import documented_row_equations, inspect_documented_metrics


def documentation(description='This is the difference of `gross` and `refunds`.'):
    return json.dumps({'columns': [
        {'name': 'net', 'description': description}, {'name': 'gross'}, {'name': 'refunds'}]})


def test_literal_formula_has_quote_and_observes_without_mutation():
    frame = pd.DataFrame({'net': [8, 4, None], 'gross': [10, 10, 10], 'refunds': [2, 2, 2]})
    original = frame.copy(deep=True)
    report = inspect_documented_metrics(frame, documentation())
    equation = report['documented_metric_equations'][0]
    assert equation['checked_rows'] == 2 and equation['violating_rows'] == 1
    assert equation['unverified_rows'] == 1
    assert equation['quote'] == 'This is the difference of `gross` and `refunds`.'
    assert report['data_modified'] is False and report['additional_model_calls'] == 0
    assert 'does not identify which field is wrong' in report['warnings'][0]
    pd.testing.assert_frame_equal(frame, original)


@pytest.mark.parametrize('text', [
    'Difference in installs.', 'Compute net from gross and refunds.',
    'The absolute difference of `gross` and `refunds`.',
    'This is the difference of `gross` and `refunds` if refunds exist.',
    'This is the difference of `gross` and `refunds`. If unavailable use zero.',
    'This is the difference of `gross` and `unknown`.',
    'This is the difference of `net` and `refunds`.',
    'This is the difference of `gross` and `gross`.',
    'This is the difference of `gross` and `refunds`. The difference of `refunds` and `gross`.',
])
def test_vague_conditional_or_unresolvable_prose_does_not_invent_equations(text):
    assert documented_row_equations(documentation(text)) == []


def test_duplicate_documentation_conflicts_and_truncated_text_abstain():
    contract = json.loads(documentation('{{ doc("net_definition") }}'))
    root = {'public_model_contract': contract, 'referenced_documentation': {'blocks': [
        {'name': 'net_definition', 'description': 'This is the difference of `gross` and `refunds`.',
         'path': 'models/docs.md', 'sha256': 'abc'}]}}
    rules = documented_row_equations(json.dumps(root))
    assert rules[0]['provenance']['sources'] == [{'path': 'models/docs.md', 'sha256': 'abc'}]
    root['referenced_documentation']['blocks'].append({
        **root['referenced_documentation']['blocks'][0], 'path': 'pkg/docs.md'})
    assert len(documented_row_equations(json.dumps(root))) == 1
    root['referenced_documentation']['blocks'][1]['truncated'] = True
    assert documented_row_equations(json.dumps(root)) == []
    root['referenced_documentation']['blocks'][1] = {
        'name': 'net_definition', 'description': 'A different meaning.'}
    assert documented_row_equations(json.dumps(root)) == []
    root['referenced_documentation']['blocks'].clear()
    assert documented_row_equations(json.dumps(root)) == []


def test_aliases_bounds_nulls_nonnumeric_and_nonfinite_are_not_certified():
    frame = pd.DataFrame({'NET': [8, 0, 99, float('inf'), Decimal('1e999999')],
                          'gross': [10, '10', True, 10, 10], 'refunds': [2, 2, 2, 2, 2]})
    report = inspect_documented_metrics(frame, documentation(), maximum_rows=4)
    observed = report['documented_metric_equations'][0]
    assert observed['checked_rows'] == 1 and observed['unverified_rows'] == 3
    assert observed['uninspected_rows'] == 1 and observed['violating_rows'] == 0
    assert not report['warnings']
    assert inspect_documented_metrics(frame, documentation(), maximum_rows=0) == {}
    assert inspect_documented_metrics(frame.rename(columns={'gross': 'NET'}), documentation()) == {}
    renamed = pd.DataFrame({'net_alias': [7], 'gross': [10], 'refunds': [2]})
    assert inspect_documented_metrics(renamed, documentation(), alias_renames={'net_alias': 'net'})[
        'documented_metric_equations'][0]['violating_rows'] == 1


def test_no_rules_from_proposal_background_or_duplicate_column_contract():
    empty = {'untrusted_sql_proposal': documentation(), 'project_background': documentation()}
    assert documented_row_equations(json.dumps(empty)) == []
    contract = json.loads(documentation())
    contract['columns'].append({'name': 'NET', 'description': 'Something else.'})
    assert documented_row_equations(json.dumps(contract)) == []


def test_empty_results_and_numeric_tolerance_do_not_imply_full_correctness():
    frame = pd.DataFrame({'net': [Decimal('8.00000001')], 'gross': [10], 'refunds': [2]})
    assert not inspect_documented_metrics(frame, documentation())['warnings']
    item = inspect_documented_metrics(frame.iloc[:0], documentation())['documented_metric_equations'][0]
    assert item['status'] == 'unverified' and item['checked_rows'] == 0


def test_real_entry_returns_the_same_bad_answer_with_observation_and_no_extra_call(tmp_path):
    source = tmp_path / 'revenue.csv'
    pd.DataFrame({'gross': [10, 20], 'refunds': [2, 4]}).to_csv(source, index=False)
    sql = 'select gross, refunds, gross as net from revenue'
    entry = ExtractionEntry(model_name='offline', fast_model_name='offline',
        fast_api_base='http://offline.invalid/v1', fast_api_key='unused', pipeline_mode='hybrid')
    with patch.object(OpenAISQLAgent, '_chat', return_value={'content': json.dumps({'sql': sql}), 'usage': {}}) as chat, \
         patch('requests.sessions.Session.request', side_effect=AssertionError('No API')):
        result = entry.extract(question='Return the revenue metrics.',
            datasource_specs=[{'name': 'revenue', 'type': 'csv',
                'connection_config': {'file_path': str(source), 'table_name': 'revenue'}}],
            required_columns=['gross', 'refunds', 'net'], semantic_context=documentation())
    assert result['success'] and chat.call_count == 1
    rows = result['query_result_data']['data']
    assert [row['net'] for row in rows] == [10, 20]
    observations = [row['result_quality'] for row in result['sql_history'] if row.get('result_quality')]
    assert observations[-1]['documented_metric_equations'][0]['violating_rows'] == 2
