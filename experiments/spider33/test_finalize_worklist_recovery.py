import pytest

from finalize_worklist_recovery import classify, final_cost, paired, request_policy_verified
from summarize_worklist_continuation import valid_completed_outcome


def test_budget_stop_requires_both_independent_receipts_and_actual_rejection():
    row = {'state': 'completed', 'score': 0, 'error_class': 'agent_failure', 'submitted': 0}
    summary = {'record': {'error': 'API 400: {"error": {"type": "evaluation_stopped"}}'}}
    for receipt, marker in [(False, False), (True, False), (False, True)]:
        assert valid_completed_outcome(classify(row, summary, stop_receipt=receipt, stop_marker=marker))
    audited = classify(row, summary, stop_receipt=True, stop_marker=True)
    assert audited['state'] == 'budget_stopped_unscored' and not valid_completed_outcome(audited)
    assert row['error_class'] == 'agent_failure'


def test_a_late_stop_marker_does_not_erase_a_finished_wrong_answer():
    row = {'state': 'completed', 'score': 0, 'error_class': None, 'submitted': 1}
    assert classify(row, {'record': {'error': None}}, stop_receipt=True, stop_marker=True) == row


def test_final_accounting_uses_final_snapshot_not_cached_monitor_cost():
    assert final_cost({'total_available': 20000000, 'total_granted': 30000000},
                      {'checked_utc': 'final', 'final': {'total_available': 10000000, 'total_granted': 30000000}})[
                          'observed_original_account_delta_usd'] == 20
    with pytest.raises(ValueError):
        final_cost({'total_granted': 3}, {'final': {'total_granted': 4}})


def test_no_model_provided_input_path_does_not_require_a_started_budget():
    row = {'delivery_mechanism': 'provided_input_only'}
    summary = {'request_budget': {'used': 0, 'limit': 0}, 'requests': 0}
    assert request_policy_verified(row, summary)
    assert not request_policy_verified({'delivery_mechanism': 'modeled_sql'}, summary)
    assert not request_policy_verified(row, {**summary, 'requests': 1})
    assert not request_policy_verified(row, {'request_budget': {'used': 21, 'limit': 20}})


def test_pairing_preserves_true_failures_but_excludes_budget_stops():
    jobs = [{'task_id': str(i), 'state': 'completed', 'score': 0} for i in range(62)]
    jobs[0].update(state='budget_stopped_unscored', score=None)
    jobs[1].update(error_class='agent_failure')
    jobs[2]['score'] = 1
    old = {'rows': [{'task_id': str(i), 'success': i == 1, 'source_provenance_verified': True,
                    'requests_within_limit': True} for i in range(62)]}
    report = paired(jobs, old)
    assert report['valid_pairs'] == 61
    assert report['candidate_only_correct'] == ['2'] and report['baseline_only_correct'] == ['1']
    with pytest.raises(ValueError):
        paired(jobs[:-1], old)
