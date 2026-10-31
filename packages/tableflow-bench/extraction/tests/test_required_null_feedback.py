from unittest.mock import patch

import pandas as pd

from tableflow.extraction.core.result_checks import inspect_required_nulls
from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent


def test_all_null_requested_fields_are_observed_without_changing_rows_or_inventing_rules():
    frame = pd.DataFrame({'id': [None, None], 'name': ['A', None], 'unrequested': [None, None]})
    original = frame.copy(deep=True)
    report = inspect_required_nulls(frame, ['id', 'name'])
    assert [item['column'] for item in report['fully_null_required_outputs']] == ['id']
    assert report['fully_null_required_outputs'][0]['not_null_constraint'] is False
    assert 'do not fill values' in report['warnings'][0]
    pd.testing.assert_frame_equal(frame, original)
    assert inspect_required_nulls(frame.iloc[0:0], ['id']) == {}
    assert inspect_required_nulls(frame, ['missing']) == {}


def test_feedback_handles_aliases_and_bounds_output():
    frame = pd.DataFrame({name: [None] for name in ['Id', 'b', 'c', 'd', 'e']})
    report = inspect_required_nulls(frame, ['entity_id', 'entity_id', 'b', 'c', 'd', 'e'],
                                    alias_renames={'Id': 'entity_id'})
    assert len(report['fully_null_required_outputs']) == 4
    assert report['fully_null_required_outputs'][0]['column'] == 'entity_id'


def test_real_entry_observes_cte_null_output_without_extra_generation(tmp_path):
    file = tmp_path / 'categories.csv'
    pd.DataFrame({'label': ['Main page', 'Contents']}).to_csv(file, index=False)
    entry = ExtractionEntry(model_name='offline', fast_model_name='offline',
        fast_api_base='http://offline.invalid/v1', fast_api_key='unused', pipeline_mode='hybrid')
    sql = 'with x as (select label, cast(null as integer) as id from categories) select id, label from x'
    with patch.object(OpenAISQLAgent, '_chat', return_value={'content': '{"sql":' + __import__('json').dumps(sql) + '}',
                                                          'usage': {}}) as chat, \
         patch('requests.sessions.Session.request', side_effect=AssertionError('No API')):
        result = entry.extract(question='Return the category lookup with id and label.',
            datasource_specs=[{'name': 'categories', 'type': 'csv',
                'connection_config': {'file_path': str(file), 'table_name': 'categories'}}],
            required_columns=['id', 'label'])
    assert result['success'] and chat.call_count == 1
    assert result['query_result_data']['row_count'] == 2
    observations = [row['result_quality'] for row in result['sql_history'] if row.get('result_quality')]
    assert observations[-1]['fully_null_required_outputs'][0]['column'] == 'id'
