"""Public input translation must not execute templates or guess bindings."""

import pytest

from extraction.spider2_dbt.public_inputs import compile_public_select, build_public_input_plan


BINDINGS = {'users': ('main', 'raw_users'), 'orders': ('main', 'raw_orders')}
MAPPINGS = [{'source_name': 'app', 'table_name': name, 'identifier': physical, 'schema': 'main'}
            for name, physical in [('users', 'raw_users'), ('orders', 'raw_orders')]]


def test_literal_configuration_and_source_translation_do_not_execute_code():
    sql = "{{ config(materialized='view', bind=False) }} SELECT * FROM {{ source('app','users') }}"
    assert compile_public_select(sql, BINDINGS, MAPPINGS).strip() == 'SELECT * FROM "users"'


@pytest.mark.parametrize('template', [
    "{{ env_var('SECRET') }}", "{{ var('x') }}", "{{ ref('other_package','users') }}",
    "{{ __import__('os').getcwd() }}", "{{ config(pre_hook='DELETE FROM users') }}",
    "{{ config(materialized='incremental') }}", "{% if true %} SELECT 1 {% endif %}",
    "'{{ ref('users') }}'", "-- {{ ref('users') }}\n SELECT 1",
])
def test_unsupported_or_quoted_expressions_are_explicit_fallbacks(template):
    with pytest.raises((ValueError, SyntaxError)):
        compile_public_select(template, BINDINGS, MAPPINGS)


def test_upstream_plan_keeps_membership_logic_without_executing_proposed_answer():
    context = {'public_sources': MAPPINGS, 'definitions': [{'name': 'customers',
        'sql': "SELECT u.id FROM {{ source('app','users') }} u WHERE EXISTS "
               "(SELECT 1 FROM {{ source('app','orders') }} o WHERE o.person_id=u.id)",
        'path': 'models/customers.sql', 'sha256': 'public-source-hash'}]}
    result = build_public_input_plan("SELECT 999999 AS invented_output FROM {{ ref('customers') }}", BINDINGS, context)
    assert result['status'] == 'ready'
    assert result['requested_inputs'] == ['customers']
    assert 'WHERE EXISTS' in result['definitions'][0]['sql']
    assert '999999' not in result['definitions'][0]['sql']
    assert result['definitions'][0]['sha256'] == 'public-source-hash'


def test_missing_and_ambiguous_sources_never_narrow_part_of_an_input_plan():
    result = build_public_input_plan("SELECT * FROM {{ ref('users') }} JOIN {{ ref('missing') }} ON true", BINDINGS, {})
    assert result['status'] == 'unsupported'
    assert result['requested_inputs'] == []
    with pytest.raises(ValueError, match='ambiguous'):
        compile_public_select("SELECT * FROM {{ source('app','users') }}",
                              {**BINDINGS, 'copy': ('main', 'raw_users')}, MAPPINGS)


def test_templates_inside_escaped_sql_strings_do_not_get_rendered():
    text = "SELECT 'Ada''s {{ ref('users') }}' AS message"
    with pytest.raises(ValueError):
        compile_public_select(text, BINDINGS, MAPPINGS)
