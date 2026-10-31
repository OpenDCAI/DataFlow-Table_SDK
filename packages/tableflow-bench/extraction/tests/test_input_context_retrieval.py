"""Input selection receives public evidence, never benchmark answers or new calls."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
import pytest

from tableflow.extraction import rank_input_definitions
from extraction.spider2_dbt.module_adapter import public_project_context, ModuleDbtGenerator
from extraction.spider2_dbt.public_inputs import public_input_references
from extraction.spider2_dbt.runner import OurDbtGenerator


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


def definition(name, description='', sql='SELECT 1', **kwargs):
    return {'name': name, 'path': 'models/' + name + '.sql', 'description': description,
            'sql': sql, **kwargs}


def test_public_population_definition_retrieved_without_task_specific_names():
    rows = [definition('all_accounts', 'All registered accounts'),
            definition('paying_accounts', 'Paying customers with completed purchases',
                'SELECT a.* FROM accounts a JOIN purchases p ON a.id=p.account_id'),
            definition('unrelated', 'Inventory status')]
    result = rank_input_definitions('Details for paying customers', rows)
    assert result['documents'][0]['name'] == 'paying_accounts'
    assert 'JOIN purchases' in result['documents'][0]['sql']
    assert 'NOT authoritative input choices' in result['scope']
    assert result == rank_input_definitions('Details for paying customers', list(reversed(rows)))


def test_only_declared_unambiguous_seed_edges_followed_and_cycles_terminate():
    rows = [definition('report', dependencies=['curated']),
            definition('curated', dependencies=['report']),
            definition('lookalike_curated', dependencies=['invented'])]
    result = rank_input_definitions('', rows, seed_names=['report'])
    assert [row['name'] for row in result['documents']] == ['report', 'curated']
    assert result['documents'][1]['selection_reason'] == 'declared_dependency_of:report'
    assert not rank_input_definitions('', rows, seed_names=['report_unknown'])['documents']


def test_ambiguous_names_do_not_invent_a_dependency_binding():
    rows = [definition('report', dependencies=['upstream']),
            definition('upstream', dependencies=['secret']),
            definition('upstream', path='other/upstream.sql'), definition('secret')]
    assert [row['name'] for row in rank_input_definitions('', rows, seed_names=['report'])['documents']] == ['report']
    assert not rank_input_definitions('', rows, seed_names=['upstream'])['documents']


def test_explicit_seed_dependencies_precede_other_lexical_candidates():
    rows = [definition('report', dependencies=['helper']), definition('helper'),
            definition('billing', 'Monthly revenue')]
    packet = rank_input_definitions('Monthly revenue', rows, seed_names=['report'], maximum_documents=2)
    assert [row['name'] for row in packet['documents']] == ['report', 'helper']


def test_seed_ranking_order_is_retained_before_deeper_dependencies():
    rows = [definition('z_report', dependencies=['helper']), definition('helper'), definition('a_report')]
    packet = rank_input_definitions('', rows, seed_names=['z_report', 'a_report', 'z_report'])
    assert [row['name'] for row in packet['documents']] == ['z_report', 'a_report', 'helper']


def test_long_sql_shows_both_ends_without_claiming_complete_definition():
    sql = 'SELECT id FROM customers\n' + '-- context\n' * 600 + 'WHERE paid IS TRUE'
    row = rank_input_definitions('customers', [definition('customers', sql=sql)])['documents'][0]
    assert row['sql_truncated']
    assert row['sql'].startswith('SELECT id') and row['sql'].endswith('WHERE paid IS TRUE')
    assert len(row['sql']) <= 2400


def test_budget_excludes_disabled_and_never_silently_displays_partial_sql():
    rows = [definition('customers', 'Customers', sql='SELECT 1\n' * 1000),
            definition('customers_disabled', 'Customers', declared_disabled=True)]
    result = rank_input_definitions('customers', rows, maximum_characters=600)
    assert result['encoded_characters'] == len(json.dumps(result['documents'], ensure_ascii=False)) <= 600
    assert len(result['documents']) == 1
    assert result['documents'][0]['sql'] == ''
    assert result['documents'][0]['definition_omitted_for_budget']
    assert result['documents'][0]['sql_truncated']
    assert not rank_input_definitions('customers', rows, maximum_characters=2)['documents']
    assert not rank_input_definitions('customers', rows, maximum_documents=0)['documents']
    assert not rank_input_definitions('unrelated words', rows)['documents']


@pytest.mark.parametrize('kwargs', [dict(maximum_characters=1), dict(maximum_documents=-1),
                                  dict(maximum_definition_characters=1)])
def test_invalid_budgets(kwargs):
    with pytest.raises(ValueError):
        rank_input_definitions('anything', [], **kwargs)


@pytest.mark.parametrize('row', [dict(name='missing'), dict(name='x', sql='SELECT 1', dependencies='not-a-list')])
def test_invalid_definitions(row):
    with pytest.raises(ValueError):
        rank_input_definitions('', [row])


def test_adapter_exposes_population_and_provenance_without_materializing(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    schema = models / 'models.yml'
    schema.write_text('models:\n- name: paying_accounts\n'
                      '  description: Paying customers with completed purchases\n')
    sql = models / 'paying_accounts.sql'
    sql.write_text("SELECT a.* FROM {{ ref('all_accounts') }} a "
                   "JOIN {{ ref('purchases') }} p ON p.id=a.id WHERE p.complete")
    (models / 'all_accounts.sql').write_text('SELECT * FROM raw_accounts')
    before = {str(file): file.read_bytes() for file in models.iterdir()}
    context = public_project_context(tmp_path, {}, objective='Paying customers', context_mode='input_aware')
    relevant = context['relevant_input_definitions']['documents']
    assert relevant[0]['name'] == 'paying_accounts'
    assert relevant[0]['dependencies'] == ['all_accounts', 'purchases']
    assert relevant[0]['source_sha256'] == hashlib.sha256(sql.read_bytes()).hexdigest()
    assert relevant[0]['description_provenance'] == [{'path': 'models/models.yml',
                                                   'sha256': hashlib.sha256(schema.read_bytes()).hexdigest()}]
    assert context['context_budget_used'] <= 12000
    assert {str(file): file.read_bytes() for file in models.iterdir()} == before
    assert 'relevant_input_definitions' not in public_project_context(tmp_path, {})
    assert not list(tmp_path.glob('*.duckdb'))


def test_qualified_dbt_refs_not_resolved_to_an_unqualified_lookalike(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    (models / 'report.sql').write_text("SELECT * FROM {{ ref('other_package', 'helper') }}")
    (models / 'helper.sql').write_text('SELECT 1')
    context = public_project_context(tmp_path, {}, objective='report', context_mode='input_aware')
    rows = context['relevant_input_definitions']['documents']
    assert rows[0]['dependencies'] == ['other_package.helper']
    assert [row['name'] for row in rows] == ['report']


def test_reference_scan_ignores_comments_literals_and_dynamic_calls():
    sql = """-- {{ ref('comment') }}
    SELECT '{{ ref("literal") }}' AS label FROM {{ ref('real') }}
    JOIN {{ ref('package', 'relation') }} ON TRUE
    JOIN {{ source('data', 'orders') }} ON TRUE
    /* {{ ref('block_comment') }} */
    {{ ref(var('dynamic')) }} {{ danger() }}
    """
    assert public_input_references(sql) == ['package.relation', 'real', 'source:data.orders']
    assert public_input_references("SELECT $$ {{ ref('not_an_edge') }} $$") == []


def test_tiny_budget_and_broken_yaml_are_explicit(tmp_path):
    (tmp_path / 'broken.yml').write_text('models: [')
    context = public_project_context(tmp_path, {}, objective='customers', context_mode='input_aware', max_characters=30)
    assert context['context_budget_used'] <= 30
    assert context['unparsed_context_metadata'] == ['broken.yml']


def test_outside_symlink_is_not_exposed(tmp_path):
    outside = tmp_path.parent / (tmp_path.name + '_outside.sql')
    outside.write_text('PRIVATE CONTENT')
    try:
        (tmp_path / 'leak.sql').symlink_to(outside)
    except OSError:
        pytest.skip('Creating symlinks requires a local OS capability.')
    context = public_project_context(tmp_path, {}, objective='private', context_mode='input_aware')
    assert 'PRIVATE CONTENT' not in json.dumps(context)
    assert not context['public_file_inventory']


@pytest.mark.parametrize('profile,expected', [('control', False), ('enhanced', True)])
def test_planning_context_reaches_common_outer_model_only_when_enabled(tmp_path, profile, expected):
    with duckdb.connect(str(tmp_path / 'project.duckdb')) as db:
        db.execute('CREATE TABLE accounts AS SELECT 1 AS id')
    models = tmp_path / 'models'
    models.mkdir()
    (models / 'paying_customers.sql').write_text('SELECT id FROM accounts WHERE id > 0')
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid', api_key='offline',
        dbt_executable='dbt', profile=profile, source_root=Path(__file__).resolve().parents[4] / 'src',
        module_context_mode='input_aware')
    class StopBeforeModel(Exception):
        pass
    with patch.object(OurDbtGenerator, 'run', side_effect=StopBeforeModel):
        with pytest.raises(StopBeforeModel):
            generator.run(SimpleNamespace(instruction='Paying customer details'), workspace=tmp_path)
    assert ('relevant_input_definitions' in generator._public_context) is expected
    seen = []
    def capture(self, messages, allowed_actions, **kwargs):
        seen.extend(messages)
        return {'action': 'submit', 'arguments': {}}, {}
    with patch.object(OurDbtGenerator, '_request_action', new=capture):
        generator._request_action([{'role': 'system', 'content': 'Planning instructions.'}], ['submit'])
    inspection = [row['content'] for row in seen if row['content'].startswith('Batched public project inspection:')]
    assert len(inspection) == 1
    assert ('relevant_input_definitions' in inspection[0]) is expected
    if expected:
        assert 'WHERE id &gt; 0' not in inspection[0]
        assert 'WHERE id > 0' in inspection[0]
        assert 'NOT authoritative input choices' in inspection[0]
