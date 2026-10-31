import duckdb
import pytest

import audit_public_output_constraints as audit
from audit_public_output_constraints import check_relation, verified_summary


def test_read_only_observation_counts_failures_without_repairing_rows():
    with duckdb.connect() as database:
        database.execute("CREATE TABLE result(id INTEGER, value TEXT)")
        database.execute("INSERT INTO result VALUES (1,'a'),(1,NULL),(NULL,'b')")
        report = check_relation(database, 'main', 'result', {
            'required_columns': ['id', 'value'], 'not_null': ['id', 'value'],
            'unique': [['id']], 'minimum_rows': 0})
        assert report['status'] == 'violated'
        assert report['violations'] == [
            {'kind': 'not_null', 'columns': ['id'], 'violating_rows': 1},
            {'kind': 'not_null', 'columns': ['value'], 'violating_rows': 1},
            {'kind': 'unique', 'columns': ['id'], 'violating_rows': 2}]
        assert database.execute('SELECT COUNT(*) FROM result').fetchone()[0] == 3


def test_single_column_sql_unique_ignores_nulls_and_empty_is_valid():
    with duckdb.connect() as database:
        database.execute('CREATE TABLE result(id INTEGER)')
        contract = {'required_columns': ['id'], 'not_null': [], 'unique': [['id']], 'minimum_rows': 0}
        assert check_relation(database, 'main', 'result', contract)['status'] == 'passed'
        database.execute('INSERT INTO result VALUES(NULL),(NULL)')
        assert check_relation(database, 'main', 'result', contract)['status'] == 'passed'


def test_untrusted_column_names_are_quoted_not_executed():
    with duckdb.connect() as database:
        database.execute('CREATE TABLE result("x""; DROP TABLE result;--" INTEGER)')
        name = 'x"; DROP TABLE result;--'
        assert check_relation(database, 'main', 'result', {
            'required_columns': [name], 'not_null': [name], 'unique': [], 'minimum_rows': 0})['status'] == 'passed'
        assert database.execute('SELECT COUNT(*) FROM result').fetchone()[0] == 0


def test_closed_report_uses_exact_summary_identity_and_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, 'ROOT', tmp_path)
    source = tmp_path / 'runs/task/trial/summary.json'
    audit.prep.write(source, {'task_id': 'task', 'score': {'correct': 0}})
    row = {'task_id': 'task', 'score': 0, 'summary_path': str(source.relative_to(tmp_path)),
           'summary_sha256': audit.prep.digest(source)}
    assert verified_summary(row) == source
    with pytest.raises(ValueError, match='identity or score'):
        verified_summary({**row, 'score': 1})
    with pytest.raises(ValueError, match='unchanged owned'):
        verified_summary({**row, 'summary_sha256': 'changed'})
    with pytest.raises(ValueError, match='unchanged owned'):
        verified_summary({**row, 'summary_path': '../outside/summary.json'})
