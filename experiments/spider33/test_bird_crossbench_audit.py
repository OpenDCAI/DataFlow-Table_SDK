import pytest

from audit_bird_crossbench import analyze_task, latest_valid, sql_identity


def test_latest_noninfra_is_not_last_append_or_best_score():
    rows = [{'task_id': 'a', 'phase1_passed': True},
            {'task_id': 'a', 'phase1_passed': False},
            {'task_id': 'a', 'error_class': 'infra_failure'}]
    assert latest_valid(rows, ['a']) == [rows[1]]


def test_manifest_coverage_is_mandatory():
    with pytest.raises(ValueError):
        latest_valid([{'task_id': 'a'}], ['a', 'b'])
    with pytest.raises(ValueError):
        latest_valid([{'task_id': 'a'}, {'task_id': 'b'}], ['a'])


def test_distinct_literals_and_phases_are_not_duplicates():
    assert sql_identity("SELECT 'A'") != sql_identity("SELECT 'a'")
    actions = [{'action': 'submit_sql', 'phase': phase, 'arguments': {'sql': sql},
                'response': {'passed': False, 'message': 'not correct'}}
               for phase, sql in [(1, 'SELECT 1'), (2, 'SELECT 1'), (2, 'SELECT 2')]]
    row = analyze_task({'task_id': 'x', 'actions': actions})
    assert 'resubmission_of_previously_rejected_sql' not in row['signals']


def test_success_after_execute_error_is_not_final_failure():
    row = analyze_task({'task_id': 'x', 'phase1_passed': True, 'phase2_passed': True,
        'actions': [{'action': 'execute_sql', 'phase': 1, 'response': {
            'success': False, 'error': 'column missing does not exist'}}]})
    assert row['outcome'] == 'phase2_passed'
    assert row['signals']['execute_error'] == 1


def test_generic_rejection_does_not_invent_root_cause():
    action = {'action': 'submit_sql', 'phase': 1, 'arguments': {'sql': 'select 1'},
              'response': {'passed': False, 'message': 'SQL not correct'}}
    row = analyze_task({'task_id': 'x', 'actions': [action, action]})
    assert row['signals']['resubmission_of_previously_rejected_sql'] == 1
    assert row['signals']['generic_rejection_without_diagnostic_cause'] == 2
    assert row['execution_error_types'] == {}
