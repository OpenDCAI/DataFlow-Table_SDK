from copy import deepcopy
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from tableflow.extraction import rank_calculation_definitions
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent


@pytest.fixture(autouse=True)
def prototype_import_path(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))


def definition(name='team_summary', **extra):
    row = {'name': name, 'path': name + '.sql', 'sql': 'WITH grouped AS ('
        'SELECT department,sum(amount) AS total,sum(tax) AS tax,count(*) AS events FROM invoices GROUP BY department'
        ') SELECT * FROM grouped', **extra}
    row['source_sha256'] = hashlib.sha256(row['sql'].encode()).hexdigest()
    return row


def test_complete_cte_projection_metrics_are_ranked_without_changing_caller_data():
    rows = [definition(), definition('noise', sql='SELECT team,id,name FROM users')]
    before = deepcopy(rows)
    result = rank_calculation_definitions('Summary by team', ['team', 'total', 'tax', 'events'], rows)
    assert len(result['documents']) == 1
    selected = result['documents'][0]
    assert selected['matched_output_columns'] == ['events', 'tax', 'total']
    assert selected['sql'] == rows[0]['sql'] and selected['sql_truncated'] is False
    assert result['encoded_characters'] == len(json.dumps(result['documents'], ensure_ascii=False))
    assert 'not a target answer' in result['scope']
    assert rows == before
    assert result == rank_calculation_definitions('Summary by team', ['team', 'total', 'tax', 'events'], rows[::-1])


@pytest.mark.parametrize('rows', [
    [definition(declared_disabled=True)], [definition(), definition()],
    [definition(sql='SELECT team,total,tax,events FROM invoices')],
    [definition(sql="SELECT count(*) AS total,team,tax FROM {{ mystery() }} GROUP BY team,tax")],
    [definition(sql='SELECT * FROM invoices')],
])
def test_absent_ambiguous_unknown_or_noncalculated_evidence_abstains(rows):
    assert rank_calculation_definitions('', ['team', 'total', 'tax', 'events'], rows)['documents'] == []


def test_no_truncated_examples_or_budget_escape_and_target_is_excluded():
    row = definition()
    assert not rank_calculation_definitions('', ['total', 'tax', 'events'], [row], maximum_characters=20)['documents']
    assert not rank_calculation_definitions('', ['total', 'tax', 'events'], [row], excluded_names=['TEAM_SUMMARY'])['documents']
    assert not rank_calculation_definitions('', ['total', 'tax', 'events'], [row], maximum_documents=0)['documents']
    assert not rank_calculation_definitions('', ['team', 'total'], [row])['documents']
    with pytest.raises(ValueError):
        rank_calculation_definitions('', ['total'], [row], maximum_characters=1)


@pytest.mark.parametrize('enabled', [False, True])
def test_real_entry_receives_only_advisory_complete_calculation_evidence(tmp_path, enabled):
    from worklist_calculation_context import CalculationContextWorklistGenerator
    workspace = tmp_path / 'project'
    (workspace / 'models').mkdir(parents=True)
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute("CREATE TABLE invoices AS SELECT 'A' AS team,5 AS amount,1 AS tax")
    (workspace / 'models/report.yml').write_text('models:\n- name: report\n  columns:\n'
        '  - name: team\n  - name: total\n  - name: tax\n  - name: events\n')
    root = Path(__file__).resolve().parents[4]
    agent = CalculationContextWorklistGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=root / 'src', profile='enhanced', agent_mode='project_actions',
        module_input_mode='logical', module_generation_mode='contract_first')
    agent._objective = 'Summary of total amount, tax and event count by team.'
    agent.request_budget_state = {'limit': 20, 'used': 0}
    agent.calculation_context_enabled = enabled
    agent._supplied_calculations = [definition()]
    agent.runtime_metadata['calculation_context'] = {'retrievals': []}

    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]
        context = json.loads(packet['semantic_context'])
        assert context['untrusted_sql_proposal'] is None
        if enabled:
            reference = context['related_calculation_definitions']['documents'][0]
            assert reference['sql'] == definition()['sql'] and reference['sql_truncated'] is False
        else:
            assert 'related_calculation_definitions' not in context
        assert [table['name'] for table in packet['tables']] == ['invoices']
        return {'content': '{"sql":"SELECT team,sum(amount) AS total,sum(tax) AS tax,count(*) AS events FROM invoices GROUP BY team"}',
                'usage': {}}

    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model):
        result = agent._write(workspace, {'path': 'models/report.sql', 'model_intent': agent._objective})
    assert result['success'] and model.call_count == 1
    assert agent.request_budget_state == {'limit': 20, 'used': 0}
    assert len(agent.runtime_metadata['calculation_context']['retrievals']) == int(enabled)


def test_definition_snapshot_never_absorbs_later_generated_sql(tmp_path):
    from worklist_calculation_context import snapshot_supplied_calculations
    (tmp_path / 'models').mkdir()
    original = tmp_path / 'models/original.sql'
    original.write_text(definition()['sql'])
    rows, reason = snapshot_supplied_calculations(tmp_path)
    original.write_text('SELECT 0 AS changed')
    (tmp_path / 'models/new_target.sql').write_text('SELECT 1 AS answer')
    assert not reason and len(rows) == 1
    assert rows[0]['name'] == 'original' and rows[0]['sql'] == definition()['sql']
