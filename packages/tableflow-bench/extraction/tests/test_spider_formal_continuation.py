"""Offline continuation selection must not select by correctness."""

import importlib.util
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
spec = importlib.util.spec_from_file_location('spider_continuation', ROOT / 'experiments/resume_spider_formal.py')
continuation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(continuation)


def test_preserves_valid_wrong_and_correct_and_skips_unscoreable():
    cohort = ['right', 'wrong', 'unfinished', 'infra', 'resource', 'scorer']
    retained = [{'task_id': 'right', 'score': 1}, {'task_id': 'wrong', 'score': 0}]
    assert continuation.selection(cohort, retained, ['resource'], ['scorer']) == ['unfinished', 'infra']


def test_duplicate_valid_outcomes_rejected():
    with pytest.raises(ValueError, match='Duplicate'):
        continuation.selection(['a'], [{'task_id': 'a'}, {'task_id': 'a'}], [], [])


@pytest.mark.parametrize('retained,blocked,scorer', [
    ([{'task_id': 'outside'}], [], []), ([], ['outside'], []), ([], [], ['outside']),
])
def test_out_of_cohort_records_rejected(retained, blocked, scorer):
    with pytest.raises(ValueError, match='outside'):
        continuation.selection(['a'], retained, blocked, scorer)


def test_cohort_order_is_preserved():
    assert continuation.selection(['c', 'b', 'a'], [], [], []) == ['c', 'b', 'a']
