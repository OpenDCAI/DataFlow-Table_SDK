import compare_worklist_checkpoint as checkpoint


def baseline_row(task, **overrides):
    return {'task_id': task, 'success': False, 'score_errors': [], 'error_class': None,
            'source_provenance_verified': True, 'requests_within_limit': True, **overrides}


def test_only_common_valid_completed_tasks_are_compared(monkeypatch, tmp_path):
    old = [baseline_row('a'), baseline_row('b', success=True), baseline_row('c', error_class='infra_failure'),
           *[baseline_row('pad' + str(index)) for index in range(59)]]
    progress = {'official_scored': 3, 'confirmed_correct': 2, 'observed_original_account_delta_usd': 1,
        'jobs': [{'task_id': 'a', 'state': 'completed', 'score': 1},
                 {'task_id': 'b', 'state': 'completed', 'score': 0},
                 {'task_id': 'c', 'state': 'completed', 'score': 1},
                 {'task_id': 'pad0', 'state': 'running', 'score': 1}]}
    monkeypatch.setattr(checkpoint.prep, 'read', lambda _: {'fixed_denominator': 62, 'rows': old})
    monkeypatch.setattr(checkpoint.prep, 'digest', lambda _: 'baseline-source-hash')
    monkeypatch.setattr(checkpoint.continuation, 'summarize', lambda _: progress)
    report = checkpoint.compare(tmp_path)
    assert report['paired_valid_completed_tasks'] == 2
    assert report['candidate_only_correct'] == ['a']
    assert report['baseline_only_correct'] == ['b']
    assert report['excluded_baseline_unscored'] == ['c']
    assert not report['historical_answers_merged'] and not report['cohort_gain_verified']


def test_transport_failure_summary_is_not_an_agent_mistake_or_a_valid_score():
    valid = checkpoint.continuation.valid_completed_outcome
    assert not valid({'state': 'completed', 'error_class': 'infra_failure', 'score': 0})
    assert not valid({'state': 'completed', 'scorer_error': True})
    assert not valid({'state': 'running', 'score': 1})
    assert valid({'state': 'completed', 'error_class': 'agent_failure', 'score': 0})
    assert valid({'state': 'completed', 'error_class': None, 'score': 1})
