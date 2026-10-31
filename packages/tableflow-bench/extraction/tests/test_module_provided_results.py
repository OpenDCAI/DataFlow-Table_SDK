from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator, model_contract
from extraction.spider2_dbt.provided_results import snapshot_provided_relations, prepare_snapshot_reuse
from tableflow.extraction import ExtractionEntry

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    (root / 'models/schema.yml').write_text('models:\n- name: report\n  columns:\n  - name: id\n  - name: value\n  - name: day\n')
    with duckdb.connect(str(root / 'sample.duckdb')) as db:
        db.execute("CREATE TABLE report (id INTEGER, value DECIMAL(10,2), day DATE)")
        db.execute("INSERT INTO report VALUES (1,2.10,DATE '2020-01-01'),(1,2.10,DATE '2020-01-01'),(NULL,NULL,NULL)")
    return root


def plan(workspace, manifest):
    return prepare_snapshot_reuse(workspace, manifest, name='report',
                                  contract=model_contract(workspace, workspace / 'models/report.sql'))


def runner():
    result = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', profile='enhanced',
        module_provided_relation_mode='initial_snapshot')
    result._objective = 'Retrieve the provided report.'
    return result


def test_snapshot_exact_rows_types_duplicates_and_no_model(workspace):
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No API')):
        manifest = snapshot_provided_relations(workspace)
        result = plan(workspace, manifest)
    assert result['status'] == 'candidate'
    assert result['snapshot']['types'] == ['INTEGER', 'DECIMAL(10,2)', 'DATE']
    assert result['snapshot']['observed_rows'] == 3
    with duckdb.connect() as db:
        assert db.execute(result['persistent_sql'].split('\n', 1)[1]).fetchall() == [
            (1, Decimal('2.10'), date(2020, 1, 1)),
            (1, Decimal('2.10'), date(2020, 1, 1)), (None, None, None)]


def test_reuse_real_entry_is_zero_model_and_survives_source_overwrite(workspace):
    agent = runner()
    agent.runtime_metadata['provided_relations'] = snapshot_provided_relations(workspace)
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('DELETE FROM report')
    with patch.object(ExtractionEntry, '_build_agent', side_effect=AssertionError('No model fallback')), \
            patch('requests.sessions.Session.request', side_effect=AssertionError('No API')):
        result = agent._write(workspace, {'path': 'models/report.sql', 'content': 'SELECT 999 AS id'})
    assert result['success'] and result['mechanism'] == 'provided_result_reuse_not_sql_reasoning'
    assert agent.module_calls[0]['input_tokens'] == 0
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('DROP TABLE report')
        assert "materialized='table'" in result['written_sql']
        db.execute('CREATE TABLE report AS ' + result['written_sql'].split('\n', 1)[1])
        (workspace / agent.runtime_metadata['provided_relations']['relations'][0]['snapshot_relative_path']).unlink()
        assert db.execute('SELECT count(*) FROM report').fetchone()[0] == 3


def test_only_initial_tables_eligible_not_later_generated(workspace):
    manifest = snapshot_provided_relations(workspace)
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('CREATE TABLE generated AS SELECT 1 AS id')
    result = prepare_snapshot_reuse(workspace, manifest, name='generated',
        contract={'name': 'generated', 'columns': [{'name': 'id'}]})
    assert result['reason'] == 'no_unambiguous_initial_snapshot'


def test_snapshot_cannot_be_recaptured_after_mutation(workspace):
    snapshot_provided_relations(workspace)
    with pytest.raises(ValueError, match='once'):
        snapshot_provided_relations(workspace)


def test_snapshot_mutation_detected(workspace):
    manifest = snapshot_provided_relations(workspace)
    file = workspace / manifest['relations'][0]['snapshot_relative_path']
    file.write_bytes(b'corrupt')
    assert plan(workspace, manifest)['reason'] == 'snapshot_missing_or_changed'


def test_changed_public_contract_is_not_reused(workspace):
    manifest = snapshot_provided_relations(workspace)
    (workspace / 'models/schema.yml').write_text('models:\n- name: report\n  columns:\n  - name: new_column\n')
    assert plan(workspace, manifest)['reason'] == 'public_contract_changed'


