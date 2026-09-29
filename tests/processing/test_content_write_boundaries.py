"""Content-only edits and lifecycle cause ownership; no benchmark answers."""
from types import SimpleNamespace

import pytest

from tableflow.processing.runtime.workbook_operations import (
    WorkbookOperations, _capture_number_formats, _restore_number_formats,
)
from tableflow.processing.runtime.workbook_service import (
    _read_service_state, _write_service_state, _retain_failure_during_rollback,
    _service_error_details,
)


class FormatRange:
    def __init__(self, grid, r0=0, r1=None, c0=0, c1=None):
        self.grid = grid
        self.r0, self.r1 = r0, len(grid) if r1 is None else r1
        self.c0, self.c1 = c0, len(grid[0]) if c1 is None else c1
        self.Worksheet = self
        self.Columns = SimpleNamespace(Item=lambda i: FormatRange(
            grid, self.r0, self.r1, self.c0+i-1, self.c0+i))

    @property
    def NumberFormat(self):
        values = {self.grid[r][c] for r in range(self.r0, self.r1)
                  for c in range(self.c0, self.c1)}
        return next(iter(values)) if len(values) == 1 else None

    @NumberFormat.setter
    def NumberFormat(self, value):
        for r in range(self.r0, self.r1):
            for c in range(self.c0, self.c1):
                self.grid[r][c] = value

    def Cells(self, row, column):
        return self.r0 + row - 1, self.c0 + column - 1

    def Range(self, first, last):
        return FormatRange(self.grid, first[0], last[0]+1, first[1], last[1]+1)


@pytest.mark.parametrize('grid', [
    [['General'] * 3 for _ in range(8)],
    [['General', '0.00', 'yyyy-mm-dd'] for _ in range(8)],
    [['General', '0.00'], ['General', '0.00'], ['0%', '@'], ['0%', '@']],
])
def test_format_snapshot_roundtrips_mixed_ranges_without_null_to_general(grid):
    before = [row[:] for row in grid]
    calls = []
    def read(stage, fn):
        calls.append(stage)
        return fn()
    target = FormatRange(grid)
    snapshot = _capture_number_formats(target, len(grid), len(grid[0]), read)
    target.NumberFormat = 'm/d/yy'
    _restore_number_formats(snapshot)
    assert grid == before
    if len({v for row in before for v in row}) == 1:
        assert len(calls) == 1
    elif all(row == before[0] for row in before):
        assert len(calls) == 1 + 2 * len(before[0])


@pytest.mark.parametrize('failure', ['capture', 'restore'])
def test_format_failure_does_not_publish_success(failure):
    class BrokenRange:
        @property
        def NumberFormat(self):
            if failure == 'capture':
                raise RuntimeError('read disconnected')
            return 'General'
        @NumberFormat.setter
        def NumberFormat(self, value):
            raise RuntimeError('restore disconnected')
    target = BrokenRange()
    wb = SimpleNamespace(Worksheets=SimpleNamespace(
        Item=lambda name: SimpleNamespace(Range=lambda address: target)))
    api = WorkbookOperations(wb, lambda stage, action: action())
    api.begin_operation('write')
    with pytest.raises(Exception):
        api.write('Model', 'A1', 7)
    assert api.mutation_started is (failure == 'restore')
    assert api.workbook_revision == 0 and api.receipts == []


def test_only_measured_admission_timeout_is_known_infrastructure():
    details, poisoned = _service_error_details(
        TimeoutError('queue busy'), method='open', request_id='1', request_stage='admission_wait')
    assert details['origin'] == 'external_infrastructure'
    assert details['model_actionable'] is False and details['side_effects'] == 'none'
    assert not poisoned
    other, _ = _service_error_details(
        TimeoutError('unknown wait'), method='open', request_id='2',
        request_stage='input_open', lifecycle_started=True)
    assert other['origin'] == 'unknown' and other['model_actionable'] is None


@pytest.mark.parametrize('cleanup_ok', [True, False])
def test_rollback_cannot_replace_immediate_root_cause(tmp_path, cleanup_ok):
    path = tmp_path / 'state.json'
    _write_service_state(path, stage='admission_wait', state='failed',
        origin='external_infrastructure', code='excel_admission_timeout',
        model_actionable=False, side_effects='none', active_request_id='first')
    previous = _read_service_state(path)
    _write_service_state(path, stage='validation', state='failed',
        origin='model_program', code='workbook_not_open', side_effects='none')
    _retain_failure_during_rollback(path, previous, 'close', {'commit': False},
        {'request_id': 'cleanup', 'ok': cleanup_ok})
    actual = _read_service_state(path)
    assert actual['code'] == 'excel_admission_timeout'
    assert actual['active_request_id'] == 'first'
    assert actual['cleanup']['ok'] is cleanup_ok
    # A subsequent successful operation is a real recovery, not cleanup.
    _write_service_state(path, stage='service_ready', state='ready', side_effects='none')
    recovered = _read_service_state(path)
    _retain_failure_during_rollback(path, recovered, 'close', {'commit': False}, {'ok': True})
    assert _read_service_state(path)['state'] == 'ready'


def test_explicit_commit_is_not_rollback_cleanup(tmp_path):
    path = tmp_path / 'state.json'
    _write_service_state(path, stage='publication', state='ready', side_effects='durable_candidate')
    _retain_failure_during_rollback(path, {'state': 'failed'}, 'close', {'commit': True}, {'ok': True})
    assert _read_service_state(path)['state'] == 'ready'
