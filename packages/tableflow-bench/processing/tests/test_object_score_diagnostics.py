"""Official verdicts remain unchanged; diagnostics retain pre-folding checks."""
from pathlib import Path

import pytest

from tableflow_bench.processing.sheetcopilot_scoring import _ComparatorHandle


def make_comparator(*, raise_after=False):
    namespace = {}
    exec('''
def compare_charts(a, b, board):
    return {'chart_type': True, 'chart_series': False, 'chart_legend': True}
def compare_workbooks(a, b, board):
    result = compare_charts(a, b, board)
    result.update({key: False for key in result})
    if raise_after:
        raise RuntimeError('COM interrupted')
    return result, False
''', namespace)
    namespace['raise_after'] = raise_after
    return namespace


def test_object_diagnostic_is_a_snapshot_not_a_new_score():
    module = make_comparator()
    original = module['compare_charts']
    compare = _ComparatorHandle(module['compare_workbooks'], {'backend': 'official_windows_excel_com_hidden'})
    report, passed, _ = compare(Path('gt.xlsx'), Path('out.xlsx'), {})
    assert passed is False and not any(report.values())
    assert compare.object_checks == [{'kind': 'chart', 'detail': {
        'chart_type': True, 'chart_series': False, 'chart_legend': True}}]
    assert module['compare_charts'] is original
    compare(Path('gt.xlsx'), Path('out.xlsx'), {})
    assert len(compare.object_checks) == 1  # no leak from previous reference


def test_official_error_still_propagates_and_wrapper_is_restored():
    module = make_comparator(raise_after=True)
    original = module['compare_charts']
    compare = _ComparatorHandle(module['compare_workbooks'], {'backend': 'official_windows_excel_com_hidden'})
    with pytest.raises(RuntimeError, match='COM interrupted'):
        compare(Path('gt.xlsx'), Path('out.xlsx'), {})
    assert module['compare_charts'] is original
    assert compare.object_checks[0]['detail']['chart_type'] is True
