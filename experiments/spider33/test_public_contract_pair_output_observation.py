import duckdb
import pytest

import observe_public_contract_pair_outputs as observer
import prepare_worklist_validation as prep


def test_public_observation_preserves_both_submissions_and_reports_real_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(observer.prep, 'ROOT', tmp_path)
    monkeypatch.setattr(observer, 'worklist', lambda _: {'models': [
        {'name': 'report', 'suggested_path': 'models/report.sql'}]})
    monkeypatch.setattr(observer, 'model_contract', lambda *args: {
        'columns': [{'name': 'id', 'tests': ['unique', 'not_null']}]})
    output = tmp_path / 'runs/pair'
    prep.write(output / 'terminal_accounting_audit.json', {})
    prep.write(output / 'paid_authorization.json', {'task_id': 'synthea001'})
    for arm in ('off', 'on'):
        path = output / 'trials' / arm / 'submission/synthea001/answer.duckdb'
        path.parent.mkdir(parents=True)
        with duckdb.connect(str(path)) as database:
            database.execute('CREATE TABLE report(id INTEGER)')
            database.execute('INSERT INTO report VALUES (1),(1)' if arm == 'off' else 'INSERT INTO report VALUES (1)')
    report = observer.observe(output)
    assert report['task_id'] == 'synthea001'
    off, on = report['rows']
    assert off['models'][0]['status'] == 'violated' and off['models'][0]['row_count'] == 2
    assert on['models'][0]['status'] == 'passed' and on['models'][0]['row_count'] == 1
    assert not report['new_official_scoring'] and report['model_calls'] == 0
    assert not off['data_modified'] and not on['data_modified']


def test_output_audit_refuses_live_pair(tmp_path):
    with pytest.raises(ValueError, match='supervisor closure'):
        observer.observe(tmp_path)
