"""Public archives must preserve failures and the fixed denominator."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import archive_our_spider_repeat as archive


def inputs():
    cohort = [str(i) for i in range(67)]
    valid = [{'task_id': '0', 'score': 1, 'submitted': 1, 'quality_valid': True,
              'delivery_mechanism': 'modeled_sql'},
             {'task_id': '1', 'score': 0, 'submitted': 0, 'quality_valid': True}]
    latest = {task: {'task_id': task, 'state': 'preflight_blocked'} for task in cohort}
    latest['2']['state'] = 'resource_blocked'
    latest['3'].update(state='completed', error_class='infra_failure')
    witnesses = {job['task_id']: ({'record': {'task_id': job['task_id'], 'elapsed_seconds': 10},
                                  'score': {'correct': job['score'], 'submitted': job['submitted']},
                                  'request_budget': {'limit': 20, 'used': 3}}, 'sha',
                                 {'memory_limit_bytes': 8589934592, 'assigned_before_execution': True,
                                  'status': 'exited'}) for job in valid}
    return cohort, valid, latest, witnesses


def test_valid_wrong_is_retained_and_infrastructure_is_not_quality_failure():
    report = archive.summarize(*inputs())
    assert report['valid_outcomes'] == 2
    assert report['correct'] == report['submitted'] == 1
    assert report['fixed_denominator_accuracy'] == 1 / 67
    assert report['unscored']['memory_limit'] == ['2']
    assert report['unscored']['transport'] == ['3']
    assert sum(map(len, report['unscored'].values())) == 65


@pytest.mark.parametrize('field,value', [('limit', 21), ('used', 21)])
def test_step_policy_violation_refuses_publication(field, value):
    args = inputs()
    args[3]['0'][0]['request_budget'][field] = value
    with pytest.raises(ValueError, match='20-request'):
        archive.summarize(*args)


def test_invalid_memory_policy_refuses_uniform_guard_claim():
    args = inputs()
    args[3]['0'][2]['assigned_before_execution'] = False
    with pytest.raises(ValueError, match='8GiB'):
        archive.summarize(*args)


def test_unknown_usage_cannot_be_published_as_valid():
    args = inputs()
    args[3]['0'][0]['unknown_usage'] = 1
    with pytest.raises(ValueError, match='valid trial evidence'):
        archive.summarize(*args)


def test_proven_zero_model_input_reuse_does_not_require_an_allocated_request_budget():
    args = inputs()
    args[1][0]['delivery_mechanism'] = 'provided_input_only'
    args[3]['0'][0].update(request_budget={'limit': 0, 'used': 0}, requests=0, module_calls=0)
    result = archive.summarize(*args)
    assert result['correct_mechanisms'] == {'provided_input_only': 1}
    assert result['task_evidence'][0]['zero_model_input_reuse']
    args[3]['0'][0]['requests'] = 1
    with pytest.raises(ValueError, match='20-request'):
        archive.summarize(*args)


def test_percentile_interpolation_matches_existing_report():
    assert archive.percentile([10, 30], .9) == 28


def test_closed_worker_crash_is_disclosed_without_hiding_unstarted_tasks():
    state = {'state': 'circuit_stopped', 'workers_active': 0,
             'circuit_breaker': [{'reason': 'worker_error'}],
             'jobs': [{'task_id': 'x', 'state': 'worker_error'}]}
    archive.require_terminal_sweep(state, ['x'])
    state['jobs'].append({'task_id': 'y', 'state': 'queued'})
    with pytest.raises(ValueError, match='terminal'):
        archive.require_terminal_sweep(state, ['x', 'y'])


def test_publication_cannot_ignore_a_budget_or_protocol_circuit():
    state = {'state': 'circuit_stopped', 'workers_active': 0,
             'circuit_breaker': [{'reason': 'budget'}],
             'jobs': [{'task_id': 'x', 'state': 'completed'}]}
    with pytest.raises(ValueError, match='terminal'):
        archive.require_terminal_sweep(state, ['x'])


def test_continuation_can_finish_previously_queued_tasks_but_not_hide_them():
    old = {'state': 'circuit_stopped', 'circuit_breaker': [{'reason': 'worker_error'}],
           'jobs': [{'task_id': 'x', 'state': 'worker_error'}, {'task_id': 'y', 'state': 'queued'}]}
    new = {'state': 'completed', 'jobs': [{'task_id': 'y', 'state': 'completed'}]}
    result = archive.merge_terminal_sweeps(['x', 'y'], [(old, ['x', 'y']), (new, ['y'])])
    assert result['x']['state'] == 'worker_error' and result['y']['state'] == 'completed'
    with pytest.raises(ValueError, match='terminal'):
        archive.merge_terminal_sweeps(['x', 'y'], [(old, ['x', 'y'])])
    new['jobs'][0]['state'] = 'running'
    with pytest.raises(ValueError, match='closed'):
        archive.merge_terminal_sweeps(['x', 'y'], [(old, ['x', 'y']), (new, ['y'])])


def test_preflight_crash_only_closes_with_verified_reference_absence():
    state = {'state': 'circuit_stopped', 'workers_active': 0,
             'circuit_breaker': [{'reason': 'preflight_error', 'detail': 'preflight_process_failed', 'job': 'x__enhanced'}],
             'jobs': [{'id': 'x__enhanced', 'task_id': 'x', 'state': 'preflight_error'}]}
    with pytest.raises(ValueError, match='terminal'):
        archive.require_terminal_sweep(state, ['x'])
    state['jobs'][0]['verified_reference_input_missing'] = True
    archive.require_terminal_sweep(state, ['x'])
    state['circuit_breaker'][0]['job'] = 'other__enhanced'
    with pytest.raises(ValueError, match='terminal'):
        archive.require_terminal_sweep(state, ['x'])


def test_missing_reference_is_not_a_model_wrong_answer():
    args = inputs()
    args[2]['4'].update(state='preflight_error', verified_reference_input_missing=True)
    result = archive.summarize(*args)
    assert result['unscored']['reference_input_missing'] == ['4']
    assert result['correct'] == 1 and result['valid_outcomes'] == 2


def reviewed_sibling_inputs(tmp_path):
    old, new = tmp_path / 'old', tmp_path / 'new'
    f = archive.formal
    review = tmp_path / 'review.json'
    f.write(review, {'kind': 'offline_protocol_stop_review_not_a_score_change',
        'model_calls_by_review': 0, 'source_product_unchanged': True,
        'protocol_options_changed': False, 'old_failed_tasks_retried': False,
        'reviewed_utc': '2026-11-07T12:00:00+00:00'})
    f.write(old / 'dispatch-stop.json', {'reason': 'repeated_structured_output_failures', 'benchmark': 'bird'})
    f.write(new / 'manifest.json', {'continuation_from': str(old.resolve()),
        'created_utc': '2026-11-07T12:01:00+00:00',
        'operator_protocol_review': {'path': str(review), 'sha256': f.digest(review)}})
    return old, new, review


def test_verified_sibling_hold_can_only_close_with_all_queued_tasks_finished(tmp_path):
    old, new, _ = reviewed_sibling_inputs(tmp_path)
    proof = archive.reviewed_sibling_stop(old, new)
    state = {'state': 'circuit_stopped', 'workers_active': 0,
        'verified_sibling_stop_review': proof,
        'circuit_breaker': [{'reason': 'shared_parent_dispatch_stop', 'marker': proof['marker_path']}],
        'jobs': [{'task_id': 'x', 'state': 'queued'}]}
    with pytest.raises(ValueError, match='terminal'):
        archive.merge_terminal_sweeps(['x'], [(state, ['x'])])
    final = {'state': 'completed', 'jobs': [{'task_id': 'x', 'state': 'completed'}]}
    assert archive.merge_terminal_sweeps(['x'], [(state, ['x']), (final, ['x'])])['x']['state'] == 'completed'
    state.pop('verified_sibling_stop_review')
    with pytest.raises(ValueError, match='closed'):
        archive.merge_terminal_sweeps(['x'], [(state, ['x']), (final, ['x'])])


@pytest.mark.parametrize('change', ['hash', 'budget', 'same_branch', 'lineage', 'late_review'])
def test_unverified_or_non_sibling_stop_cannot_be_waived(tmp_path, change):
    old, new, review = reviewed_sibling_inputs(tmp_path)
    f = archive.formal
    if change == 'hash':
        f.write(review, {})
    elif change in ('budget', 'same_branch'):
        f.write(old / 'dispatch-stop.json', {'reason': 'budget' if change == 'budget' else 'repeated_structured_output_failures',
                                           'benchmark': 'bird' if change == 'budget' else 'spider'})
    else:
        plan = f.read(new / 'manifest.json')
        plan['continuation_from' if change == 'lineage' else 'created_utc'] = (
            str(tmp_path / 'unrelated') if change == 'lineage' else '2026-11-07T11:59:00+00:00')
        f.write(new / 'manifest.json', plan)
    assert archive.reviewed_sibling_stop(old, new) is None


def preflight_timeout_inputs(tmp_path):
    old, new = tmp_path / 'old', tmp_path / 'new'
    f = archive.formal
    job = {'id': 'x__enhanced', 'task_id': 'x', 'state': 'preflight_error',
           'phase': 'preflight', 'exit_code': 1, 'quality_valid': False}
    log = old / 'spider/x__enhanced/preflight.stdout.log'
    log.parent.mkdir(parents=True)
    log.write_text("subprocess.TimeoutExpired: Command '['dbt', 'parse']' timed out after 120 seconds")
    plan = {'model': 'deepseek-v4-flash', 'replicate': 3,
            'opening_quota': {'total_used': 10}, 'shared_model_steps_per_task': 20}
    f.write(old / 'manifest.json', plan)
    review = tmp_path / 'review.json'
    f.write(review, {'kind': 'finite_same_repeat_infrastructure_recovery', 'model_calls_by_review': 0,
        'unchanged_source_and20_model_step_limit': True, 'original_financial_origin_preserved': True,
        'valid_wrong_answers_retried': False, 'zero_call_preflight_timeout_task': 'x',
        'zero_call_preflight_log_sha256': f.digest(log)})
    f.write(new / 'manifest.json', {**plan, 'continuation_from': str(old.resolve()),
        'operator_infrastructure_recovery_review': {'path': str(review), 'sha256': f.digest(review)}})
    f.write(new / 'spider_jobs.json', [{'task_id': 'x'}])
    f.write(new / 'spider/progress.json', {'jobs': [{'task_id': 'x', 'state': 'completed'}]})
    f.write(old / 'spider/progress.json', {'state': 'circuit_stopped', 'workers_active': 0,
        'jobs': [job, {'task_id': 'y', 'id': 'y__enhanced', 'state': 'queued'}],
        'circuit_breaker': [{'reason': 'preflight_error', 'detail': 'preflight_process_failed',
                            'job': 'x__enhanced'}]})
    return old, new, job, review


def test_recovered_setup_timeout_never_waives_unfinished_cohort(tmp_path):
    old, new, job, _ = preflight_timeout_inputs(tmp_path)
    proof = archive.reviewed_preflight_timeout(old, job, new)
    assert proof['task_id'] == 'x' and 'path' not in proof
    state = archive.evidenced_snapshot(old, new)
    assert archive.terminal_circuit(state)
    with pytest.raises(ValueError, match='terminal'):
        archive.merge_terminal_sweeps(['x', 'y'], [(state, ['x', 'y'])])
    final = {'state': 'completed', 'jobs': [{'task_id': 'x', 'state': 'completed'},
                                         {'task_id': 'y', 'state': 'completed'}]}
    assert archive.merge_terminal_sweeps(['x', 'y'], [(state, ['x', 'y']),
                                                     (final, ['x', 'y'])])['x']['state'] == 'completed'


@pytest.mark.parametrize('change', ['paid', 'hash', 'lineage', 'budget', 'step',
                                    'not_scheduled', 'still_running', 'other_error'])
def test_preflight_recovery_requires_zero_calls_matching_lineage_and_final_task(tmp_path, change):
    old, new, job, review = preflight_timeout_inputs(tmp_path)
    f = archive.formal
    if change == 'paid':
        (old / 'spider/x__enhanced/receipts.jsonl').write_text('{}\n')
    elif change == 'hash':
        f.write(review, {})
    elif change in ('lineage', 'budget', 'step'):
        plan = f.read(new / 'manifest.json')
        plan[{'lineage': 'continuation_from', 'budget': 'opening_quota',
              'step': 'shared_model_steps_per_task'}[change]] = (
            'elsewhere' if change == 'lineage' else {'total_used': 0} if change == 'budget' else 21)
        f.write(new / 'manifest.json', plan)
    elif change == 'not_scheduled':
        f.write(new / 'spider_jobs.json', [])
    elif change == 'still_running':
        f.write(new / 'spider/progress.json', {'jobs': [{'task_id': 'x', 'state': 'running'}]})
    else:
        (old / 'spider/x__enhanced/preflight.stdout.log').write_text('SyntaxError: unrelated')
    assert archive.reviewed_preflight_timeout(old, job, new) is None
