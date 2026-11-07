"""Queue accounting includes nested calls, errors and unfinished attempts."""

import importlib.util
import json
import hashlib
from pathlib import Path

import pytest


def load_preflight_queue():
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('preflight_outcome_queue', path)
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    return queue


@pytest.mark.parametrize('body', [None, '{broken', '[]', '{}',
    '{"task_id":"another","profile":"enhanced","model_calls":0}',
    '{"task_id":"task","profile":"enhanced","model_calls":false}',
    '{"task_id":"task","profile":"enhanced","model_calls":1}'])
def test_missing_or_untrusted_preflight_is_a_visible_queue_error(tmp_path, body):
    queue = load_preflight_queue()
    proof = tmp_path / 'preflight.json'
    if body is not None:
        proof.write_text(body, encoding='utf-8')
    outcome = queue.preflight_outcome(proof, {'task_id': 'task', 'profile': 'enhanced'}, 0, 'off')
    assert outcome['state'] == 'preflight_error'
    assert not outcome['model_dispatch_allowed'] and not outcome['score_available']


def test_nonzero_preflight_cannot_be_approved_by_a_stale_ready_proof(tmp_path):
    queue = load_preflight_queue()
    proof = tmp_path / 'preflight.json'
    proof.write_text(json.dumps({'task_id': 'task', 'profile': 'enhanced',
                                'model_calls': 0, 'ready_for_model': True}))
    assert queue.preflight_outcome(proof, {'task_id': 'task', 'profile': 'enhanced'}, 1, 'off')[
        'preflight_error_reason'] == 'preflight_process_failed'


@pytest.mark.parametrize('ready', [True, False])
def test_valid_offline_proof_distinguishes_ready_from_reference_data_block(tmp_path, ready):
    queue = load_preflight_queue()
    proof = tmp_path / 'preflight.json'
    body = {'task_id': 'task', 'profile': 'enhanced', 'model_calls': 0, 'ready_for_model': ready}
    if not ready:
        body['gold_self_match'] = {'success': False, 'error': 'missing_reference_relation'}
    proof.write_text(json.dumps(body))
    outcome = queue.preflight_outcome(proof, {'task_id': 'task', 'profile': 'enhanced'}, 0, 'off')
    assert outcome['state'] == ('preflight_ready' if ready else 'preflight_blocked')


@pytest.mark.parametrize('extra', [
    {'ready_for_model': False, 'project_state': 'environment_failure'},
    {'ready_for_model': False, 'provided_completion_probe': 'malformed'},
])
def test_environment_or_malformed_gate_is_not_a_reference_data_block(tmp_path, extra):
    queue = load_preflight_queue()
    proof = tmp_path / 'preflight.json'
    proof.write_text(json.dumps({'task_id': 'task', 'profile': 'enhanced', 'model_calls': 0, **extra}))
    assert queue.preflight_outcome(proof, {'task_id': 'task', 'profile': 'enhanced'}, 0, 'all_missing')[
        'state'] == 'preflight_error'


def test_provided_input_zero_model_baseline_keeps_its_existing_admission(tmp_path):
    queue = load_preflight_queue()
    proof = tmp_path / 'preflight.json'
    proof.write_text(json.dumps({'task_id': 'task', 'profile': 'enhanced', 'model_calls': 0,
        'ready_for_model': False, 'ready_for_trial': True,
        'pipeline': 'provided_input_database_reuse_baseline',
        'provided_completion_probe': {'status': 'ready', 'origin': 'provided_at_start',
                                      'covered_models': ['result']}}))
    assert queue.preflight_outcome(proof, {'task_id': 'task', 'profile': 'enhanced'}, 0, 'all_missing') == {
        'state': 'preflight_ready'}


