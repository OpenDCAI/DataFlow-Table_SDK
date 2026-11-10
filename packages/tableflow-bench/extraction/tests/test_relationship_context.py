import json

import duckdb
import pytest

from extraction.spider2_dbt.public_inputs import compile_public_select
from tableflow.extraction.core.context_retrieval import rank_relationship_definitions


def definition(name='transactions', columns=None, sql='SELECT transaction_id, customer_id FROM raw'):
    return {'name': name, 'path': 'models/' + name + '.sql', 'source_sha256': 'a' * 64,
            'sql': sql, 'output_columns': columns or ['transaction_id', 'customer_id']}


def test_key_cooccurrence_supplies_full_definition_not_a_business_assertion():
    report = rank_relationship_definitions(['transaction_id', 'customer_id'], [definition()])
    assert report['documents'][0]['matched_requested_keys'] == ['customer_id', 'transaction_id']
    assert report['documents'][0]['sql'] == definition()['sql']
    assert 'Not a verified foreign key' in report['scope']


def test_one_key_or_generic_id_is_not_enough():
    assert not rank_relationship_definitions(['customer_id'], [definition()])['documents']
    assert not rank_relationship_definitions(['id', 'customer_id'], [definition()])['documents']


def test_duplicate_names_and_excluded_generated_results_are_not_suggested():
    assert not rank_relationship_definitions(['transaction_id', 'customer_id'],
        [definition(), definition()])['documents']
    assert not rank_relationship_definitions(['transaction_id', 'customer_id'],
        [definition()], excluded_names=['TRANSACTIONS'])['documents']


def test_bounded_context_never_truncates_executable_definition():
    report = rank_relationship_definitions(['transaction_id', 'customer_id'],
        [definition(sql='SELECT ' + 'x' * 10000)], maximum_characters=1000)
    assert report['documents'] == [] and report['encoded_characters'] == 2


def test_wider_key_coverage_ranks_first_and_order_is_stable():
    report = rank_relationship_definitions(['transaction_id', 'customer_id', 'product_id'], [definition(),
        definition('detail', ['transaction_id', 'customer_id', 'product_id'])], maximum_documents=1)
    assert report['documents'][0]['name'] == 'detail'
    assert len(json.dumps(report['documents'], ensure_ascii=False)) == report['encoded_characters']


def test_static_partition_metadata_does_not_change_logical_select():
    text = "{{ config(partition_by={'field':'id','data_type':'integer'},cluster_by=['id']) }} SELECT id FROM {{ ref('raw') }}"
    sql = compile_public_select(text, {'raw': ('main', 'raw')}, [])
    with duckdb.connect() as db:
        db.execute('CREATE TABLE raw AS SELECT * FROM range(3) t(id)')
        assert db.execute(sql).fetchall() == [(0,), (1,), (2,)]


@pytest.mark.parametrize('config', ["pre_hook='DELETE FROM raw'", "partition_by=read_secret()",
                                    "materialized='incremental', partition_by='id'"])
def test_partition_allowance_does_not_allow_hooks_dynamic_code_or_incremental(config):
    with pytest.raises(ValueError):
        compile_public_select('{{ config(' + config + ') }} SELECT id FROM raw', {'raw': ('main', 'raw')}, [])
