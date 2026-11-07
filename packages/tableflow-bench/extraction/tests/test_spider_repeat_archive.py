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