@pytest.mark.parametrize('failure', ['crash', 'timeout'])
def test_preflight_process_error_stops_the_actual_queue_before_next_job(tmp_path, monkeypatch, failure):
    from itertools import count
    from types import SimpleNamespace

    queue = load_preflight_queue()
    public = tmp_path / 'public/examples'
    public.mkdir(parents=True)
    (public / 'spider2-dbt.jsonl').write_text('{"instance_id":"one"}\n{"instance_id":"two"}\n')
    for name in ('one', 'two'):
        (public / name).mkdir()
        (public / name / 'provided.duckdb').touch()
    launched = []

    class FailedPreflight:
        pid = 123456

        def __init__(self, command, **kwargs):
            self.returncode = 1 if failure == 'crash' else None
            launched.append(command)

        def poll(self):
            return self.returncode

    monkeypatch.setattr(queue.subprocess, 'Popen', FailedPreflight)
    ticks = count(0, 10000)
    monkeypatch.setattr(queue, 'time', SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda *_: None))
    monkeypatch.setattr(queue, 'terminate_tree', lambda process: setattr(process, 'returncode', -9))
    monkeypatch.setattr(queue.requests, 'get', lambda *a, **k: pytest.fail('No network permitted'))
    output = tmp_path / 'output'
    monkeypatch.setattr(queue.sys, 'argv', ['queue', '--root', str(tmp_path / 'public'),
        '--output', str(output), '--control-source', str(tmp_path), '--enhanced-source', str(tmp_path),
        '--dbt-executable', 'offline-only', '--workers', '1'])
    queue.main()
    state = json.loads((output / 'progress.json').read_text())
    assert len(launched) == 1
    assert state['state'] == 'circuit_stopped'
    assert state['circuit_breaker'][0]['reason'] == 'preflight_error'
    assert state['jobs'][0]['state'] == 'preflight_error'
    assert all(job['state'] == 'queued' for job in state['jobs'][1:])
    assert state['usage']['requests_started'] == 0


