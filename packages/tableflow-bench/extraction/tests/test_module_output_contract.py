"""Caller-supplied contracts reach the real public entry; no automatic retry."""

from pathlib import Path
import os
from unittest.mock import patch, AsyncMock

import duckdb
import pytest

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent


ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        yield


@pytest.fixture
def project(tmp_path):
    (tmp_path / 'models').mkdir()
    with duckdb.connect(str(tmp_path / 'sample.duckdb')) as db:
        db.execute("CREATE TABLE people AS SELECT 1 AS id, 'Alice' AS name UNION ALL SELECT 2, 'Bob'")
    (tmp_path / 'models/report.sql').write_text('SELECT 0 AS original')
    return tmp_path


def generator(mode='enforce', profile='enhanced'):
    agent = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', profile=profile, module_output_contract_mode=mode,
        module_output_contracts={'models/report.sql': {'required_columns': ['id', 'name'], 'not_null': ['name'],
                                                      'unique': [['id']]}})
    agent._objective = 'All people with their original names.'
    return agent


def test_failed_contract_returns_feedback_without_overwriting_model_or_retrying(project):
    agent = generator()
    bad_sql = 'SELECT id, CASE WHEN id=2 THEN NULL ELSE name END AS name FROM people'
    with patch.object(OpenAISQLAgent, '_chat', return_value={'content': '{"sql":"' + bad_sql + '"}',
                                                           'usage': {}}) as chat:
        response = agent._write(project, {'path': 'models/report.sql', 'content': 'SELECT 1'})
    assert not response['success'] and chat.call_count == 1
    assert response['output_contract_validation']['status'] == 'violated'
    assert (project / 'models/report.sql').read_text() == 'SELECT 0 AS original'
    assert 'not_null' in response['error'] and 'Do not blindly drop rows' in response['error']
    assert agent.module_calls[0]['caller_output_contract_supplied']
    assert not list(project.rglob('*.parquet'))


def test_caller_can_repair_once_within_its_existing_budget_without_data_filtering(project):
    agent = generator()
    responses = [{'content': '{"sql":"SELECT id,NULL AS name FROM people"}', 'usage': {}},
                 {'content': '{"sql":"SELECT id,name FROM people ORDER BY id"}', 'usage': {}}]
    with patch.object(OpenAISQLAgent, '_chat', side_effect=responses) as chat:
        first = agent._write(project, {'path': 'models/report.sql', 'content': 'SELECT 1'})
        assert chat.call_count == 1 and not first['success']
        second = agent._write(project, {'path': 'models/report.sql', 'content': 'SELECT id,name FROM people'})
    assert second['success'] and chat.call_count == 2
    assert agent.module_calls[-1]['output_contract_validation']['status'] == 'passed'
    with duckdb.connect(str(project / 'sample.duckdb'), read_only=True) as db:
        assert db.execute((project / 'models/report.sql').read_text()).fetchall() == [(1, 'Alice'), (2, 'Bob')]
        assert db.execute('SELECT * FROM people ORDER BY id').fetchall() == [(1, 'Alice'), (2, 'Bob')]


@pytest.mark.parametrize('mode,profile', [('observe', 'enhanced'), ('enforce', 'control')])
def test_observe_and_control_paths_do_not_silently_enforce_contracts(project, mode, profile):
    agent = generator(mode, profile)
    with patch.object(OpenAISQLAgent, '_chat', return_value={'content': '{"sql":"SELECT id,NULL AS name FROM people"}',
                                                           'usage': {}}) as chat:
        response = agent._write(project, {'path': 'models/report.sql', 'content': 'SELECT 1'})
    assert response['success'] and chat.call_count == 1
    assert agent.module_calls[0]['caller_output_contract_supplied'] is (profile == 'enhanced')
    if profile == 'enhanced':
        assert agent.module_calls[0]['output_contract_validation']['mode'] == 'observe'


@pytest.mark.parametrize('path', ['../report.sql', 'models/../report.sql', '/tmp/report.sql', 'models/schema.yml',
                                 'models\\report.sql', 'C:report.sql', 'C:/report.sql', '//server/share/report.sql'])
def test_invalid_contract_mapping_is_rejected_before_generation(path):
    with pytest.raises(ValueError):
        ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
            dbt_executable='dbt', source_root=ROOT / 'src', module_output_contracts={path: {'not_null': ['id']}})


@pytest.mark.skipif(os.name != 'nt', reason='Local filesystem case-insensitivity policy is Windows-specific.')
def test_windows_model_path_case_cannot_bypass_contract(project):
    agent = generator()
    with patch.object(OpenAISQLAgent, '_chat', return_value={'content': '{"sql":"SELECT id,NULL AS name FROM people"}',
                                                           'usage': {}}):
        response = agent._write(project, {'path': 'models/REPORT.sql', 'content': 'SELECT 1'})
    assert not response['success']
    assert response['output_contract_validation']['status'] == 'violated'


def test_empty_fast_result_is_visible_through_real_entry_failure_handoff(project):
    agent = generator()
    sql = 'SELECT id,name FROM people WHERE false'
    repair = AsyncMock(return_value={'success': False, 'last_sql': sql,
        'query_result_data': None, 'error': 'No accepted repair submission.', 'llm_usage_history': []})
    with (patch.object(OpenAISQLAgent, '_chat', return_value={
            'content': '{"sql":"SELECT id,name FROM people WHERE false"}', 'usage': {}}) as chat,
          patch.object(ClaudeRepairAgent, 'run', new=repair)):
        response = agent._write(project, {'path': 'models/report.sql', 'content': 'SELECT 1'})
    assert not response['success'] and chat.call_count == 1 and repair.await_count == 1
    packet = response['extraction_failure_evidence']
    assert packet['phases']['fast']['execution_observation'] == 'executed_empty'
    assert packet['phases']['repair']['execution_observation'] == 'unverified'
    assert packet['selected_sql'] == sql and not packet['accepted_for_delivery']
    assert agent.module_calls[-1]['extraction_failure_evidence'] == packet
    assert (project / 'models/report.sql').read_text() == 'SELECT 0 AS original'
