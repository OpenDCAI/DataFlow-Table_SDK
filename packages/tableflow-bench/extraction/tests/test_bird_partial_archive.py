"""Partial exports must not pretend pending tasks were evaluated."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import archive_bird_partial as archive


def sample():
    cohort = [str(i) for i in range(300)]
    row = {'task_id': '0', 'arm': 'current', 'attempt': 2,
           'record': {'task_id': '0', 'phase1_passed': False, 'phase2_passed': False,
                      'total_reward': 0, 'elapsed_seconds': 10, 'error_class': 'agent_failure',
                      'actions': [{'arguments': {'sql': 'PRIVATE_SQL'}}],
                      'metadata': {'model': 'claude-sonnet-5', 'model_step_limit': 20, 'actual_model_calls': 20}}}
    return cohort, {'0': row}, 'claude-sonnet-5'


def test_keeps_valid_wrong_and_pending_without_exporting_sql_or_metadata():
    result = archive.build(*sample())
    assert result['valid_outcomes'] == 1 and result['pending'] == 299
    assert result['p1'] == 0 and result['valid_outcome_error_classes'] == {'agent_failure': 1}
    assert result['task_evidence'][0]['accepted_attempt'] == 2
    assert 'PRIVATE_SQL' not in str(result)
    assert result['status'] == 'PARTIAL_NOT_A_FULL_RUN'


@pytest.mark.parametrize('change', ['infra', 'wrong_model', 'over_budget', 'outside_cohort'])
def test_mismatched_or_invalid_evidence_refused(change):
    args = sample()
    record = args[1]['0']['record']
    if change == 'infra':
        record['error_class'] = 'infra_failure'
    elif change == 'wrong_model':
        record['metadata']['model'] = 'gpt-5.6-terra'
    elif change == 'over_budget':
        record['metadata']['actual_model_calls'] = 21
    else:
        args[1]['outside'] = args[1].pop('0')
    with pytest.raises(ValueError):
        archive.build(*args)
