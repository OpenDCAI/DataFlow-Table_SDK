from pathlib import Path

import pytest

import report_provided_validation as report


@pytest.fixture
def fake_run(tmp_path, monkeypatch):
    monkeypatch.setattr(report, 'ROOT', tmp_path)
    prepared = tmp_path / 'runs/prepared'
    jobs = [{'task_id': f'task{index}', 'profile': 'enhanced',
             'id': f'task{index}__enhanced', 'state': 'completed'} for index in range(62)]
    progress = {'jobs': jobs, 'state': 'completed', 'workers_active': 0, 'circuit_breaker': [],
        'initial_gateway_quota': {'total_available': 100000000, 'total_granted': 110000000},
        'gateway_quota': {'total_available': 99000000, 'total_granted': 110000000}}
    rows = [{'task_id': job['task_id'], 'model_requests': 0 if index < 6 else 10,
             'success': int(index < 21)} for index, job in enumerate(jobs)]
    summaries, proofs = {}, {}
    for index, job in enumerate(jobs):
        summaries[job['id']] = {'record': {'metadata': {'pipeline':
            'provided_input_database_reuse_baseline' if index < 6 else 'project_harness_with_public_extraction_module',
            'extraction_module_calls': [] if index < 6 else [{'success': True}]}},
            'request_budget': {'limit': 0 if index < 6 else 20}, 'score': {'submitted': 1}}
        proofs[job['id']] = {'ready_for_model': True}
    files = {'jobs.json': jobs, 'paid_launch.json': {'workers': 4, 'max_shared_requests_per_task': 20,
             'automatic_retries': False}, 'progress.json': progress, 'runtime_lock.json': {},
             'report.json': {'no_model_baseline_correct_ids': [f'task{i}' for i in range(9)]}}

    def read(path):
        path = Path(path)
        if path.name == 'summary.json':
            return summaries[path.parent.parent.name]
        if path.name == 'preflight.json':
            return proofs[path.parent.parent.name]
        return files[path.name]

    monkeypatch.setattr(report.REPORT, 'read', read)
    monkeypatch.setattr(report.REPORT, 'collect', lambda _: {'rows': rows, 'usage': {'started': 560, 'completed': 560}})
    monkeypatch.setattr(report.QUEUE, 'runtime_lock_errors', lambda *_: [])
    return prepared, progress, rows, proofs


def test_complete_fresh_run_can_verify_21_and_keeps_baseline_separate(fake_run):
    prepared, _, _, _ = fake_run
    result = report.summarize(prepared)
    assert result['complete'] and result['target_verified']
    assert result['official_correct'] == 21
    assert result['accuracy'] == 21 / 62
    assert result['mechanisms']['provided_input_only']['correct'] == 6
    assert result['mechanisms']['modeled_sql']['correct'] == 15
    assert result['observed_account_delta_usd'] == 2
    assert result['historical_answers_merged'] is False


def test_partial_run_cannot_claim_target_even_with_21_correct(fake_run):
    prepared, progress, _, _ = fake_run
    progress.update(state='running', workers_active=1)
    result = report.summarize(prepared)
    assert not result['complete'] and not result['target_verified']
    assert result['accuracy'] is None


def test_runtime_drift_prevents_verified_target(fake_run, monkeypatch):
    prepared, _, _, _ = fake_run
    monkeypatch.setattr(report.QUEUE, 'runtime_lock_errors', lambda *_: [{'file': 'changed.py'}])
    assert report.summarize(prepared)['target_verified'] is False


def test_invalid_proof_prevents_verified_target(fake_run):
    prepared, _, _, proofs = fake_run
    proofs['task0__enhanced'] = {'ready_for_model': False}
    assert report.summarize(prepared)['target_verified'] is False


def test_actual_step_overshoot_prevents_verified_target(fake_run):
    prepared, _, rows, _ = fake_run
    rows[6]['model_requests'] = 21
    result = report.summarize(prepared)
    assert not result['requests_within_budget'] and not result['target_verified']


def test_20_correct_is_below_33_percent(fake_run):
    prepared, _, rows, _ = fake_run
    rows[20]['success'] = 0
    result = report.summarize(prepared)
    assert result['complete'] and result['official_correct'] == 20
    assert not result['target_verified']


def test_dropping_a_task_refuses_aggregation(fake_run):
    prepared, progress, _, _ = fake_run
    progress['jobs'] = progress['jobs'][:-1]
    with pytest.raises(ValueError, match='fixed62'):
        report.summarize(prepared)


def test_terminal_queue_with_unknown_is_not_a_complete_valid_cohort(fake_run):
    prepared, _, rows, _ = fake_run
    rows[-1]['success'] = None
    result = report.summarize(prepared)
    assert result['completed'] == 62 and result['valid_outcomes'] == 61
    assert not result['complete'] and not result['target_verified']
    assert result['accuracy'] is None


def test_completed_report_checks_locked_archive_not_changed_worktree(fake_run, monkeypatch):
    prepared, _, _, _ = fake_run
    archive = prepared / 'runtime_snapshot'
    archive.mkdir(parents=True)
    roots = []
    monkeypatch.setattr(report.QUEUE, 'runtime_lock_errors', lambda root, _: roots.append(root) or [])
    assert report.summarize(prepared)['runtime_verification_source'] == str(archive.relative_to(report.ROOT))
    assert roots == [archive]


def test_live_report_cannot_use_archive_to_hide_current_runtime_drift(fake_run, monkeypatch):
    prepared, progress, _, _ = fake_run
    (prepared / 'runtime_snapshot').mkdir(parents=True)
    progress.update(state='running', workers_active=1)
    roots = []
    monkeypatch.setattr(report.QUEUE, 'runtime_lock_errors', lambda root, _: roots.append(root) or [])
    assert report.summarize(prepared)['runtime_verification_source'] == 'current_worktree'
    assert roots == [report.ROOT]
