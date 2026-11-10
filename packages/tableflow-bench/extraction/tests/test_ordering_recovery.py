import copy
import json
from pathlib import Path

import pytest


@pytest.fixture
def recovery(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
    import resume_ordering_unstarted
    return resume_ordering_unstarted


def test_recovery_only_changes_scheduling_and_absolute_shared_floor(recovery, tmp_path):
    argv = ['python', 'run_ordering_queue.py', '--output', 'old', '--job-selection-json', 'oldjobs',
            '--workers', '4', '--minimum-remaining-quota', '25000000', '--maximum-spend-quota', '10000000',
            '--max-model-steps', '20', '--module-max-output-tokens', '8192', '--run-models']
    updated = recovery.continuation_command(argv, tmp_path, {'total_available': 84791632})
    assert argv[argv.index('--workers') + 1] == '4'
    assert updated[updated.index('--workers') + 1] == '2'
    assert updated[updated.index('--minimum-remaining-quota') + 1] == '74791632'
    for flag in ('--maximum-spend-quota', '--max-model-steps', '--module-max-output-tokens'):
        assert updated[updated.index(flag) + 1] == argv[argv.index(flag) + 1]


def test_never_started_selection_refuses_paid_or_started_evidence(recovery, tmp_path):
    job = {'id': 'one__enhanced', 'state': 'queued', 'task_id': 'one', 'profile': 'enhanced'}
    assert recovery.select_unstarted({'jobs': [job]}, tmp_path) == [{'task_id': 'one', 'profile': 'enhanced'}]
    for field, value in [('pid', 123), ('started_utc', 'yesterday')]:
        changed = dict(job, **{field: value})
        with pytest.raises(ValueError, match='prior paid start'):
            recovery.select_unstarted({'jobs': [changed]}, tmp_path)
    ledger = tmp_path / job['id'] / 'trial/attempt-starts/requests.jsonl'
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='prior paid start'):
        recovery.select_unstarted({'jobs': [job]}, tmp_path)


def test_summary_keeps_disjoint_fixed62_and_excludes_infra(recovery, monkeypatch, tmp_path):
    old = [{'id': f't{i}__enhanced', 'task_id': f't{i}', 'state': 'queued'} for i in range(62)]
    old[0].update(state='completed', score=1, submitted=1)
    old[1].update(state='worker_error')
    new = copy.deepcopy(old[2:])
    new[0].update(state='completed', score=1, submitted=1)
    new[1].update(state='completed', score=1, error_class='infra_failure')
    new[2].update(state='completed', score=0, error_class='agent_failure')
    original = tmp_path / 'original'
    output = tmp_path / 'continuation'
    original.mkdir()
    (output / 'paid_controller').mkdir(parents=True)
    (output / 'paid_controller/progress.json').write_text('{}')
    monkeypatch.setattr(recovery, 'ORIGINAL', original)
    baseline = [{'task_id': f't{i}', 'state': 'completed', 'score': 0} for i in range(62)]
    def read(path):
        if path == original / 'paid_controller/progress.json':
            return {'jobs': old}
        if path == output / 'paid_controller/progress.json':
            return {'jobs': new, 'workers_active': 2}
        return {'jobs': baseline}
    monkeypatch.setattr(recovery.prep, 'read', read)
    report = recovery.summarize(output)
    assert report['valid_outcomes'] == 3
    assert report['official_correct'] == 2
    assert report['fixed_denominator'] == len(report['jobs']) == 62
    assert report['common_valid'] == 3
    assert not report['target_verified']
    assert report['prior_segment_interrupted_not_retried'] == ['t1__enhanced']


def test_audit_does_not_miscount_windows_resource_failure_as_agent_error(recovery, tmp_path):
    import report_ordering_progress_audited as report
    base = tmp_path / 'paid_controller/task__enhanced/trial'
    base.mkdir(parents=True)
    job = {'id': 'task__enhanced', 'state': 'completed', 'score': 0, 'submitted': 0}
    summary = {'record': {'error_class': 'agent_failure', 'error': '[WinError 1450] resources'},
               'request_budget': {'limit': 20, 'used': 1},
               'score': {'correct': 0, 'submitted': 0, 'rows': []}}
    path = base / 'summary.json'
    path.write_text(json.dumps(summary), encoding='utf-8')
    assert report.audit_job(job, tmp_path)['audit_error_class'] == 'infra_failure'
    summary['record']['error'] = '20 model requests exhausted without deliverable'
    path.write_text(json.dumps(summary), encoding='utf-8')
    assert report.audit_job(job, tmp_path)['valid_outcome']
    summary['score']['rows'] = [{'error': 'Scorer timed out'}]
    path.write_text(json.dumps(summary), encoding='utf-8')
    assert not report.audit_job(job, tmp_path)['valid_outcome']


def test_audit_distinguishes_zero_model_baseline_from_cap_violation(recovery, tmp_path):
    import report_ordering_progress_audited as report
    base = tmp_path / 'paid_controller/task__enhanced/trial'
    base.mkdir(parents=True)
    job = {'id': 'task__enhanced', 'state': 'completed', 'score': 1, 'submitted': 1}
    summary = {'record': {'metadata': {'pipeline': 'provided_input_database_reuse_baseline'}},
               'request_budget': {'limit': 0, 'used': 0},
               'score': {'correct': 1, 'submitted': 1, 'rows': []}}
    path = base / 'summary.json'
    path.write_text(json.dumps(summary), encoding='utf-8')
    assert report.audit_job(job, tmp_path)['model_request_cap_verified']
    summary['record']['metadata']['pipeline'] = 'model'
    path.write_text(json.dumps(summary), encoding='utf-8')
    assert not report.audit_job(job, tmp_path)['valid_outcome']
    summary['request_budget'] = {'limit': 20, 'used': 21}
    path.write_text(json.dumps(summary), encoding='utf-8')
    assert not report.audit_job(job, tmp_path)['valid_outcome']
    summary['request_budget']['used'] = 20
    path.write_text(json.dumps(summary), encoding='utf-8')
    assert report.audit_job(job, tmp_path)['valid_outcome']


def test_multi_segment_partition_cannot_replace_a_started_or_completed_answer(recovery):
    import report_ordering_progress_audited as report
    old = {'a': {'id': 'a', 'state': 'completed', 'score': 1},
           'b__enhanced': {'id': 'b__enhanced', 'state': 'queued'}}
    selected = [{'task_id': 'b', 'profile': 'enhanced'}]
    newer = [{'id': 'b__enhanced', 'state': 'completed', 'score': 0}]
    merged = report.replace_unstarted(old, selected, newer, Path('new'))
    assert merged['a']['score'] == 1 and merged['b__enhanced']['score'] == 0
    with pytest.raises(ValueError, match='previously started'):
        report.replace_unstarted(merged, selected, newer, Path('third'))
    old['b__enhanced']['pid'] = 123
    with pytest.raises(ValueError, match='previously started'):
        report.replace_unstarted(old, selected, newer, Path('new'))
