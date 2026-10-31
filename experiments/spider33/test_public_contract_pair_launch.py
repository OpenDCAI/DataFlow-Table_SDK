import pytest

import launch_public_contract_pair as launch


def test_missing_new_approval_cannot_dispatch_or_query_quota(monkeypatch):
    monkeypatch.setattr(launch.supervisor, 'run', lambda *a, **k: pytest.fail('No model work'))
    with pytest.raises(ValueError, match='explicit new'):
        launch.run(launch.OUTPUT, 'not-approved')


def test_controller_cannot_expand_task_or_financial_scope(tmp_path):
    with pytest.raises(ValueError, match='Only the authorized'):
        launch.validate(tmp_path, arms=('off', 'on'), spend_stop_usd=3)
    with pytest.raises(ValueError, match='Only the authorized'):
        launch.validate(launch.OUTPUT, arms=('off', 'on'), spend_stop_usd=4)


def test_exception_accounting_keeps_unfinished_and_unknown_requests(monkeypatch, tmp_path):
    def events(directory, kind):
        if directory.name == 'on':
            return []
        if kind == 'attempt-starts':
            return [{'attempt_id': 'one'}, {'attempt_id': 'missing'}]
        return [{'attempt_id': 'one', 'http_status': 504, 'usage_known': False}]
    monkeypatch.setattr(launch.supervisor, 'events', events)
    report = launch.reconcile(tmp_path)
    assert report['requests_started'] == 2 and report['requests_completed'] == 1
    assert report['arms'][0]['unfinished_attempt_ids'] == ['missing']
    assert report['arms'][0]['unknown_usage'] == 1 and report['arms'][0]['http_errors'] == 1
    assert not report['all_started_have_terminal_receipts']