def test_missing_columns_and_ambiguous_schema_are_skips(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('CREATE SCHEMA other')
        db.execute('CREATE TABLE other.report AS SELECT 1 AS id')
    manifest = snapshot_provided_relations(workspace)
    assert not manifest['relations']
    assert len(manifest['skips']) == 2


def test_missing_explicit_column_does_not_invent_it(workspace):
    (workspace / 'models/schema.yml').write_text('models:\n- name: report\n  columns:\n  - name: missing\n')
    manifest = snapshot_provided_relations(workspace)
    assert not manifest['relations']
    assert manifest['skips'][0]['reason'] == 'missing_required_columns'


def test_views_are_not_treated_as_materialized_inputs(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('DROP TABLE report')
        db.execute('CREATE VIEW report AS SELECT random() AS id, 1 AS value, current_date AS day')
    manifest = snapshot_provided_relations(workspace)
    assert not manifest['relations']


def test_stable_provided_view_and_dependencies_are_frozen(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('ALTER TABLE report RENAME TO raw')
        db.execute('CREATE VIEW intermediate AS SELECT * FROM raw')
        db.execute('CREATE VIEW report AS SELECT * FROM intermediate')
    manifest = snapshot_provided_relations(workspace)
    assert len(manifest['relations']) == 1
    assert manifest['relations'][0]['source_relation_type'] == 'VIEW'


def test_view_with_volatile_dependency_is_not_frozen(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('ALTER TABLE report RENAME TO raw')
        db.execute('CREATE VIEW intermediate AS SELECT id,random() AS value,day FROM raw')
        db.execute('CREATE VIEW report AS SELECT * FROM intermediate')
    assert not snapshot_provided_relations(workspace)['relations']


def test_shadowed_builtin_macro_cannot_bypass_view_safety(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('ALTER TABLE report RENAME TO raw')
        db.execute('CREATE MACRO abs(x) AS random()')
        db.execute('CREATE VIEW report AS SELECT id,abs(id) AS value,day FROM raw')
    manifest = snapshot_provided_relations(workspace)
    assert not manifest['relations']
    assert manifest['skips'][0]['reason'] == 'provided_view_has_unexpanded_user_functions'


def test_view_can_qualify_its_own_database(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('ALTER TABLE report RENAME TO raw')
        db.execute('CREATE VIEW report AS SELECT * FROM sample.main.raw')
    assert len(snapshot_provided_relations(workspace)['relations']) == 1


def test_transport_type_restoration_is_exact_and_recorded(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('ALTER TABLE report ALTER value TYPE HUGEINT')
    manifest = snapshot_provided_relations(workspace)
    assert manifest['relations'][0]['restored_transport_types'] == [('value', 'DOUBLE', 'HUGEINT')]
    result = plan(workspace, manifest)
    with duckdb.connect() as db:
        rows = db.execute('DESCRIBE ' + result['persistent_sql'].split('\n', 1)[1]).fetchall()
    assert rows[1][1] == 'HUGEINT'


def test_lossy_parquet_transport_refuses_reuse(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('ALTER TABLE report ALTER value TYPE HUGEINT')
        db.execute("UPDATE report SET value = '1267650600228229401496703205377'::HUGEINT")
    manifest = snapshot_provided_relations(workspace)
    assert not manifest['relations']
    assert manifest['skips'][0]['reason'] == 'snapshot_rowbag_mismatch'


def test_snapshot_byte_limit_cleans_only_its_own_file(workspace):
    manifest = snapshot_provided_relations(workspace, maximum_bytes=1)
    assert not manifest['relations']
    assert list((workspace / '.tableflow-provided').glob('*.parquet')) == []
    assert (workspace / 'sample.duckdb').is_file()


def test_empty_manifest_refuses_reuse(workspace):
    assert plan(workspace, {})['status'] == 'unsupported'


def test_reuse_disabled_by_default(workspace):
    agent = runner()
    agent.module_provided_relation_mode = 'off'
    assert agent._write_provided_relation(workspace, workspace / 'models/report.sql', {}) is None


def test_declared_no_fallback_rejection_never_builds_model(tmp_path):
    file = tmp_path / 'data.csv'
    file.write_text('id\n1\n')
    entry = ExtractionEntry(model_name='offline')
    with patch.object(entry, '_build_agent', side_effect=AssertionError('No model fallback')):
        result = entry.extract(question='need missing', datasource_specs=[{'type': 'csv', 'name': 'data',
            'connection_config': {'file_path': str(file), 'table_name': 'data'}}],
            required_columns=['missing'], declared_sql='SELECT id FROM data', declared_fallback=False)
    assert not result['success'] and result['cost'] == 0 and result['llm_usage_history'] == []


def test_no_fallback_option_requires_explicit_plan():
    with pytest.raises(ValueError, match='explicit'):
        ExtractionEntry().extract(question='test', datasource_specs=[], declared_fallback=False)
