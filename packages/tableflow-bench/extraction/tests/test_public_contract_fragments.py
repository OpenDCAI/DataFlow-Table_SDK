"""No-provider metadata compatibility and conflict regression tests."""

from copy import deepcopy
import json
from pathlib import Path
import sys
from unittest.mock import patch

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
from public_contract_fragments import public_fragments, resolve_fragments


def fragment(contract, path='models/schema.yml'):
    return {'contract': contract, 'path': path, 'sha256': 'f' * 64}


def test_compatible_tests_subset_does_not_erase_full_schema():
    fields = {'name': 'daily', 'description': 'Count reviews per day and sentiment.',
              'columns': [{'name': 'count', 'description': 'Number of reviews'},
                          {'name': 'sentiment'}, {'name': 'day'}, {'name': 'key'}]}
    tests = {'name': 'daily', 'columns': [{'name': 'key', 'tests': ['unique', 'not_null']},
                                        {'name': 'sentiment', 'tests': [{'accepted_values': {'values': ['good', 'bad']}}]}]}
    rows = [fragment(tests), fragment(fields, 'models/agg/docs.yml')]
    before = deepcopy(rows)
    result = resolve_fragments(rows)
    assert result['status'] == 'compatible_fragments'
    assert [c['name'] for c in result['contract']['columns']] == ['count', 'sentiment', 'day', 'key']
    assert result['contract']['columns'][-1]['tests'] == ['unique', 'not_null']
    assert result['contract']['description'] == fields['description']
    assert rows == before
    assert resolve_fragments(rows[::-1])['contract'] == result['contract']


@pytest.mark.parametrize('left,right', [
    ({'description': 'daily'}, {'description': 'monthly'}),
    ({'columns': [{'name': 'a', 'description': 'gross'}]}, {'columns': [{'name': 'a', 'description': 'net'}]}),
    ({'columns': [{'name': 'a'}, {'name': 'b'}]}, {'columns': [{'name': 'b'}, {'name': 'a'}]}),
    ({'columns': [{'name': 'a'}]}, {'columns': [{'name': 'b'}]}),
    ({'columns': [{'name': 'a', 'tests': [{'accepted_values': {'values': [1]}}]}]},
     {'columns': [{'name': 'a', 'tests': [{'accepted_values': {'values': [2]}}]}]}),
    ({'config': {'materialized': 'table'}}, {'config': {'materialized': 'view'}}),
])
def test_real_conflicts_abstain_without_selecting_a_file(left, right):
    result = resolve_fragments([fragment({'name': 'x', **left}), fragment({'name': 'x', **right}, 'models/docs.yml')])
    assert result['status'] == 'ambiguous'
    assert result['contract'] == {}
    assert len(result['sources']) == 2


def test_single_and_missing_contracts_preserve_legacy_behavior():
    assert resolve_fragments([])['status'] == 'missing'
    row = {'name': 'x', 'columns': [{'name': 'id'}]}
    assert resolve_fragments([fragment(row)])['contract'] == row


def test_empty_and_absent_fields_can_be_completed_but_not_overwritten():
    result = resolve_fragments([fragment({'name': 'x', 'description': ''}),
                                fragment({'name': 'x', 'description': 'Public meaning', 'meta': {'owner': 'finance'}})])
    assert result['status'] == 'compatible_fragments'
    assert result['contract']['description'] == 'Public meaning'


def test_only_public_models_are_scanned_and_bad_yaml_is_local(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    (models / 'docs.yml').write_text('models:\n- name: x\n  description: Public meaning\n', encoding='utf-8')
    (models / 'broken.yml').write_text('models: [\n', encoding='utf-8')
    (tmp_path / 'hidden.yml').write_text('models:\n- name: x\n  description: Private\n', encoding='utf-8')
    rows, errors = public_fragments(tmp_path)
    assert resolve_fragments(rows['x'])['contract']['description'] == 'Public meaning'
    assert errors == [{'path': 'models/broken.yml', 'reason': 'invalid_yaml'}]


def test_duplicate_columns_and_test_names_are_not_silently_selected():
    for columns in ([{'name': 'x'}, {'name': 'x'}], [{'name': 'x', 'tests': ['unique', 'unique']} ]):
        result = resolve_fragments([fragment({'name': 'm', 'columns': columns}),
                                    fragment({'name': 'm', 'columns': [{'name': 'x', 'tests': ['not_null']}]})])
        assert result['status'] == 'ambiguous'


@pytest.mark.parametrize('enabled', [False, True])
def test_actual_entry_receives_compatible_contract_without_extra_model_calls(tmp_path, enabled):
    from extraction.spider2_dbt import module_adapter
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from worklist_contract_fragments import CompatibleContractWorklistGenerator

    workspace = tmp_path / 'project'
    models = workspace / 'models'
    models.mkdir(parents=True)
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute("CREATE TABLE invoices AS SELECT 'A' AS team,5 AS amount")
    (models / 'report.yml').write_text('models:\n- name: report\n  description: Total amount per team.\n'
        '  columns:\n  - name: team\n  - name: total\n', encoding='utf-8')
    (models / 'tests.yml').write_text('models:\n- name: report\n  columns:\n'
        '  - name: team\n    tests: [not_null]\n', encoding='utf-8')
    root = Path(__file__).resolve().parents[4]
    agent = CompatibleContractWorklistGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=root / 'src', profile='enhanced', agent_mode='project_actions',
        module_input_mode='logical', module_generation_mode='contract_first')
    agent._objective = 'Summary of total amount by team.'
    agent.request_budget_state = {'limit': 20, 'used': 0}
    agent.calculation_context_enabled = False
    agent.compatible_contract_fragments_enabled = enabled
    original = module_adapter.model_contract

    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]
        context = json.loads(packet['semantic_context'])
        contract = context['public_model_contract']
        assert bool(contract) == enabled
        if enabled:
            assert [c['name'] for c in contract['columns']] == ['team', 'total']
            assert contract['columns'][0]['tests'] == ['not_null']
            assert 'Total amount per team.' in messages[1]['content']
        return {'content': '{"sql":"SELECT team,sum(amount) AS total FROM invoices GROUP BY team"}', 'usage': {}}

    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model):
        result = agent._write(workspace, {'path': 'models/report.sql', 'model_intent': agent._objective})
    if enabled:
        assert result['success'], result
        assert model.call_count == 1
    else:
        assert not result['success'] and not result['contract_first_eligible']
        assert model.call_count == 0
    assert module_adapter.model_contract is original
    assert bool(agent.runtime_metadata.get('compatible_contract_fragments')) == enabled
    assert agent.request_budget_state == {'limit': 20, 'used': 0}
