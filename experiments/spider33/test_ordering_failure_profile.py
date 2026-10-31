from unittest.mock import patch

import pytest

import profile_ordering_closed as diagnostic


def test_canonical_infra_does_not_require_a_nonexistent_valid_scoring_hash():
    job = {'task_id': 'sample', 'valid_outcome': False, 'error_class': 'infra_failure',
           'audit_reason': 'infra_or_scorer_error'}
    with patch.object(diagnostic, 'verify_job', side_effect=AssertionError('Not a valid scoring record')):
        result = diagnostic.describe(job)
    assert result['classification'] == 'original_infrastructure_unscored'
    assert result['summary_sha256'] is None
    assert result['real_model_calls'] == 0


def test_unknown_invalid_status_is_not_silently_called_infrastructure():
    with pytest.raises(ValueError, match='classification'):
        diagnostic.describe({'task_id': 'sample', 'valid_outcome': False,
                             'error_class': 'unknown', 'audit_reason': 'unknown'})
