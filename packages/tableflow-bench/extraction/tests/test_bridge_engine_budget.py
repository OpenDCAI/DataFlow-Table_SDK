"""Opt-in spill budgets preserve every row and retain exact bridge verification."""

import duckdb
import pytest

from tableflow_bench.extraction.spider2_dbt.engine_budget import bridge_execution_policy, bridge_connection_config
from tableflow_bench.extraction.spider2_dbt.module_adapter import export_sources
from tableflow_bench.extraction.spider2_dbt.provided_results import snapshot_provided_relations


def test_default_does_not_silently_change_frozen_execution(monkeypatch, tmp_path):
    monkeypatch.delenv('SPIDER2_DBT_BRIDGE_MEMORY_MIB', raising=False)
    monkeypatch.delenv('SPIDER2_DBT_BRIDGE_SPILL_MIB', raising=False)
    assert bridge_execution_policy() is None and bridge_connection_config(tmp_path) == {}


@pytest.mark.parametrize('memory,spill', [('0', None), ('63', None), ('4097', None),
    ('512MB', None), ('512', '0'), ('512', '16385'), (None, '6144')])
def test_only_explicit_bounded_positive_execution_sizes_are_accepted(monkeypatch, memory, spill):
    for key, value in [('SPIDER2_DBT_BRIDGE_MEMORY_MIB', memory), ('SPIDER2_DBT_BRIDGE_SPILL_MIB', spill)]:
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        bridge_execution_policy()


def test_bounded_full_export_preserves_duplicates_nulls_and_rows(tmp_path, monkeypatch):
    monkeypatch.setenv('SPIDER2_DBT_BRIDGE_MEMORY_MIB', '64')
    monkeypatch.setenv('SPIDER2_DBT_BRIDGE_SPILL_MIB', '64')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with duckdb.connect(str(workspace / 'input.duckdb')) as db:
        db.execute('CREATE TABLE source AS SELECT i % 3 AS category, CASE WHEN i % 2 = 0 THEN NULL ELSE i END AS amount FROM range(10000) x(i)')
    specs, bindings, evidence = export_sources(workspace, tmp_path / "cache's")
    assert evidence == [{'alias': 'source', 'schema': 'main', 'table': 'source', 'rows': 10000, 'roundtrip_mismatches': 0}]
    assert bindings == {'source': ('main', 'source')}
    with duckdb.connect() as db:
        count = db.execute('SELECT count(*) FROM read_parquet(?)', [specs[0]['connection_config']['file_path']]).fetchone()[0]
    assert count == 10000


def test_spilling_does_not_hide_nondeterministic_source_mismatches(tmp_path, monkeypatch):
    monkeypatch.setenv('SPIDER2_DBT_BRIDGE_MEMORY_MIB', '64')
    monkeypatch.setenv('SPIDER2_DBT_BRIDGE_SPILL_MIB', '64')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with duckdb.connect(str(workspace / 'input.duckdb')) as db:
        db.execute('CREATE VIEW changing AS SELECT random() AS value FROM range(8)')
    with pytest.raises(ValueError, match='altered relation'):
        export_sources(workspace, tmp_path / 'cache')


def test_snapshot_budget_keeps_original_types_duplicates_and_source(tmp_path, monkeypatch):
    monkeypatch.setenv('SPIDER2_DBT_BRIDGE_MEMORY_MIB', '64')
    monkeypatch.setenv('SPIDER2_DBT_BRIDGE_SPILL_MIB', '64')
    models = tmp_path / 'models'
    models.mkdir()
    (models / 'schema.yml').write_text('models:\n- name: report\n  columns:\n  - name: id\n  - name: amount\n')
    database = tmp_path / 'input.duckdb'
    with duckdb.connect(str(database)) as db:
        db.execute('CREATE TABLE report (id INTEGER, amount DECIMAL(10,2))')
        db.execute('INSERT INTO report VALUES (1,2.10),(1,2.10),(NULL,NULL)')
    original = database.read_bytes()
    result = snapshot_provided_relations(tmp_path)
    assert database.read_bytes() == original
    assert not result['skips'] and len(result['relations']) == 1
    row = result['relations'][0]
    assert row['types'] == ['INTEGER', 'DECIMAL(10,2)'] and row['observed_rows'] == 3
    assert row['provenance']['roundtrip_verified']
