"""Public logical source information must reach the real SQL module."""

import json
from pathlib import Path

import pytest
import yaml

from extraction.spider2_dbt.module_context import logical_dependency_context, module_question, module_documentation, load_public_yaml


def test_context_follows_only_used_existing_models_and_public_variables(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    (tmp_path / 'dbt_project.yml').write_text("name: sample\nvars:\n  sample:\n    user: \"{{ ref('stg_user') }}\"\n  unrelated: secret_unused\n")
    (models / 'metrics.sql').write_text("SELECT user_id, count(*) AS n FROM {{ ref('stg_user') }} GROUP BY user_id")
    (models / 'stg_user.sql').write_text('SELECT * FROM raw_users')
    (models / 'unrelated.sql').write_text('SELECT hidden_unrelated_context')
    docs = logical_dependency_context(tmp_path, "SELECT * FROM {{ ref('metrics') }} JOIN {{ var('user') }} USING(user_id)", {'raw_users': ('main', 'raw_users')})
    assert {row['name'] for row in docs['definitions']} == {'metrics', 'stg_user'}
    assert set(docs['public_dbt_vars']) == {'user'}
    assert 'secret_unused' not in json.dumps(docs)
    assert not docs['truncated']


def test_materialized_aliases_need_no_logical_expansion_and_documentation_is_not_user_intent(tmp_path):
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models/customers.sql').write_text('SELECT anything FROM anything')
    docs = logical_dependency_context(tmp_path, "SELECT * FROM {{ ref('customers') }}", {'customers': ('main', 'customers')})
    assert docs == {}
    question = module_question('List customers', 'models/result.sql', {})
    documentation = module_documentation({}, {'customers': ('main', 'customers')}, 'SELECT * FROM customers ORDER BY name')
    assert 'ORDER BY' not in question and 'SELECT * FROM' not in question
    assert 'ORDER BY' in documentation
    from tableflow.extraction.core.query_contract import query_requirements
    assert not query_requirements(question)['explicit_order']


def test_current_model_intent_is_foreground_and_full_project_remains_background():
    from tableflow.extraction.core.contract_candidates import requirement_texts
    from tableflow.extraction.core.query_contract import query_requirements
    background = 'Build the entire pipeline, join orders and sort the final report by revenue descending.'
    intent = 'Return the category ID and category name lookup, one row per category.'
    question = module_question(background, 'models/category_lookup.sql', {}, model_intent=intent)
    documentation = module_documentation({}, {'raw_categories': ('main', 'raw_categories')},
        'select category_id, name from raw_categories', model_intent=intent, project_background=background)
    payload = json.loads(documentation)
    assert intent in question and background not in question
    assert payload['project_background']['text'] == background
    assert payload['active_model_request']['provenance'] == 'caller_model_intent'
    assert intent in requirement_texts(question, documentation)
    assert background not in requirement_texts(question, documentation)
    assert not query_requirements(question)['explicit_order']


@pytest.mark.parametrize('intent', ['', '   ', ['not text'], 'x' * 2001], ids=['empty', 'blank', 'list', 'oversized'])
def test_invalid_intent_is_not_silently_coerced_or_truncated(intent):
    with pytest.raises(ValueError, match='Model intent'):
        module_question('Project background.', 'models/result.sql', {}, model_intent=intent)


def test_future_or_gold_models_are_not_invented_and_text_budget_is_bounded(tmp_path):
    workspace = tmp_path / 'project'
    (workspace / 'models').mkdir(parents=True)
    (tmp_path / 'gold.sql').write_text('private answer')
    (workspace / 'models/long.sql').write_text('SELECT public_data ' * 100)
    docs = logical_dependency_context(workspace, "{{ ref('long') }} {{ ref('gold') }}", {}, max_characters=30)
    assert sum(len(row['sql']) for row in docs['definitions']) <= 30
    assert docs['truncated']
    assert 'private answer' not in json.dumps(docs)
    assert {'package': None, 'name': 'gold'} in docs['unavailable_references']


def test_dependency_cycles_are_bounded_and_package_models_remain_available(tmp_path):
    package = tmp_path / 'dbt_packages/pkg/models'
    package.mkdir(parents=True)
    (package / 'a.sql').write_text("SELECT * FROM {{ ref('pkg','b') }}")
    (package / 'b.sql').write_text("SELECT * FROM {{ ref('pkg','a') }}")
    docs = logical_dependency_context(tmp_path, "{{ ref('pkg','a') }}", {})
    assert len(docs['definitions']) == 2


def test_declared_source_identifier_and_its_public_var_reach_the_module(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    (tmp_path / 'dbt_project.yml').write_text('vars:\n  public_user_identifier: user_data\n')
    (models / 'source.yml').write_text("sources:\n  - name: app\n    schema: main\n    tables:\n      - name: user\n        identifier: \"{{ var('public_user_identifier') }}\"\n")
    docs = logical_dependency_context(tmp_path, "SELECT * FROM {{ source('app','user') }}", {'user_data': ('main', 'user_data')})
    assert docs['public_sources'][0]['table_name'] == 'user'
    assert docs['public_dbt_vars']['public_user_identifier'][0]['value'] == 'user_data'


def test_root_and_package_variable_scopes_do_not_collapse_into_a_false_cycle(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    package = tmp_path / 'dbt_packages/pkg'
    (package / 'models').mkdir(parents=True)
    (tmp_path / 'dbt_project.yml').write_text("name: app\nvars:\n  app:\n    user: \"{{ ref('stg_user') }}\"\n")
    (package / 'dbt_project.yml').write_text("name: pkg\nvars:\n  pkg:\n    user: \"{{ source('app','user') }}\"\n")
    (package / 'models/stg_user.sql').write_text("SELECT * FROM {{ var('user') }}")
    (package / 'models/source.yml').write_text('sources:\n  - name: app\n    schema: main\n    tables:\n      - name: user\n        identifier: user_data\n')
    docs = logical_dependency_context(tmp_path, "{{ var('user') }}", {'user_data': ()})
    assert {row['scope'] for row in docs['public_dbt_vars']['user']} == {'app', 'pkg'}
    assert docs['public_sources'][0]['identifier'] == 'user_data'


def test_only_referenced_public_macro_definitions_are_documented_not_executed(tmp_path):
    macros = tmp_path / 'dbt_packages/pkg/macros'
    macros.mkdir(parents=True)
    (macros / 'columns.sql').write_text('{% macro expected_columns() %}{{ return(["id", "name"]) }}{% endmacro %}')
    (macros / 'unused.sql').write_text('{% macro unused() %}private_unused_text{% endmacro %}')
    docs = logical_dependency_context(tmp_path, '{{ pkg.expected_columns() }}', {})
    assert len(docs['public_macros']) == 1
    assert docs['public_macros'][0]['name'] == 'expected_columns'
    assert 'private_unused_text' not in json.dumps(docs)


def test_unquoted_jinja_scalars_are_documentation_not_executed_code(tmp_path, monkeypatch):
    monkeypatch.setenv('DOCUMENTATION_SECRET', 'must_not_be_resolved')
    file = tmp_path / 'schema.yml'
    original = ("models:\n  - name: result\n    description: Public result\n"
                "    tests:\n      - accepted_range:\n"
                "          max_value: {{ current_date().year }} # public expression\n"
                "          min_value: 1900\n"
                "vars:\n  private: {{ env_var('DOCUMENTATION_SECRET') }}\n"
                "  already_quoted: \"{{ var('literal') }}\"\n"
                "items:\n  - {{ var('item') }}\n")
    file.write_text(original)
    loaded = load_public_yaml(file)
    assert loaded['models'][0]['tests'][0]['accepted_range']['max_value'] == '{{ current_date().year }}'
    assert loaded['models'][0]['tests'][0]['accepted_range']['min_value'] == 1900
    assert loaded['vars']['private'] == "{{ env_var('DOCUMENTATION_SECRET') }}"
    assert loaded['vars']['already_quoted'] == "{{ var('literal') }}"
    assert loaded['items'] == ["{{ var('item') }}"]
    assert 'must_not_be_resolved' not in json.dumps(loaded)
    assert file.read_text() == original
    from extraction.spider2_dbt.module_adapter import model_contract
    (tmp_path / 'models').mkdir()
    file.rename(tmp_path / 'models/schema.yml')
    assert model_contract(tmp_path, tmp_path / 'models/result.sql')['description'] == 'Public result'


def test_invalid_public_yaml_is_not_silently_ignored(tmp_path):
    file = tmp_path / 'invalid.yml'
    file.write_text('models: [unterminated\n')
    with pytest.raises(yaml.YAMLError):
        load_public_yaml(file)


def test_invalid_metadata_is_preserved_as_bounded_unparsed_documentation(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    broken = models / 'broken.yml'
    original = 'models: [unterminated\n' + '# public documentation\n' * 30
    broken.write_text(original)
    (models / 'valid.sql').write_text('SELECT id FROM raw_data')
    docs = logical_dependency_context(tmp_path, "{{ ref('valid') }}", {}, max_characters=400)
    assert docs['definitions'][0]['name'] == 'valid'
    assert docs['metadata_error_count'] == 1
    row = docs['public_unparsed_metadata'][0]
    assert row['path'] == 'models/broken.yml' and row['error_type'] == 'ParserError'
    assert row['yaml'] and original.startswith(row['yaml'])
    assert docs['truncated'] and row['truncated']
    assert len(row['yaml']) + len(docs['definitions'][0]['sql']) <= 400
    assert broken.read_text() == original
    from extraction.spider2_dbt.module_adapter import model_contract
    assert model_contract(tmp_path, models / 'result.sql') == {}


def test_unparsed_metadata_is_not_dropped_when_no_sql_references_exist(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    (models / 'broken.yml').write_text('models: [unterminated\n')
    docs = logical_dependency_context(tmp_path, 'SELECT * FROM raw_data', {})
    assert docs['public_unparsed_metadata'][0]['yaml'] == 'models: [unterminated\n'
    assert not docs['truncated']
