from datetime import date, datetime, timedelta, tzinfo
from decimal import Decimal
import hashlib
from pathlib import Path
import random

import pandas as pd
import pytest

from extraction.spider2_dbt.score import _load_matcher
from memoized_official_compare import make_memoized_compare, OFFICIAL_FILE_SHA256


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def comparators():
    matcher = _load_matcher(ROOT / 'external/spider2-upstream/spider2-dbt')
    original = matcher.__globals__['compare_pandas_table']
    return original, make_memoized_compare(original)


@pytest.mark.parametrize('seed', range(60))
def test_randomized_differential(seed, comparators):
    original, cached = comparators
    rng = random.Random(seed)
    pool = [None, float('nan'), 0, 1, -1, 1.001, 1.01, 1.02, True, False,
            '', '1', 'nan', 'None', 'x', Decimal('1.01'), date(2025, 1, 1),
            datetime(2025, 1, 1, 2, 3), timedelta(days=1), pd.NA, pd.NaT]
    nrows, ncols = rng.randint(0, 12), rng.randint(0, 5)
    gold = pd.DataFrame([[rng.choice(pool) for _ in range(ncols)] for _ in range(nrows)],
                        columns=range(ncols), dtype=object)
    pred = gold.copy(deep=True)
    if seed % 3 == 0 and nrows and ncols:
        pred.iloc[rng.randrange(nrows), rng.randrange(ncols)] = rng.choice(pool)
    if seed % 4 == 0:
        pred = pred.iloc[::-1]
    if seed % 5 == 0:
        pred = pred.iloc[:, ::-1]
    for columns in [[], list(range(ncols))[::2]]:
        for order in [False, True]:
            assert cached(pred, gold, columns, order) == original(pred, gold, columns, order)


@pytest.mark.parametrize('ignore_order', [False, True])
def test_official_duplicate_and_column_marginal_rules_unchanged(comparators, ignore_order):
    original, cached = comparators
    gold = pd.DataFrame({'a': [1, 2], 'b': [1, 2]})
    pred = pd.DataFrame({'only_one_column': [1, 2]})
    assert original(pred, gold, [], ignore_order) == cached(pred, gold, [], ignore_order) == 1
    gold = pd.DataFrame({'a': [1, 2], 'b': ['x', 'y']})
    pred = pd.DataFrame({'a': [1, 2], 'b': ['y', 'x']})
    assert cached(pred, gold, [], ignore_order) == original(pred, gold, [], ignore_order) == int(ignore_order)


@pytest.mark.parametrize('offset,expected', [(0.009, 1), (0.011, 0)])
def test_official_tolerance_unchanged(comparators, offset, expected):
    original, cached = comparators
    pred, gold = pd.DataFrame({'a': [1 + offset]}), pd.DataFrame({'a': [1.0]})
    assert original(pred, gold) == cached(pred, gold) == expected


def test_cache_is_scoped_and_does_not_mutate_frames(comparators):
    original, cached = comparators
    gold = pd.DataFrame({'a': [3, 1, 2], 'b': ['c', 'a', 'b']})
    pred = gold.copy(deep=True)
    snapshot = pred.copy(deep=True)
    assert cached(pred, gold, [], True) == original(pred, gold, [], True) == 1
    assert cached.memoization_stats['sort_hits'] > 0
    assert cached.memoization_stats['pair_hits'] > 0
    pd.testing.assert_frame_equal(pred, snapshot)
    pred.iloc[0, 0] = 99
    assert cached(pred, gold, [], True) == original(pred, gold, [], True) == 0


def test_zero_cache_bounds_preserve_result(comparators):
    original, _ = comparators
    cached = make_memoized_compare(original, max_sorted_values=0, max_pairs=0)
    frame = pd.DataFrame({'a': [1, 2], 'b': [3, 4]})
    assert cached(frame, frame, [], True) == original(frame, frame, [], True)
    assert cached.memoization_stats['sort_hits'] == cached.memoization_stats['pair_hits'] == 0
    assert cached.memoization_stats['sorted_values'] == 0


def test_custom_mutable_scalar_not_cached(comparators):
    original, cached = comparators

    class Scalar:
        def __str__(self):
            return 'custom'

        def __eq__(self, other):
            return isinstance(other, Scalar)

    frame = pd.DataFrame({'a': [Scalar()]}, dtype=object)
    assert cached(frame, frame, [], True) == original(frame, frame, [], True)
    assert cached.memoization_stats['sort_hits'] == cached.memoization_stats['pair_hits'] == 0


def test_invalid_condition_columns_preserve_exception(comparators):
    original, cached = comparators
    for fn in [original, cached]:
        with pytest.raises(IndexError):
            fn(pd.DataFrame({'a': [1]}), pd.DataFrame({'a': [1]}), [9])


def test_pinned_official_source_unchanged(comparators):
    file = ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py'
    assert hashlib.sha256(file.read_bytes()).hexdigest() == OFFICIAL_FILE_SHA256


@pytest.mark.parametrize('pred,gold', [
    ([float('inf'), float('-inf'), float('nan')], [float('inf'), float('-inf'), float('nan')]),
    ([10**12 + 999], [10**12]),
    ([10**12 + 1001], [10**12]),
    ([None, float('nan')], [float('nan'), None]),
    ([1, 2, 3], [1, 2]),
    ([], [1]),
    ([1], []),
])
def test_relative_tolerance_nulls_and_lengths(comparators, pred, gold):
    original, cached = comparators
    for ignore_order in [False, True]:
        candidate = pd.DataFrame({'a': pred}, dtype=object)
        reference = pd.DataFrame({'a': gold}, dtype=object)
        assert cached(candidate, reference, [], ignore_order) == original(candidate, reference, [], ignore_order)


@pytest.mark.parametrize('flag', [[], [True], 1, None])
def test_nonstandard_order_flag_falls_back_without_new_exceptions(comparators, flag):
    original, cached = comparators
    frame = pd.DataFrame({'a': [2, 1]})
    assert cached(frame, frame, [], flag) == original(frame, frame, [], flag)


def test_builtin_datetime_with_custom_timezone_is_not_cached(comparators):
    original, cached = comparators

    class ChangingTimezone(tzinfo):
        def __init__(self):
            self.calls = 0

        def utcoffset(self, dt):
            self.calls += 1
            if self.calls > 4:
                raise ValueError('Stateful timezone')
            return timedelta(0)

        def dst(self, dt):
            return timedelta(0)

    zone = ChangingTimezone()
    frame = pd.DataFrame({'a': [datetime(2025, 1, 1, tzinfo=zone)]}, dtype=object)
    zone.calls = 0
    expected = original(frame, frame, [], True)
    zone.calls = 0
    assert cached(frame, frame, [], True) == expected
    assert cached.memoization_stats['sort_hits'] == cached.memoization_stats['pair_hits'] == 0
