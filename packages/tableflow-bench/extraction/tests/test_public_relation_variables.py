"""Literal relation variables preserve public lineage without arbitrary Jinja."""

import json
import hashlib
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.module_context import logical_dependency_context
from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from extraction.spider2_dbt.public_inputs import compile_public_select, build_public_input_plan
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent


ROOT = Path(__file__).resolve().parents[4]
BINDINGS = {'people': ('main', 'people'), 'purchases': ('main', 'purchases')}


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        yield


def compile_vars(text, values):
    return compile_public_select(text, BINDINGS, [], relation_variables=values)


def test_complete_relation_references_and_nested_variables_are_resolved_without_sql_guesses():
    values = {'customers': "{{ ref('paying') }}", 'alias': "{{ var('customers') }}"}
    assert compile_vars("SELECT * FROM {{ var('alias') }}", values) == 'SELECT * FROM "paying"'
    assert compile_vars("SELECT * FROM {{ var('missing','people') }}", {}) == 'SELECT * FROM "people"'
    assert compile_vars("SELECT * FROM {{ var('relation') }}", {'relation': 'people'}) == 'SELECT * FROM "people"'
    for _ in range(5):
        assert compile_vars("SELECT * FROM {{ var('alias') }}", values) == 'SELECT * FROM "paying"'


@pytest.mark.parametrize('template,value', [
    ("SELECT {{ var('x') }} FROM people", 'people'),
    ("SELECT * FROM people WHERE id = {{ var('x') }}", 'people'),
    ("SELECT * FROM people ORDER BY id {{ var('x') }}", 'DESC'),
    ("SELECT * FROM prefix_{{ var('x') }}", 'people'),
    ("SELECT * FROM {{ var('x') }}.suffix", 'people'),
    ("SELECT * FROM {{ var('x') }}", 123),
    ("SELECT * FROM {{ var('x') }}", "{{ env_var('SECRET') }}"),
    ("SELECT * FROM {{ var('x') }}", "{{ arbitrary_macro() }}"),
    ("SELECT * FROM {{ var('x') }}", '(SELECT * FROM people)'),
    ("SELECT * FROM {{ var('x') }}", 'people; DROP TABLE people'),
    ("SELECT * FROM {{ var('x') }}", 'SELECT'),
    ("SELECT * FROM {{ var('x') }}", "{{ ref('people') }} AS p"),
    ("SELECT * FROM {{ var('x') }}", "{{ ref('people') | lower }}"),
    ("WITH people AS (SELECT 1) SELECT * FROM {{ var('x') }}", 'people'),
])
def test_non_relational_dynamic_or_shadowed_variables_are_explicitly_unsupported(template, value):
    with pytest.raises((ValueError, SyntaxError)):
        compile_vars(template, {'x': value})


def test_defaults_are_not_recursively_rendered_and_variable_cycles_are_rejected():
    with pytest.raises(ValueError):
        compile_vars('SELECT * FROM {{ var("missing", "{{ ref(\'people\') }}") }}', {})
    with pytest.raises(ValueError):
        compile_vars("SELECT * FROM {{ var('a') }}", {'a': "{{ var('b') }}", 'b': "{{ var('a') }}"})
    with pytest.raises(ValueError):
        compile_public_select("SELECT * FROM {{ var('a') }}", BINDINGS, [])


def make_project(tmp_path):
    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text("name: app\nvars:\n"
        "  selected: people\n  app:\n    selected: \"{{ ref('paying') }}\"\n"
        "  other_package:\n    selected: purchases\n")
    (tmp_path / 'models/paying.sql').write_text("SELECT p.* FROM {{ ref('people') }} p WHERE EXISTS "
        "(SELECT 1 FROM {{ ref('purchases') }} o WHERE o.person_id=p.id)")


def test_current_root_package_scope_wins_and_unrelated_package_vars_do_not_leak(tmp_path):
    make_project(tmp_path)
    proposal = "SELECT 9999 AS output_guess FROM {{ var('selected') }}"
    context = logical_dependency_context(tmp_path, proposal, BINDINGS, cli_vars={})
    plan = build_public_input_plan(proposal, BINDINGS, context)
    assert plan['status'] == 'ready' and plan['requested_inputs'] == ['paying']
    assert 'WHERE EXISTS' in plan['definitions'][0]['sql']
    assert '9999' not in plan['definitions'][0]['sql']
    assert 'selected' in context['public_dbt_vars']
    assert {row['source_sha256'] for row in context['public_dbt_vars']['selected']} == {
        hashlib.sha256((tmp_path / 'dbt_project.yml').read_bytes()).hexdigest()}