def test_runtime_lock_stops_new_dispatch_after_code_changes_or_path_escape(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('locked_runtime_queue', path)
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    file = tmp_path / 'runtime.py'
    file.write_text('version_one')
    expected = {'runtime.py': hashlib.sha256(file.read_bytes()).hexdigest()}
    assert not queue.runtime_lock_errors(tmp_path, expected)
    file.write_text('version_two')
    assert queue.runtime_lock_errors(tmp_path, expected)[0]['reason'] == 'locked_runtime_changed'
    assert queue.runtime_lock_errors(tmp_path, {'../outside.py': 'not_a_hash'})[0]['reason'] == 'unsafe_runtime_lock_path'


def test_queue_ledger_reads_all_actual_attempts_and_preserves_unknown_usage(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('module_queue', path)
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    trial = tmp_path / 'task__control/trial'
    ledger = trial / 'usage-ledger/a.jsonl'
    ledger.parent.mkdir(parents=True)
    events = [{'http_status': 200, 'usage_known': True, 'usage': {'prompt_tokens': 100, 'completion_tokens': 10,
               'prompt_tokens_details': {'cached_tokens': 40}}},
              {'http_status': 401, 'usage_known': False}]
    ledger.write_text('\n'.join(json.dumps(event) for event in events) + '\n{"incomplete":')
    starts = trial / 'attempt-starts/a.jsonl'
    starts.parent.mkdir()
    starts.write_text('{}\n{}\n{}\n{"incomplete":')
    totals, fatal = queue.ledger_totals(tmp_path)
    assert totals['requests_completed'] == 2 and totals['requests_started'] == 3
    assert totals['requests_inflight_or_unfinished'] == 1
    assert totals['input_tokens'] == 100 and totals['cached_input_tokens'] == 40
    assert totals['unknown_usage'] == 1 and totals['request_errors'] == 1
    assert fatal[0]['http_status'] == 401


def test_report_does_not_count_unfinished_attempts_as_free_or_as_completed(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/report_spider2_module_generalization.py'
    spec = importlib.util.spec_from_file_location('module_report', path)
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    output = tmp_path / 'job/trial'
    starts = output / 'attempt-starts/worker.jsonl'
    starts.parent.mkdir(parents=True)
    starts.write_text('{"attempt_id":"one"}\n{"attempt_id":"two"}\n')
    ledger = output / 'usage-ledger/worker.jsonl'
    ledger.parent.mkdir()
    ledger.write_text('{"attempt_id":"one","http_status":200,"usage_known":true,"usage":{"prompt_tokens":10,"completion_tokens":5}}\n')
    totals = report.accounting(tmp_path)
    assert totals['started'] == 2 and totals['completed'] == 1
    assert totals['inflight_or_unfinished'] == 1
    assert totals['input'] == 10 and totals['estimated_cost_usd'] is None


def test_efficiency_uses_only_the_same_valid_task_pairs():
    path = Path(__file__).resolve().parents[1] / 'scripts/report_spider2_module_generalization.py'
    spec = importlib.util.spec_from_file_location('paired_efficiency_report', path)
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    rows = [
        {'task_id': 'a', 'profile': 'control', 'success': 0, 'elapsed_seconds': 10,
         'model_requests': 2, 'tokens': {'input': 100, 'output': 10}},
        {'task_id': 'a', 'profile': 'enhanced', 'success': 1, 'elapsed_seconds': 20,
         'model_requests': 4, 'tokens': {'input': 200, 'output': 20}},
        {'task_id': 'b', 'profile': 'control', 'success': 0, 'elapsed_seconds': 1000},
        {'task_id': 'b', 'profile': 'enhanced', 'success': None, 'elapsed_seconds': 2000},
    ]
    values = report.paired_efficiency(rows)
    assert values['control']['tasks'] == values['enhanced']['tasks'] == 1
    assert values['control']['mean_latency_seconds'] == 10
    assert values['enhanced']['p90_latency_seconds'] == 20
    assert values['control']['tokens']['input'] == 100
    assert values['enhanced']['mean_model_requests'] == 4
    assert report.paired_efficiency([])['control']['mean_latency_seconds'] is None


def test_expansion_gate_requires_real_module_use_and_a_candidate_not_a_correct_score():
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('module_gate', path)
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    pair = [{'state': 'completed', 'module_calls': 1, 'submitted': 1, 'score': 0},
            {'state': 'completed', 'module_calls': 1, 'submitted': 0, 'score': 0}]
    assert queue.gate_accepted(pair, True)
    pair[1]['module_calls'] = 0
    assert not queue.gate_accepted(pair, True)
    pair[1]['module_calls'] = 1
    pair[1]['error_class'] = 'infra_failure'
    assert not queue.gate_accepted(pair, True)
    pair[1]['error_class'] = None
    pair[1]['scorer_error'] = True
    assert not queue.gate_accepted(pair, True)
    assert queue.gate_accepted([{'state': 'preflight_ready'}, {'state': 'preflight_ready'}], False)


def test_quota_snapshot_retains_only_numeric_accounting(monkeypatch):
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('quota_queue', path)
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {'success': True, 'data': {'total_available': 100, 'total_used': 20,
                'total_granted': 120, 'name': 'private', 'secret': 'not-for-output'}}

    def get(url, **kwargs):
        assert url == 'http://offline.invalid:3000/api/usage/token/'
        assert kwargs['allow_redirects'] is False
        return Response()

    monkeypatch.setattr(queue.requests, 'get', get)
    assert queue.quota_snapshot('http://offline.invalid:3000/v1', 'offline') == {
        'total_available': 100, 'total_used': 20, 'total_granted': 120}


def test_quota_read_rate_limit_honors_retry_after_without_account_failure():
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('rate_limited_queue', path)
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    response = queue.requests.Response()
    response.status_code = 429
    response.headers['retry-after'] = '438'
    error = queue.requests.HTTPError(response=response)
    assert queue.quota_failure_policy(error) == {
        'http_status': 429, 'retry_after_seconds': 438, 'fatal': False}
    response.status_code = 403
    assert queue.quota_failure_policy(error)['fatal'] is True


@pytest.mark.parametrize('data', [{}, {'total_available': '100'},
    {'total_available': -1}, {'total_available': True},
    {'total_available': 100, 'unlimited_quota': True}])
def test_quota_snapshot_fails_closed_on_unusable_balance(monkeypatch, data):
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('invalid_quota_queue', path)
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {'data': data}

    monkeypatch.setattr(queue.requests, 'get', lambda *args, **kwargs: Response())
    with pytest.raises(ValueError):
        queue.quota_snapshot('http://offline.invalid/v1', 'offline')


def test_main_paired_denominator_does_not_drop_valid_no_module_agent_failures(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/report_spider2_module_generalization.py'
    spec = importlib.util.spec_from_file_location('module_denominator_report', path)
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    source = tmp_path / 'source'
    entry = source / 'tableflow/extraction/extraction_entry.py'
    entry.parent.mkdir(parents=True)
    entry.write_text('# fixture\n')
    sources = {str(entry.relative_to(source)): hashlib.sha256(entry.read_bytes()).hexdigest()}
    jobs = []
    for profile in ['control', 'enhanced']:
        job_id = 'task__' + profile
        trial = tmp_path / job_id / 'trial'
        trial.mkdir(parents=True)
        config = {'sources': sources, 'source_root': str(source)}
        (trial / 'trial_config.json').write_text(json.dumps(config))
        summary = {'module_calls': 0, 'score': {'submitted': 0, 'correct': 0, 'rows': []},
                   'record': {'metadata': {'module_entry_file': str(entry), 'module_source_hashes': sources},
                              'error_class': 'agent_failure', 'elapsed_seconds': 10}}
        (trial / 'summary.json').write_text(json.dumps(summary))
        jobs.append({'id': job_id, 'task_id': 'task', 'profile': profile, 'state': 'completed'})
    (tmp_path / 'controller_config.json').write_text(json.dumps({'task_ids': ['task'], 'control_source': str(source),
                                                               'enhanced_source': str(source)}))
    (tmp_path / 'progress.json').write_text(json.dumps({'state': 'completed', 'jobs': jobs}))
    data = report.collect(tmp_path)
    assert data['paired']['paired_tasks'] == 1 and data['paired']['both_incorrect'] == 1
    for metric in data['metrics'].values():
        assert metric['quality_evaluable'] == 1 and metric['module_evaluable'] == 0
        assert metric['module_not_reached_agent_failures'] == 1
        assert metric['accepted_zero_model_call_edits'] == 0
        assert metric['successful_module_sql_calls'] == 0


def test_continuation_preserves_completed_pairs_and_rejects_replacement(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/report_spider2_module_generalization.py'
    spec = importlib.util.spec_from_file_location('continuation_report', path)
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    source = tmp_path / 'source'
    entry = source / 'tableflow/extraction/extraction_entry.py'
    entry.parent.mkdir(parents=True)
    entry.write_text('# fixture\n')
    sources = {str(entry.relative_to(source)): hashlib.sha256(entry.read_bytes()).hexdigest()}
    primary, following = tmp_path / 'primary', tmp_path / 'following'
    config = {'control_source': str(source), 'enhanced_source': str(source), 'model': 'test'}
    for root, tasks in [(primary, ['first', 'second']), (following, ['second'])]:
        root.mkdir()
        (root / 'controller_config.json').write_text(json.dumps({**config, 'task_ids': tasks}))
        jobs = []
        for task in tasks:
            for profile in ['control', 'enhanced']:
                job_id = task + '__' + profile
                completed = root == following or task == 'first'
                jobs.append({'id': job_id, 'task_id': task, 'profile': profile,
                             'state': 'completed' if completed else 'queued'})
                if not completed:
                    continue
                trial = root / job_id / 'trial'
                trial.mkdir(parents=True)
                summary = {'module_calls': 1, 'score': {'submitted': 1, 'correct': int(task == 'second'), 'rows': []},
                    'record': {'elapsed_seconds': 1, 'error_class': None, 'metadata': {
                        'module_entry_file': str(entry), 'module_source_hashes': sources,
                        'extraction_module_calls': [{'success': True, 'explicit_semantic_documentation': True,
                            'semantic_review_history': [{'accepted': True, 'model_calls': 0,
                                                         'outcome': 'local_test_guard'}]}]}}}
                (trial / 'summary.json').write_text(json.dumps(summary))
                (trial / 'trial_config.json').write_text(json.dumps({'source_root': str(source), 'sources': sources}))
        (root / 'progress.json').write_text(json.dumps({'state': 'completed', 'jobs': jobs}))
    data = report.collect(primary, [following])
    assert data['paired'] == {'paired_tasks': 2, 'both_incorrect': 1, 'both_correct': 1}
    for metric in data['metrics'].values():
        assert metric['planned'] == metric['completed'] == 2
        assert metric['correct'] == 1
        assert metric['accepted_zero_model_call_edits'] == 2
    with pytest.raises(ValueError, match='replace a completed'):
        report.collect(primary, [following, following])
    with pytest.raises(ValueError, match='replace a completed'):
        report.collect(primary, [following, following], allow_infra_recovery=True)
    recovery = tmp_path / 'recovery'
    recovery.mkdir()
    second = following / 'second__control/trial'
    old_summary = json.loads((second / 'summary.json').read_text())
    invalid = json.loads(json.dumps(old_summary))
    invalid['record']['error_class'] = 'infra_failure'
    invalid['score'].update(submitted=0, correct=0)
    (second / 'summary.json').write_text(json.dumps(invalid))
    (recovery / 'controller_config.json').write_text(json.dumps({**config, 'task_ids': ['second']}))
    (recovery / 'progress.json').write_text(json.dumps({'state': 'completed', 'jobs': [
        {'id': 'second__control', 'task_id': 'second', 'profile': 'control', 'state': 'completed'}]}))
    restored = recovery / 'second__control/trial'
    restored.mkdir(parents=True)
    old_summary['score']['correct'] = 0  # A valid unsuccessful recovery must also be retained.
    (restored / 'summary.json').write_text(json.dumps(old_summary))
    (restored / 'trial_config.json').write_text((second / 'trial_config.json').read_text())
    with pytest.raises(ValueError, match='replace a completed'):
        report.collect(primary, [following, recovery])
    repaired = report.collect(primary, [following, recovery], allow_infra_recovery=True)
    assert repaired['metrics']['control']['correct'] == 0
    assert len(repaired['infrastructure_recoveries']) == 1
    changed = json.loads((following / 'controller_config.json').read_text())
    (following / 'controller_config.json').write_text(json.dumps({**changed, 'model': 'different'}))
    with pytest.raises(ValueError, match='changes the evaluated'):
        report.collect(primary, [following])


@pytest.mark.parametrize('failure', ['infra_failure', 'agent_failure'])
def test_audit_separates_unsubmitted_component_coverage_from_protocol_violation(tmp_path, failure):
    path = Path(__file__).resolve().parents[1] / 'scripts/audit_spider2_module_results.py'
    spec = importlib.util.spec_from_file_location('coverage_audit', path)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    source = tmp_path / 'source'
    entry = source / 'tableflow/extraction/extraction_entry.py'
    entry.parent.mkdir(parents=True)
    entry.write_text('# fixture\n')
    hashes = {str(entry.relative_to(source)): hashlib.sha256(entry.read_bytes()).hexdigest()}
    trial = tmp_path / 'trial'
    trial.mkdir()
    config = {'task_id': 'fixture', 'profile': 'control', 'source_root': str(source),
              'sources': hashes, 'shared_model_request_limit': 20, 'model': 'test'}
    summary = {'record': {'error_class': failure, 'metadata': {
        'module_entry_file': str(entry), 'module_source_hashes': hashes}},
        'score': {'submitted': 0}}
    (trial / 'trial_config.json').write_text(json.dumps(config))
    (trial / 'summary.json').write_text(json.dumps(summary))
    result = audit.audit_trial(trial, root=tmp_path)
    assert result['violations'] == []
    assert result['module_invoked'] is False
    assert result['component_unavailable_reason'] == failure
    summary['score']['submitted'] = 1
    (trial / 'summary.json').write_text(json.dumps(summary))
    assert 'module_not_reached' in audit.audit_trial(trial, root=tmp_path)['violations']


def test_recovery_selection_does_not_duplicate_the_other_profile():
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('selected_queue', path)
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    selection = [{'task_id': 'a', 'profile': 'control', 'reason': 'infra'},
                 {'task_id': 'b', 'profile': 'enhanced', 'reason': 'infra'}]
    assert queue.selected_jobs(['a', 'b'], selection) == [
        {'task_id': 'a', 'profile': 'control'}, {'task_id': 'b', 'profile': 'enhanced'}]
    with pytest.raises(ValueError):
        queue.selected_jobs(['a', 'b'], selection + selection)


def test_recovery_plan_keeps_wrong_answers_and_agent_failures(tmp_path):
    import sys
    scripts = Path(__file__).resolve().parents[1] / 'scripts'
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location('recovery_plan', scripts / 'finish_spider2_module_comparison.py')
    finish = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(finish)
    jobs = []
    for task, state, error, submitted in [
        ('wrong', 'completed', None, 1), ('agent', 'completed', 'agent_failure', 0),
        ('network', 'completed', 'infra_failure', 0), ('sleep', 'infra_watchdog', None, 0),
        ('score_only', 'infra_watchdog', None, 0), ('offline', 'preflight_blocked', None, 0)]:
        job = {'id': task + '__control', 'task_id': task, 'profile': 'control', 'state': state}
        jobs.append(job)
        trial = tmp_path / job['id'] / 'trial'
        trial.mkdir(parents=True)
        if state == 'completed':
            (trial / 'summary.json').write_text(json.dumps({
                'record': {'error_class': error}, 'score': {'submitted': submitted, 'correct': 0}}))
            if error == 'infra_failure':
                ledger = trial / 'usage-ledger'
                ledger.mkdir()
                (ledger / 'event.jsonl').write_text('{"http_status":524,"time_utc":"2026-10-21T00:00:00Z"}\n')
        elif task == 'score_only':
            (trial / 'records.jsonl').write_text('{}\n')
    (tmp_path / 'progress.json').write_text(json.dumps({'state': 'completed', 'workers_active': 0, 'jobs': jobs}))
    plan = finish.recovery_plan(tmp_path, verified_interruptions={'sleep__control'})
    assert [job['task_id'] for job in plan['jobs']] == ['network', 'sleep']
    assert plan['manual_attention'][0]['id'] == 'score_only__control'
    assert [job['task_id'] for job in finish.recovery_plan(tmp_path)['jobs']] == ['network']
    assert [job['task_id'] for job in finish.recovery_plan(
        tmp_path, verified_preflights={'offline__control'})['jobs']] == ['network', 'offline']
    (tmp_path / 'network__control/trial/usage-ledger/event.jsonl').write_text('{"http_status":400}\n')
    assert finish.recovery_plan(tmp_path)['jobs'] == []
    (tmp_path / 'progress.json').write_text(json.dumps({'state': 'running', 'workers_active': 1, 'jobs': jobs}))
    with pytest.raises(ValueError, match='terminal'):
        finish.recovery_plan(tmp_path)


def test_offline_preflight_recheck_requires_identical_protocol(tmp_path):
    import sys
    scripts = Path(__file__).resolve().parents[1] / 'scripts'
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location('offline_recheck', scripts / 'finish_spider2_module_comparison.py')
    finish = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(finish)
    run = tmp_path / 'sweep'
    preflight = run / 'example__enhanced/preflight'
    preflight.mkdir(parents=True)
    config = {'task_id': 'example', 'profile': 'enhanced', 'sources': {'entry.py': 'source-hash'},
              'harness_sources': {'adapter.py': 'adapter-hash'}, 'public_input_hashes': {'data': 'data-hash'},
              'module_generation_policy': {'limit': 8192}, 'scorer_policy': {'threads': 1},
              'scorer_timeout_seconds': 600, 'project_request_timeout_seconds': 180}
    (preflight / 'trial_config.json').write_text(json.dumps(config))
    (run / 'progress.json').write_text(json.dumps({'jobs': [{'id': 'example__enhanced'}]}))
    proof = tmp_path / 'rechecked.json'
    data = {**config, 'ready_for_model': True, 'model_calls': 0, 'official_gold_self_match': True}

    def save():
        proof.write_text(json.dumps(data))
        (tmp_path / 'verified_preflight_rechecks.json').write_text(json.dumps([{
            'job_id': 'example__enhanced', 'proof_file': str(proof),
            'proof_sha256': hashlib.sha256(proof.read_bytes()).hexdigest()}]))

    save()
    assert finish.verified_preflight_rechecks(run) == {'example__enhanced'}
    data['harness_sources'] = {'adapter.py': 'different'}
    save()
    with pytest.raises(ValueError, match='changes task, source or protocol'):
        finish.verified_preflight_rechecks(run)
