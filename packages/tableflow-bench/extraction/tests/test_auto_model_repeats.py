"""No paid dispatch is needed to verify auto-group rollover gates."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import run_auto_model_repeats as queue


def closed():
    return ({'state': 'controllers_closed', 'children': {'bird': {'exit_code': 0}, 'spider': {'exit_code': 0}}},
            {'state': 'completed', 'arms': {'current': {'completed': 300, 'valid': 299, 'infra': 1}}, 'workers': []},
            {'state': 'completed', 'jobs': [{'task_id': str(i), 'state': 'completed'} for i in range(67)]})


def test_live_owner_always_waits_even_with_terminal_files():
    assert queue.closure(*closed(), live=True) == 'observing_live_owner'


def test_protocol_guard_stops_only_after_explicit_consecutive_format_failures(tmp_path):
    import json
    (tmp_path / 'manifest.json').write_text(json.dumps({'maximum_consecutive_protocol_failures': 3}))
    (tmp_path / 'bird').mkdir()
    rows = [dict(record={'error_class': 'agent_failure', 'error': 'Model did not return a valid JSON action object.'})] * 3
    path = tmp_path / 'bird/records.jsonl'
    path.write_text('\n'.join(json.dumps(row) for row in rows[:2]))
    assert not queue.stop_on_repeated_protocol_failure(tmp_path, 'bird')
    path.write_text('\n'.join(json.dumps(row) for row in rows))
    assert queue.stop_on_repeated_protocol_failure(tmp_path, 'bird')
    assert (tmp_path / 'dispatch-stop.json').exists() and (tmp_path / 'bird/dispatch-stop.json').exists()


def test_protocol_guard_does_not_stop_on_incorrect_sql_or_official_action_budget(tmp_path):
    import json
    (tmp_path / 'manifest.json').write_text(json.dumps({'maximum_consecutive_protocol_failures': 3}))
    (tmp_path / 'bird').mkdir()
    rows = [dict(record={'error_class': 'agent_failure', 'error': 'BIRD budget exhausted before submit_sql'})] * 3
    (tmp_path / 'bird/records.jsonl').write_text('\n'.join(json.dumps(row) for row in rows))
    assert not queue.stop_on_repeated_protocol_failure(tmp_path, 'bird')


def test_full_scan_can_close_with_explicitly_unscored_infra():
    assert queue.closure(*closed(), live=False) == 'closed_sweep'


@pytest.mark.parametrize('state', ['preflight_blocked', 'resource_blocked'])
def test_official_or_resource_blocks_remain_terminal_and_disclosed(state):
    p, b, s = closed()
    s['jobs'][0]['state'] = state
    assert queue.closure(p, b, s, live=False) == 'closed_sweep'


@pytest.mark.parametrize('state', ['running', 'queued', 'worker_error'])
def test_unfinished_spider_cannot_admit_next_bird_round(state):
    p, b, s = closed()
    s['jobs'][0]['state'] = state
    assert queue.closure(p, b, s, live=False) == 'needs_spider_review'


@pytest.mark.parametrize('change', ['incomplete', 'duplicate', 'circuit'])
def test_bad_cohort_or_circuit_blocks_rollover(change):
    p, b, s = closed()
    if change == 'incomplete':
        b['arms']['current']['valid'] = 298
    elif change == 'duplicate':
        s['jobs'][0]['task_id'] = s['jobs'][1]['task_id']
    else:
        s['circuit_breaker'] = {'reason': 'quota'}
    assert queue.closure(p, b, s, live=False) != 'closed_sweep'


def test_missing_confirmation_does_not_create_or_prepare(tmp_path):
    with pytest.raises(ValueError, match='confirmation'):
        queue.run(tmp_path/'out', tmp_path/'gpt', tmp_path/'ds', confirmed_auto_group=False)
    assert not (tmp_path/'out').exists()


def test_only_closed_spider_can_continue_with_live_bird(tmp_path, monkeypatch):
    import resume_bird_formal
    f = queue.formal
    f.write(tmp_path/'progress.json', {'state': 'running', 'children': {
        'bird': {'pid': 10, 'running': True}, 'spider': {'pid': 20, 'running': False, 'exit_code': 0}}})
    f.write(tmp_path/'coordinator_pid.json', {'pid': 1, 'children': {'bird': 10, 'spider': 20}})
    f.write(tmp_path/'spider/progress.json', {'jobs': []})
    monkeypatch.setattr(resume_bird_formal, 'process_alive', lambda pid: pid in {1, 10})
    with pytest.raises(ValueError, match='closed'):
        queue.entry.recovery.require_spider_closed(tmp_path)
    queue.entry.recovery.require_spider_closed(tmp_path, allow_live_bird=True)
    monkeypatch.setattr(resume_bird_formal, 'process_alive', lambda pid: True)
    with pytest.raises(ValueError, match='closed'):
        queue.entry.recovery.require_spider_closed(tmp_path, allow_live_bird=True)


def test_runtime_exclusion_requires_exact_observed_projection_failure(tmp_path):
    f = queue.formal
    f.write(tmp_path/'spider/progress.json', {'jobs': [
        {'id': 'a', 'task_id': 'a', 'state': 'worker_error'},
        {'id': 'b', 'task_id': 'b', 'state': 'worker_error'},
        {'id': 'c', 'task_id': 'c', 'state': 'completed', 'quality_valid': True}]})
    for name in ('a', 'b', 'c'):
        path = tmp_path/'spider'/name/'trial.stdout.log'
        path.parent.mkdir(parents=True)
        path.write_text("output_contract.py\nAttributeError: 'Scope' object has no attribute 'set_operation_scopes'" if name != 'b' else 'HTTP 401 invalid token')
    assert set(queue.entry.recovery.projection_runtime_failures(tmp_path)) == {'a'}


def test_combined_scan_does_not_hide_runtime_failure_or_repeat_valid_answer(tmp_path):
    f = queue.formal
    old, new = tmp_path/'old', tmp_path/'new'
    f.write(old/'spider/progress.json', {'state': 'circuit_stopped', 'jobs': [
        {'task_id': 'done', 'state': 'completed', 'score': 0},
        {'task_id': 'broken', 'state': 'worker_error'}, {'task_id': 'todo', 'state': 'queued'}]})
    f.write(new/'spider/progress.json', {'state': 'completed', 'jobs': [{'task_id': 'todo', 'state': 'completed', 'score': 1}]})
    f.write(new/'runtime_exclusions.json', {'broken': 'runtime error, unscored'})
    result = queue.combined_spider([old, new])
    jobs = {job['task_id']: job for job in result['jobs']}
    assert len(jobs) == 3 and jobs['done']['score'] == 0 and jobs['todo']['score'] == 1
    assert jobs['broken']['state'] == 'runtime_blocked'


def test_fresh_350_budget_preserves_cumulative_origin_and_reserve(tmp_path):
    root = tmp_path/'campaign/replicate-01'
    f = queue.formal
    opening = {'total_used': 1234, 'total_available': 4567}
    f.write(root/'progress.json', {'state': 'prepared'})
    f.write(root/'manifest.json', {'opening_quota': opening, 'observed_stop_usd': 300, 'reserve_usd': 20})
    f.write(root.parent/'campaign.json', {'opening_quota': opening, 'observed_stop_usd': 300, 'reserve_usd': 20})
    f.write(root/'bird/runtime.json', {'observed_stop_usd': 300, 'model': 'gpt-5.6-terra', 'model_step_limit': 20})
    queue.set_unstarted_budget(root)
    assert f.read(root/'manifest.json')['observed_stop_usd'] == 350
    assert f.read(root/'manifest.json')['opening_quota'] == opening
    assert f.read(root/'manifest.json')['reserve_usd'] == 20
    assert f.read(root.parent/'campaign.json')['opening_quota'] == opening
    assert f.read(root/'bird/runtime.json')['model_step_limit'] == 20
    f.write(root/'coordinator_pid.json', {'pid': 99})
    with pytest.raises(ValueError, match='admitted'):
        queue.set_unstarted_budget(root)


def test_transport_gate_supports_explicit_gpt_without_claude_fallback():
    p, b, s = closed()
    b.update(state='stopped', workers=[])
    b['arms']['current'].update(valid=19, completed=25, infra=6)
    kwargs = dict(live=False, root_stop=None,
        bird_stop={'reason': 'three_consecutive_infrastructure_failures'}, retained=0,
        receipts=[{'requested_model': 'gpt-5.6-terra', 'http_status': 502, 'usage_known': False}])
    assert queue.bird_guard.decision(p, b, expected_model='gpt-5.6-terra', **kwargs) == 'recover_transport'
    assert queue.bird_guard.decision(p, b, expected_model='deepseek-v4-flash', **kwargs) == 'needs_model_route_review'


def test_reused_pid_or_sibling_directory_is_not_the_original_owner(tmp_path):
    root = (tmp_path/'replicate-01').resolve()
    assert queue.references_root(['python', '--output', str(root)], root)
    assert queue.references_root(['python', '--output', str(root/'spider/task')], root)
    assert not queue.references_root(['python', '--output', str(tmp_path/'replicate-01-recovery')], root)
    assert not queue.references_root(['python', '--output', str(tmp_path/'unrelated')], root)


def test_preflight_launcher_is_live_before_coordinator_pid_file(tmp_path, monkeypatch):
    from types import SimpleNamespace
    root = tmp_path.resolve()
    process = SimpleNamespace(info={'pid': 12, 'cmdline': ['python', 'resume_bird_formal.py', '--output', str(root)]})
    monkeypatch.setattr(queue.psutil, 'process_iter', lambda fields: [process])
    assert queue.owner_live(root)
    process.info['cmdline'] = ['powershell', '-File', 'watch.ps1', '-ResultDir', str(root)]
    assert not queue.owner_live(root)


def test_deepseek_can_progress_without_claiming_incomplete_gpt_finished(tmp_path):
    selected = queue.model_schedule(tmp_path/'gpt', tmp_path/'ds', ['deepseek-v4-flash'])
    assert [(model, repeat) for model, repeat, root in selected] == [('deepseek-v4-flash', i) for i in (1, 2, 3)]
    assert all(root.parent == tmp_path/'ds' for model, repeat, root in selected)


@pytest.mark.parametrize('models', [[], ['gpt-5.6-terra', 'gpt-5.6-terra'], ['unknown']])
def test_invalid_model_schedule_is_rejected(tmp_path, models):
    with pytest.raises(ValueError, match='supported model'):
        queue.model_schedule(tmp_path/'gpt', tmp_path/'ds', models)


def test_dependency_drain_checks_paid_children_even_after_supervisor_exits(tmp_path, monkeypatch):
    queue.formal.write(tmp_path/'progress.json', {'state': 'needs_review', 'supervisor_pid': 10,
        'bird_result_dir': str(tmp_path/'bird'), 'spider_result_dir': str(tmp_path/'spider')})
    monkeypatch.setattr(queue, 'alive', lambda pid: False)
    monkeypatch.setattr(queue, 'owner_live', lambda root: root == tmp_path/'spider')
    assert queue.sequence_has_live_work(tmp_path)
    monkeypatch.setattr(queue, 'owner_live', lambda root: False)
    assert not queue.sequence_has_live_work(tmp_path)


def test_old_service_ports_are_not_reused_for_a_different_model(tmp_path, monkeypatch):
    f = queue.formal
    f.write(tmp_path/'progress.json', {'state': 'prepared'})
    f.write(tmp_path/'manifest.json', {'model': 'deepseek-v4-flash', 'shared_model_steps_per_task': 20})
    f.write(tmp_path/'bird/runtime.json', {'model': 'deepseek-v4-flash', 'model_step_limit': 20,
        'service_ports': [16000, 16100, 16200, 16300]})
    monkeypatch.setattr(queue, 'ports_available', lambda ports: 16000 not in ports)
    assert queue.select_unstarted_ports(tmp_path) == [38000, 38100, 38200, 38300]
    assert f.read(tmp_path/'bird/runtime.json')['model_step_limit'] == 20
    assert f.read(tmp_path/'manifest.json')['shared_model_steps_per_task'] == 20
    f.write(tmp_path/'coordinator_pid.json', {'pid': 1})
    with pytest.raises(ValueError, match='unstarted'):
        queue.select_unstarted_ports(tmp_path)


def test_reused_pid_of_a_same_run_idle_service_is_not_a_paid_worker():
    assert queue.evaluation_command(['python', 'resume_bird_formal.py', '--output', 'run'])
    assert queue.evaluation_command(['python', 'agent_job.py', '--output', 'run/trials/a'])
    assert not queue.evaluation_command(['python', 'native_simulator_host.py', '--run-root', 'run/bird'])
    assert not queue.evaluation_command(['python', 'service_host.py', '--run-root', 'run/bird'])
