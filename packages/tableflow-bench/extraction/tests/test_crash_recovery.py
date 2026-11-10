import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
from eval_quota import spent_usd
import audit_claude_our_formal as audit
from restore_latest_our_after_crash import classify_summary


def test_recharge_is_not_negative_spending():
    assert spent_usd({'total_available': 30, 'total_used': 100, 'total_granted': 130},
        {'total_available': 510, 'total_used': 120, 'total_granted': 630}) == 20/500000


def test_usage_counter_reset_is_not_free():
    with pytest.raises(ValueError):
        spent_usd({'total_used': 100}, {'total_used': 1})


def test_metadata_overlay_requires_original_hash_and_only_progress(tmp_path):
    path = tmp_path / 'progress.json'
    path.write_bytes(b'\0\0')
    before = audit.READ_OVERRIDES
    audit.READ_OVERRIDES = {str(path.resolve()): {
        'original_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
        'value': {'state': 'controllers_closed'}}}
    try:
        assert audit.read(path)['state'] == 'controllers_closed'
        assert path.read_bytes() == b'\0\0'
        path.write_bytes(b'changed')
        with pytest.raises(ValueError):
            audit.read(path)
    finally:
        audit.READ_OVERRIDES = before


@pytest.mark.parametrize('correct', [0, 1])
def test_both_valid_wrong_and_right_are_preserved(correct):
    data = {'record': {'error_class': None}, 'score': {'correct': correct, 'rows': []}}
    assert classify_summary(data)


def test_infra_or_unknown_usage_does_not_become_valid():
    assert not classify_summary({'unknown_usage': 1, 'record': {}, 'score': {}})
    assert not classify_summary({'record': {'error_class': 'infra_failure'}, 'score': {}})


def test_scorer_errors_are_not_model_failures():
    assert not classify_summary({'record': {}, 'score': {'rows': [{'error': 'reference missing'}]}})