def test_unknown_cli_state_truncated_and_ambiguous_evidence_never_uses_a_default(tmp_path):
    make_project(tmp_path)
    proposal = "SELECT * FROM {{ var('selected','people') }}"
    for cli_vars in (None, {'selected': 'purchases'}):
        context = logical_dependency_context(tmp_path, proposal, BINDINGS, cli_vars=cli_vars)
        assert build_public_input_plan(proposal, BINDINGS, context)['status'] == 'unsupported'
    context = logical_dependency_context(tmp_path, proposal, BINDINGS, cli_vars={})
    scoped = next(row for row in context['public_dbt_vars']['selected'] if row['scope'] == 'app')
    context['public_dbt_vars']['selected'].append(dict(scoped))
    assert build_public_input_plan(proposal, BINDINGS, context)['status'] == 'unsupported'
    context['public_dbt_vars']['selected'] = [{'truncated': True}]
    assert build_public_input_plan(proposal, BINDINGS, context)['status'] == 'unsupported'


def test_simple_default_can_be_used_with_confirmed_root_and_no_cli_overrides(tmp_path):
    make_project(tmp_path)
    proposal = "SELECT * FROM {{ var('absent','people') }}"
    context = logical_dependency_context(tmp_path, proposal, BINDINGS, cli_vars={})
    assert build_public_input_plan(proposal, BINDINGS, context)['requested_inputs'] == ['people']


def test_dependency_package_variables_are_not_accidentally_resolved_as_root_vars(tmp_path):
    make_project(tmp_path)
    package = tmp_path / 'dbt_packages/other/models'
    package.mkdir(parents=True)
    (package / 'from_package.sql').write_text("SELECT * FROM {{ var('selected') }}")
    proposal = "SELECT * FROM {{ ref('from_package') }}"
    context = logical_dependency_context(tmp_path, proposal, BINDINGS, cli_vars={})
    assert build_public_input_plan(proposal, BINDINGS, context)['status'] == 'unsupported'


def test_real_public_entry_consumes_preserved_variable_input_and_source_rows_remain_unchanged(tmp_path):
    make_project(tmp_path)
    with duckdb.connect(str(tmp_path / 'project.duckdb')) as db:
        db.execute("CREATE TABLE people AS SELECT i AS id,'Person '||i AS name FROM range(3) t(i)")
        db.execute('CREATE TABLE purchases AS SELECT 1 AS person_id')
    original = (tmp_path / 'dbt_project.yml').read_bytes()
    agent = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', module_input_mode='logical')
    agent._objective = 'Names of paying customers.'
    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n')[1])[0]
        assert [row['name'] for row in packet['tables']] == ['paying']
        return {'content': '{"sql":"SELECT name FROM paying"}', 'usage': {}}
    with patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model:
        response = agent._write(tmp_path, {'path': 'models/report.sql',
            'content': "SELECT name FROM {{ var('selected') }}"})
    assert response['success'] and model.call_count == 1
    assert agent.module_calls[0]['input_scope']['effective_mode'] == 'logical'
    with duckdb.connect(str(tmp_path / 'project.duckdb'), read_only=True) as db:
        assert db.execute((tmp_path / 'models/report.sql').read_text()).fetchall() == [('Person 1',)]
        assert db.execute('SELECT count(*) FROM people').fetchone()[0] == 3
    assert (tmp_path / 'dbt_project.yml').read_bytes() == original


@pytest.mark.parametrize('flag', [['--vars', '{selected: purchases}'], ['--vars={selected: purchases}']])
def test_prior_cli_override_is_recorded_not_prohibited_or_guessed(tmp_path, flag):
    make_project(tmp_path)
    agent = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', module_input_mode='logical')
    with patch('extraction.spider2_dbt.module_adapter.OurDbtGenerator._run_dbt', return_value={'success': True}) as run:
        assert agent._run_dbt(tmp_path, {'command': 'run', 'options': flag})['success']
        assert run.call_count == 1
    assert agent.runtime_metadata['cli_variable_override_seen']


def test_cli_override_disables_variable_narrowing_and_fallback_is_visible_to_the_caller(tmp_path):
    make_project(tmp_path)
    with duckdb.connect(str(tmp_path / 'project.duckdb')) as db:
        db.execute("CREATE TABLE people AS SELECT 1 AS id,'Alice' AS name")
        db.execute('CREATE TABLE purchases AS SELECT 1 AS person_id')
    agent = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', module_input_mode='logical')
    agent._objective = 'Customer names.'
    with patch('extraction.spider2_dbt.module_adapter.OurDbtGenerator._run_dbt', return_value={'success': True}):
        agent._run_dbt(tmp_path, {'command': 'run', 'options': ['--vars', '{selected: other}']})
    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n')[1])[0]
        assert {row['name'] for row in packet['tables']} == {'people', 'purchases'}
        return {'content': '{"sql":"SELECT name FROM people"}', 'usage': {}}
    with patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model:
        response = agent._write(tmp_path, {'path': 'models/report.sql',
            'content': "SELECT name FROM {{ var('selected') }}"})
    assert response['success'] and model.call_count == 1
    assert not response['input_scope_warning']['upstream_scope_verified']
    assert response['input_scope_warning']['effective_mode'] == 'all'
    assert agent.module_calls[0]['input_scope']['plan_status'] == 'unsupported'
