"""Partial missing values are bounded observations, never implicit row filters."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import duckdb
import pandas as pd
import pytest

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.core.result_checks import inspect_null_origins
from tableflow.extraction.tools import core_tools
from tableflow.extraction.tools.core_tools import CoreToolContext


ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(autouse=True)
def no_network():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network allowed')):
        yield


def source(tmp_path, name, text):
    path = tmp_path / (name + '.csv')
    path.write_text(text, encoding='utf-8')
    return {'name': name, 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': name}}


def test_partial_nulls_preserve_rows_and_do_not_add_queries(tmp_path):
    left = source(tmp_path, 'people', 'id\n1\n2\n3\n4\n')
    right = source(tmp_path, 'details', 'id,note\n1,Alpha\n2,\n3,Charlie\n')
    ctx = CoreToolContext(question='Include everyone, even without a note.', datasource_specs=[left, right])
    sql = 'SELECT p.id, d.note FROM people p LEFT JOIN details d ON p.id=d.id ORDER BY p.id'
    with patch.object(core_tools, 'execute_sql_payload', wraps=core_tools.execute_sql_payload) as execute:
        result = json.loads(ctx.execute_sql(sql)['content'][0]['text'])
    assert result['success'] and result['row_count'] == 4
    assert ctx.last_success['sql'] == sql and len(ctx.last_success['data']) == 4
    assert execute.call_count == 1
    assert result['result_quality']['null_origins'] == []
    partial = result['result_quality']['partial_null_outputs'][0]
    assert partial['null_rows'] == 2 and partial['observed_rows'] == 4
    assert partial['origin'] == 'unverified'
    assert partial['scope'] == 'returned_result_only'
    assert 'does not authorize filtering' in result['warnings'][0]


@pytest.mark.parametrize('sql', [
    'SELECT p.note FROM people p',
    'SELECT COALESCE(d.note, p.note) AS note FROM people p LEFT JOIN details d ON p.id=d.id',
    'WITH scoped AS (SELECT * FROM people) SELECT d.note FROM scoped p LEFT JOIN details d ON p.id=d.id',
])
def test_unknown_lineage_and_non_join_nulls_do_not_invent_relationships(sql):
    probe = Mock(side_effect=AssertionError('Unexpected query'))
    result = inspect_null_origins(sql, pd.DataFrame({'note': [None, 'Alpha']}), [],
                                 execute_probe=probe, cache={})
    assert result == {}
    probe.assert_not_called()


def test_partial_observations_are_bounded_and_use_returned_rows_only():
    expressions = ', '.join(f'd.value AS value_{index}' for index in range(7))
    sql = 'SELECT ' + expressions + ' FROM people p LEFT JOIN details d ON p.id=d.id LIMIT 2'
    probe = Mock(side_effect=AssertionError('Unexpected query'))
    result = inspect_null_origins(sql, pd.DataFrame({f'value_{index}': [None, 'Alpha'] for index in range(7)}),
                                 [], execute_probe=probe, cache={})
    assert len(result['partial_null_outputs']) == len(result['warnings']) == 4
    assert all(row['observed_rows'] == 2 for row in result['partial_null_outputs'])
    assert result['probe_status'] == 'not_needed' and result['join_matches'] == {}
    probe.assert_not_called()


def test_empty_non_null_or_ambiguous_outputs_need_no_probe():
    probe = Mock(side_effect=AssertionError('Unexpected query'))
    sql = 'SELECT d.note FROM people p LEFT JOIN details d ON p.id=d.id'
    for frame in (pd.DataFrame({'note': []}), pd.DataFrame({'note': ['Alpha']}),
                  pd.DataFrame([[None, 'Alpha']], columns=['note', 'note']),
                  pd.DataFrame([[None, 'Alpha']], columns=['Note', 'note'])):
        assert inspect_null_origins(sql, frame, [], execute_probe=probe, cache={}) == {}
    probe.assert_not_called()


@pytest.mark.parametrize('same_sql', [True, False])
def test_module_exposes_only_selected_sql_feedback_without_retry(tmp_path, same_sql):
    workspace = tmp_path / 'project'
    (workspace / 'models').mkdir(parents=True)
    (workspace / 'dbt_project.yml').write_text('name: sample\n')
    with duckdb.connect(str(workspace / 'example.duckdb')) as db:
        db.execute('CREATE TABLE people AS SELECT 1 AS id')
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable='dbt', source_root=ROOT / 'src', artifact_dir=tmp_path / 'artifacts')
    generator._objective = 'List identifiers.'
    quality = {'mode': 'observe', 'probe_status': 'not_needed', 'null_origins': [],
               'partial_null_outputs': [{'output': 'note', 'null_rows': 1, 'observed_rows': 2}],
               'warnings': ['Observe only.']}
    reply = {'success': True, 'last_sql': 'SELECT id FROM people', 'error': '',
        'sql_history': [{'sql': 'SELECT id FROM people' if same_sql else 'SELECT wrong FROM people',
                         'result_quality': quality}]}
    with patch.object(ExtractionEntry, 'extract', return_value=reply) as extract:
        result = generator._write(workspace, {'path': 'models/report.sql', 'content': 'SELECT id FROM people'})
    assert result['success'] and extract.call_count == 1
    if same_sql:
        assert result['module_result_quality'] == quality
        assert generator.module_calls[0]['result_quality'] == quality
    else:
        assert 'module_result_quality' not in result
    assert 'WHERE' not in (workspace / 'models/report.sql').read_text().upper()


def test_real_entry_roundtrip_returns_observation_without_filter_or_extra_model_call(tmp_path):
    workspace = tmp_path / 'project'
    (workspace / 'models').mkdir(parents=True)
    (workspace / 'dbt_project.yml').write_text('name: sample\n')
    with duckdb.connect(str(workspace / 'example.duckdb')) as db:
        db.execute('CREATE TABLE people AS SELECT * FROM (VALUES (1), (2)) t(id)')
        db.execute("CREATE TABLE details AS SELECT 1 AS id, 'Alpha' AS note")
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable='dbt', source_root=ROOT / 'src', profile='control')
    generator._objective = 'Include everyone, with optional notes when available.'
    sql = 'SELECT p.id, d.note FROM people p LEFT JOIN details d ON p.id=d.id ORDER BY p.id'
    reply = {'content': json.dumps({'sql': sql}),
             'usage': {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2}}
    with patch.object(OpenAISQLAgent, '_chat', return_value=reply) as generate:
        result = generator._write(workspace, {'path': 'models/report.sql', 'content': sql})
    assert result['success'] and generate.call_count == 1
    assert result['module_result_quality']['partial_null_outputs'][0]['null_rows'] == 1
    assert result['module_result_quality']['probe_status'] == 'not_needed'
    written = (workspace / 'models/report.sql').read_text()
    assert 'LEFT JOIN' in written and 'WHERE' not in written
    with duckdb.connect(str(workspace / 'example.duckdb'), read_only=True) as db:
        assert db.execute(written).fetchall() == [(1, 'Alpha'), (2, None)]
