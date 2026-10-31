from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    with duckdb.connect(str(root / 'sample.duckdb')) as db:
        db.execute("CREATE TABLE people AS SELECT i AS id,'Person '||i AS name FROM range(3) t(i)")
    (root / 'models/sellers.sql').write_text('SELECT * FROM people WHERE id > 0')
    return root


def agent():
    result = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', profile='enhanced',
        module_input_mode='logical', module_plan_mode='compiled_first')
    result._objective = 'Return seller names.'
    return result


def test_literal_compiler_real_entry_and_portable_output_need_no_model(workspace):
    runner = agent()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', side_effect=AssertionError('No model')):
        result = runner._write(workspace, {'path': 'models/report.sql',
            'content': "SELECT name FROM {{ ref('sellers') }} ORDER BY name"})
    assert result['success']
    with duckdb.connect(str(workspace / 'sample.duckdb'), read_only=True) as db:
        assert db.execute((workspace / 'models/report.sql').read_text()).fetchall() == [('Person 1',), ('Person 2',)]
    receipt = runner.module_calls[0]['declared_plan_attempt']
    assert receipt['status'] == 'executed' and receipt['model_calls'] == 0


def test_missing_star_outputs_reach_normal_model_fallback_once(workspace):
    (workspace / 'models/schema.yml').write_text('models:\n- name: report\n  columns:\n  - name: name\n')
    (workspace / 'models/sellers.sql').write_text('SELECT id FROM people WHERE id > 0')
    runner = agent()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', return_value={
                'content': '{"sql":"SELECT id AS name FROM sellers"}', 'usage': {}}) as model:
        result = runner._write(workspace, {'path': 'models/report.sql', 'content': "SELECT * FROM {{ ref('sellers') }}"})
    assert result['success'] and model.call_count == 1
    assert runner.module_calls[0]['declared_plan_attempt']['status'] == 'missing_explicit_outputs'


def test_dynamic_macro_stays_on_standard_model_path(workspace):
    runner = agent()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', return_value={
                'content': '{"sql":"SELECT name FROM people WHERE id > 0"}', 'usage': {}}) as model:
        result = runner._write(workspace, {'path': 'models/report.sql', 'content': "SELECT {{ custom_macro() }}"})
    assert result['success'] and model.call_count == 1
    assert runner.module_calls[0]['declared_plan_preparation']['status'] == 'unsupported'
