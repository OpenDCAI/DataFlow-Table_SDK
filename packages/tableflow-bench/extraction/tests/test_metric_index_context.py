import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent


@pytest.fixture(autouse=True)
def prototype_path(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))


def definition():
    sql = ('WITH raw AS (SELECT team,amount AS received,tax FROM invoices WHERE amount>=0), '
           'grouped AS (SELECT team,SUM(received) AS total,SUM(tax) AS tax,COUNT(*) AS events '
           'FROM raw GROUP BY team) SELECT * FROM grouped')
    return {'name': 'team_summary', 'path': 'models/team_summary.sql', 'sql': sql,
            'source_sha256': hashlib.sha256(sql.encode()).hexdigest()}


@pytest.mark.parametrize('enabled', [False, True])
def test_actual_entry_receives_index_and_unchanged_complete_source_once(tmp_path, enabled):
    from worklist_metric_index_context import MetricIndexContextWorklistGenerator
    workspace = tmp_path / 'project'
    (workspace / 'models').mkdir(parents=True)
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute("CREATE TABLE invoices AS SELECT 'A' AS team,5 AS amount,1 AS tax")
    (workspace / 'models/report.yml').write_text('models:\n- name: report\n  columns:\n'
        '  - name: team\n  - name: total\n  - name: tax\n  - name: events\n')
    root = Path(__file__).resolve().parents[4]
    agent = MetricIndexContextWorklistGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=root / 'src', profile='enhanced', agent_mode='project_actions',
        module_input_mode='logical', module_generation_mode='contract_first')
    agent._objective = 'Summary of total amount, tax and event count by team.'
    agent.request_budget_state = {'limit': 20, 'used': 0}
    agent.calculation_context_enabled = True
    agent.ordering_context_enabled = True
    agent.metric_index_enabled = enabled
    agent._supplied_calculations = [definition()]
    agent.runtime_metadata['calculation_context'] = {'retrievals': []}

    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]
        context = json.loads(packet['semantic_context'])
        reference = context['related_calculation_definitions']['documents'][0]
        assert reference['sql'] == definition()['sql']
        assert ('calculation_index' in reference) == enabled
        assert len(json.dumps(context['related_calculation_definitions'], ensure_ascii=False)) <= 6000
        if enabled:
            assert reference['calculation_index']['fields']
            assert 'COUNT' in json.dumps(reference['calculation_index'])
        assert [table['name'] for table in packet['tables']] == ['invoices']
        return {'content': '{"sql":"SELECT team,sum(amount) AS total,sum(tax) AS tax,count(*) AS events FROM invoices WHERE amount>=0 GROUP BY team"}',
                'usage': {}}

    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model):
        result = agent._write(workspace, {'path': 'models/report.sql', 'model_intent': agent._objective})
    assert result['success'] and model.call_count == 1
    assert agent.request_budget_state == {'limit': 20, 'used': 0}
    assert bool(agent.runtime_metadata.get('metric_index')) == enabled


def test_index_omits_whole_field_when_budget_cannot_fit():
    from worklist_metric_index_context import metric_index
    row = definition()
    result = metric_index(row, ['total', 'tax', 'events'], [], maximum_characters=5)
    assert not result['fields'] and result['omitted_field_names']
    assert row['sql'] == definition()['sql']


def test_combined_budget_removes_index_fields_never_supplied_sql():
    from worklist_metric_index_context import bounded_index_packet
    row = definition()
    packet = {'documents': [row], 'scope': 'Complete original SQL'}
    original = json.dumps(packet)
    assert bounded_index_packet(packet, ['total', 'tax', 'events'], [], maximum_characters=10) is None
    result = bounded_index_packet(packet, ['total', 'tax', 'events'], [], maximum_characters=1600)
    assert result is not None and len(json.dumps(result, ensure_ascii=False)) <= 1600
    assert result['documents'][0]['sql'] == row['sql']
    assert json.dumps(packet) == original


def test_actual_public_reference_fits_with_key_metric_index_and_full_sql():
    from worklist_calculation_context import snapshot_supplied_calculations
    from worklist_metric_index_context import bounded_index_packet
    from tableflow.extraction.core.context_retrieval import rank_calculation_definitions
    from tableflow.extraction.core.output_contract import declared_projection_columns
    root = Path(__file__).resolve().parents[4]
    project = root / 'external/spider2-upstream/spider2-dbt/examples/f1001'
    if not project.exists():
        pytest.skip('Optional original public project is not installed.')
    rows, reason = snapshot_supplied_calculations(project)
    assert not reason
    definition = next(row for row in rows if row['name'] == 'finishes_by_constructor')
    columns = declared_projection_columns(definition['sql'])
    packet = rank_calculation_definitions('', columns, rows)
    indexed = bounded_index_packet(packet, columns, rows)
    assert indexed and len(json.dumps(indexed, ensure_ascii=False)) <= 6000
    assert indexed['documents'][0]['sql'] == definition['sql']
    assert 'pole_positions' in [row['field'] for row in indexed['documents'][0]['calculation_index']['fields']]
