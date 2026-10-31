from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from report_scorer_compat_regression import summarize


def fixture_report():
    rows = [{'kind': 'reference', 'task_id': str(i),
             'baseline_record': {'task_id': str(i), 'p1_passed': True, 'p2_passed': False},
             'record': {'task_id': str(i), 'p1_passed': True, 'p2_passed': False}}
            for i in range(300)]
    return {'state': 'finished', 'real_model_calls': 0, 'records': rows}, [str(i) for i in range(300)]


def test_reference_non_regression_does_not_grant_automatic_live_deployment():
    report, ids = fixture_report()
    report['records'][0]['record']['p2_passed'] = True
    result = summarize(report, ids)
    assert result['eligible_for_historical_submission_audit']
    assert not result['safe_to_auto_deploy']
    assert result['phase_counts']['after']['p2_passed'] == 1
    assert len(result['phase_gains']) == 1


def test_any_previously_passing_phase_regression_blocks_promotion():
    report, ids = fixture_report()
    report['records'][0]['record']['p1_passed'] = False
    result = summarize(report, ids)
    assert not result['eligible_for_historical_submission_audit']
    assert result['phase_losses'] == [{'task_id': '0', 'phase': 'p1_passed'}]


def test_missing_and_duplicate_cases_are_not_a_completed_scope():
    report, ids = fixture_report()
    with pytest.raises(ValueError):
        summarize({**report, 'records': report['records'][:-1]}, ids)
    report['records'][-1]['task_id'] = '0'
    with pytest.raises(ValueError):
        summarize(report, ids)
