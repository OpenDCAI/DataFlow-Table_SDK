from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from tableflow.extraction.core.context_retrieval import rank_ordering_examples


def example(name='balance_ranking', function='RANK', source='customer_summary'):
    return {'name': name, 'path': name + '.sql',
        'sql': "WITH x AS (SELECT * FROM {{ ref('" + source + "') }}) "
               'SELECT ' + function + '() OVER (ORDER BY balance DESC) AS rank, customer_name, balance '
               'FROM x ORDER BY balance DESC LIMIT 20'}


def retrieve(rows, **kwargs):
    return rank_ordering_examples('Rank the top 10 customers by revenue.',
        ['rank', 'customer_name', 'revenue'], rows, ['customer_summary'], **kwargs)


def test_two_shared_output_roles_and_exact_input_lineage_are_sufficient():
    rows = [example()]
    before = deepcopy(rows)
    result = retrieve(rows)
    selected = result['documents'][0]
    assert selected['matched_output_columns'] == ['customer_name', 'rank']
    assert selected['observed_ranking_convention'] == 'Rank'
    assert selected['input_names'] == ['customer_summary']
    assert selected['sql'] == rows[0]['sql'] and not selected['sql_truncated']
    assert result['encoded_characters'] == len(json.dumps(result['documents'], ensure_ascii=False))
    assert rows == before


def test_conflicting_tie_conventions_abstain():
    result = retrieve([example(), example('other', 'ROW_NUMBER')])
    assert not result['documents'] and result['ambiguous_conventions']


@pytest.mark.parametrize('rows', [
    [example(source='unrelated_customers')],
    [example(), example()],
    [{**example(), 'declared_disabled': True}],
    [{**example(), 'sql': 'SELECT rank,customer_name,balance FROM customer_summary'}],
    [{**example(), 'sql': 'SELECT * FROM {{ unknown_macro() }}'}],
    [{**example(), 'sql': 'SELECT RANK() OVER (PARTITION BY team ORDER BY balance DESC) AS rank,customer_name '
        'FROM customer_summary'}],
])
def test_unrelated_or_unverifiable_examples_do_not_enter_context(rows):
    assert not retrieve(rows)['documents']


def test_target_excluded_and_sql_not_truncated():
    assert not retrieve([example()], excluded_names=['BALANCE_RANKING'])['documents']
    assert not retrieve([example()], maximum_characters=50)['documents']
    assert not retrieve([example()], maximum_documents=0)['documents']
    with pytest.raises(ValueError):
        retrieve([example()], maximum_characters=1)


def test_no_ordering_request_or_no_lineage_no_example():
    assert not rank_ordering_examples('Show customer names', ['rank', 'customer_name'], [example()],
        ['customer_summary'])['documents']
    assert not rank_ordering_examples('Rank customers', ['rank', 'customer_name'], [example()], [])['documents']


@pytest.mark.parametrize('enabled', [False, True])
def test_real_entry_receives_same_input_example_without_extra_calls(tmp_path, monkeypatch, enabled):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
    from worklist_calculation_context import CalculationContextWorklistGenerator
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

    workspace = tmp_path / 'project'
    (workspace / 'models').mkdir(parents=True)
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute("CREATE TABLE customer_summary AS SELECT 'A' AS customer_name,10 AS revenue,15 AS balance")
    (workspace / 'models/report.yml').write_text('models:\n- name: report\n'
        '  description: Rank the top 10 customers by revenue.\n  columns:\n'
        '  - name: rank\n  - name: customer_name\n  - name: revenue\n')
    root = Path(__file__).resolve().parents[4]
    agent = CalculationContextWorklistGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=root / 'src', profile='enhanced', agent_mode='project_actions',
        module_input_mode='logical', module_generation_mode='contract_first')
    agent._objective = 'Rank the top 10 customers by revenue.'
    agent.request_budget_state = {'limit': 20, 'used': 0}
    agent.calculation_context_enabled = True
    agent.ordering_context_enabled = enabled
    agent._supplied_calculations = [example()]
    agent.runtime_metadata['calculation_context'] = {'retrievals': []}

    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]
        context = json.loads(packet['semantic_context'])
        if enabled:
            reference = context['related_calculation_definitions']['documents'][0]
            assert reference['selection_reason'] == 'same_input_ordering_example'
            assert reference['input_names'] == ['customer_summary']
        else:
            assert 'related_calculation_definitions' not in context
        return {'content': json.dumps({'sql': 'SELECT RANK() OVER (ORDER BY revenue DESC) AS rank,'
            'customer_name,revenue FROM customer_summary ORDER BY revenue DESC LIMIT 10'}), 'usage': {}}

    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model):
        result = agent._write(workspace, {'path': 'models/report.sql', 'model_intent': agent._objective})
    assert result['success'] and model.call_count == 1
    assert agent.request_budget_state['used'] == 0
