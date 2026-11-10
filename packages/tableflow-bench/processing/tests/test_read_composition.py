"""Synthetic interface composition; no benchmark answers or provider calls."""
from types import SimpleNamespace

import pytest

from tableflow.processing.runtime.workbook_operations import _number_format_matrix, WorkbookOperations
from tableflow.processing.runtime.investigation import InvestigationSession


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

    def Cells(self, row, column):
        return FormatRange(self.grid, self.r0+row-1, self.r0+row,
                           self.c0+column-1, self.c0+column)

    def Range(self, first, last):
        return FormatRange(self.grid, first.r0, last.r1, first.c0, last.c1)


@pytest.mark.parametrize('pattern', ['uniform', 'columns', 'exceptions', 'checkerboard', 'unique', 'unknown'])
def test_format_read_is_exact_and_worst_case_bounded(pattern):
    rows, cols = 160, 8
    grid = [['0.00'] * cols for _ in range(rows)]
    if pattern in {'columns', 'exceptions'}:
        grid = [[f'0.{c*"0"}' for c in range(cols)] for _ in range(rows)]
    if pattern == 'exceptions':
        grid[79][2] = '@'
    if pattern == 'checkerboard':
        grid = [['0' if (r+c) % 2 else '@' for c in range(cols)] for r in range(rows)]
    if pattern == 'unique':
        grid = [[f'0"{r}_{c}"' for c in range(cols)] for r in range(rows)]
    if pattern == 'unknown':
        grid[60][2] = None
    calls = []
    def read(stage, action):
        calls.append(stage)
        return action()
    target = FormatRange(grid)
    result, _ = _number_format_matrix(target, target.NumberFormat, rows, cols, read)
    assert result == grid
    if pattern == 'uniform':
        assert len(calls) == 0
    elif pattern == 'columns':
        assert len(calls) <= 1 + 2*cols
    # Adversarial formats do not build an unbounded binary COM tree.
    assert len(calls) <= rows*cols*2 + cols*(rows//16)*4 + 2*cols+1


def test_format_transport_failure_is_not_hidden():
    target = FormatRange([['0', '@'], ['0', '@']])
    def read(stage, action):
        raise RuntimeError('RPC server disconnected')
    with pytest.raises(RuntimeError, match='disconnected'):
        _number_format_matrix(target, None, 2, 2, read)


@pytest.mark.parametrize('value', [0, False, '', None, '#REF!', 42263.0])
def test_python_formula_value_is_cache_with_provenance(value):
    fact = {'cell': 'B2', 'formula': '=A1', 'value': '=A1',
            'calculated_value': value, 'calculation_status': 'saved_workbook_cache'}
    InvestigationSession._normalize_python_value(fact)
    InvestigationSession._project_fact(fact, ['value'])
    assert fact['value'] == value
    assert fact['value_available'] is True
    assert fact['calculated_value'] == value
    assert fact['formula'] == '=A1'
    assert fact['calculation_status'] == 'saved_workbook_cache'


def test_python_missing_cache_is_not_zero_or_formula_text():
    fact = {'cell': 'B2', 'formula': '=A1', 'value': '=A1',
            'calculation_status': 'formula_cache_unavailable'}
    InvestigationSession._normalize_python_value(fact)
    InvestigationSession._project_fact(fact, ['value'])
    assert fact['value'] is None and fact['value_available'] is False
    assert 'calculated_value' not in fact


def test_python_unknown_error_cache_is_not_an_available_blank():
    fact = {'formula': '=A1', 'calculated_value': None,
            'calculation_status': 'saved_workbook_cache_error_unknown'}
    InvestigationSession._normalize_python_value(fact)
    assert fact['value'] is None and fact['value_available'] is False


def test_python_blank_constant_is_an_available_value():
    fact = {'cell': 'B2', 'formula': None, 'value': None, 'calculation_status': 'blank'}
    InvestigationSession._normalize_python_value(fact)
    InvestigationSession._project_fact(fact, ['value'])
    assert fact['value'] is None and fact['value_available'] is True


@pytest.mark.parametrize('row_types,col_types', [
    ([0, 0, 2], [0]), ([0, 1, 0, 2], [0, 0, 2]),
    ([0, 3, 0, 2], [0, 1, 0, 2]), ([2], [0]),
])
def test_pivot_partition_uses_native_line_types_not_labels(row_types, col_types):
    def axis(kinds, start, coordinate):
        return SimpleNamespace(PivotLines=SimpleNamespace(Count=len(kinds), Item=lambda i: SimpleNamespace(
            LineType=kinds[i-1], Position=i, PivotLineCells=SimpleNamespace(Item=lambda _: SimpleNamespace(
                Range=SimpleNamespace(**{coordinate: start+i-1}))))))
    table = SimpleNamespace(PivotRowAxis=axis(row_types, 5, 'Row'),
                            PivotColumnAxis=axis(col_types, 3, 'Column'))
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    from openpyxl.utils.cell import get_column_letter, range_boundaries
    address = f'C5:{get_column_letter(2+len(col_types))}{4+len(row_types)}'
    errors = []
    partition, _ = api._pivot_body_partition(table, address, errors)
    assert partition is not None and errors == []
    seen = {}
    for kind, rectangles in partition[0].items():
        for rectangle in rectangles:
            left, top, right, bottom = range_boundaries(rectangle)
            for r in range(top, bottom+1):
                for c in range(left, right+1):
                    assert (r, c) not in seen
                    seen[r, c] = kind
    for r, rk in enumerate(row_types, 5):
        for c, ck in enumerate(col_types, 3):
            expected = 'blank' if 3 in (rk, ck) else ('grand_totals' if 2 in (rk, ck)
                       else ('subtotals' if 1 in (rk, ck) else 'data'))
            assert seen[r, c] == expected


def test_pivot_partition_refuses_missing_types_and_unbounded_work():
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    table = SimpleNamespace(DataBodyRange=SimpleNamespace())
    partition, reason = api._pivot_body_partition(table, 'B2:C4', [])
    assert partition is None and 'unavailable' in reason
    partition, reason = api._pivot_body_partition(table, 'B2:C1000', [])
    assert partition is None and '512' in reason


def test_compact_parent_aggregates_are_not_mislabelled_as_detail():
    table = SimpleNamespace(
        DataFields=SimpleNamespace(Count=1),
        DataBodyRange=SimpleNamespace(Cells=lambda r, c: SimpleNamespace(
            PivotCell=SimpleNamespace(RowItems=SimpleNamespace(Count=[1, 2, 2, 0][r-1])))),
        PivotRowAxis=SimpleNamespace(PivotLines=SimpleNamespace(Count=4, Item=lambda i: SimpleNamespace(
            LineType=2 if i == 4 else 0, Position=i))),
        PivotColumnAxis=SimpleNamespace(PivotLines=SimpleNamespace(Count=1, Item=lambda i: SimpleNamespace(
            LineType=0, Position=i))))
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    result, _ = api._pivot_body_partition(table, 'B2:B5', [], axis_depths=(2, 0))
    assert result[0]['data'] == ['B3:B4']
    assert result[0]['group_aggregates'] == ['B2:B2']
    assert result[0]['grand_totals'] == ['B5:B5']


def test_multi_measure_hierarchy_is_explicitly_unavailable_not_guessed():
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    result, reason = api._pivot_body_partition(
        SimpleNamespace(DataFields=SimpleNamespace(Count=2)), 'B2:C5', [],
        axis_depths=(2, 1), all_regular=True)
    assert result is None and 'Multi-level/multi-measure' in reason


def test_direct_operation_results_preserve_history_without_extra_calls(monkeypatch):
    from tableflow.processing.sandbox import tableflow_workbook as client
    calls = []
    def fake_call(method, **params):
        calls.append(method)
        client._CALL_STATE.operation_result = {
            'operation': method, 'sheet': 'Model', 'workbook_revision': 1,
            'result_ranges': {'target': ['C2:D3']}}
        return {'legacy_key': True} if method == 'pivot' else None
    monkeypatch.setattr(client, '_call', fake_call)
    w = client.Workbook('in.xlsx', 'out.xlsx')
    written = w.write('Model', 'C2', [[1, 2], [3, 4]])
    assert written['result_ranges']['target'] == ['C2:D3']
    written['result_ranges']['target'].clear()
    assert w.last_operation_result['result_ranges']['target'] == ['C2:D3']
    w.last_operation_result['result_ranges']['target'].clear()
    assert w.operation_results[0]['result_ranges']['target'] == ['C2:D3']
    result = w.pivot('Model', 'P')
    assert result['legacy_key'] is True
    assert calls == ['write', 'pivot']


@pytest.mark.integration
@pytest.mark.parametrize('scope', ['formats', 'pivots'])
def test_real_excel_format_and_pivot_composition(tmp_path, scope):
    """Warm private Excel only; startup/queue excluded from measured reads."""
    import json
    import time
    import pythoncom
    import win32com.client
    from tableflow.processing.runtime.excel_recalculation import (
        _excel_host_lock, _open_excel_application, find_microsoft_excel,
        _read_owned_pid_file, _wait_for_owned_excel_exit, _terminate_owned_excel_processes,
    )
    app = book = None
    owned = tmp_path / 'owned.json'
    timings = []
    results = []
    pythoncom.CoInitialize()
    try:
        with _excel_host_lock(timeout_sec=120):
            try:
                app, _ = _open_excel_application(win32com.client, find_microsoft_excel(), owned_pid_file=owned)
                app.Visible = False
                app.DisplayAlerts = False
                app.EnableEvents = False
                book = app.Workbooks.Add()
                sheet = book.Worksheets.Item(1)
                sheet.Name = 'Source'
                target = sheet.Range('C20:J519')
                for pattern in (('uniform', 'columns', 'exceptions') if scope == 'formats' else ()):
                    target.NumberFormat = '0.00'
                    if pattern != 'uniform':
                        for c, fmt in zip('CDEFGHIJ', ['0', '0.00', '0.0%', 'yyyy-mm-dd', '0.000', '@', '0.00E+00', '#,##0']):
                            sheet.Range(f'{c}20:{c}519').NumberFormat = fmt
                    if pattern == 'exceptions':
                        sheet.Range('D130:D137').NumberFormat = '0.00000'
                        sheet.Range('H250').NumberFormat = '0.00%'
                    raw = target.NumberFormat
                    start = time.perf_counter()
                    result, mode = _number_format_matrix(target, raw, 500, 8, lambda _, action: action())
                    seconds = time.perf_counter() - start
                    start = time.perf_counter()
                    expected = [[target.Cells(r, c).NumberFormat for c in range(1, 9)] for r in range(1, 501)]
                    cell_seconds = time.perf_counter() - start
                    assert result == expected
                    timings.append({'pattern': pattern, 'seconds': seconds, 'cell_seconds': cell_seconds, 'mode': mode})
                sheet.Range('A1:D7').Value2 = (
                    ('Group', 'Item', 'Period', 'Amount'), ('East', 'A', 'Q1', 10),
                    ('East', 'B', 'Q2', 20), ('West', 'C', 'Q1', 30),
                    ('West', 'D', 'Q2', 40), ('East', 'A', 'Q2', 50), ('West', 'C', 'Q2', 60))
                api = WorkbookOperations(book, lambda _, action: action())
                layouts = [(['Item'], []), (['Group', 'Item'], ['Period'])] if scope == 'pivots' else []
                for index, (rows, cols) in enumerate(layouts):
                    name = 'Pivot' + str(index)
                    api.begin_operation('add_sheet')
                    api.add_sheet(name, index + 1)
                    api.begin_operation('pivot')
                    api.pivot(name, 'P' + str(index), source_sheet='Source', source_range='A1:D7',
                              destination='C5', rows=rows, columns=cols,
                              values=[{'field': 'Amount', 'aggregate': 'sum'}])
                    result = api.last_operation_result
                    results.append(result)
                    if result['range_partition_status'] != 'complete':
                        native_table = book.Worksheets.Item(name).PivotTables('P' + str(index))
                        diagnostics = {}
                        for label, action in {
                            'version': lambda: native_table.Version,
                            'cell_type': lambda: native_table.DataBodyRange.Cells(1, 1).PivotCell.PivotCellType,
                            'row_line': lambda: native_table.DataBodyRange.Cells(1, 1).PivotCell.PivotRowLine.LineType,
                            'row_axis': lambda: native_table.PivotRowAxis.PivotLines.Item(1).LineType,
                        }.items():
                            try:
                                diagnostics[label] = action()
                            except Exception as exc:
                                diagnostics[label] = repr(exc)
                        print('PIVOT_DIAGNOSTIC', diagnostics)
                    (tmp_path/'native-results.json').write_text(json.dumps({'timings': timings, 'pivots': results}, ensure_ascii=False, indent=2), encoding='utf8')
                    assert result['range_partition_status'] == 'complete', result
                    assert result['result_ranges']['data']
                    assert result['result_ranges']['grand_totals']
                    assert result['result_ranges']['data_row_labels']
                    if len(rows) > 1:
                        assert result['result_ranges']['group_aggregates']
                        assert result['result_ranges']['data'] == ['D8:E9', 'D11:E12']
                book.SaveAs(str(tmp_path/'synthetic.xlsx'), FileFormat=51)
                (tmp_path/'native-results.json').write_text(json.dumps({'timings': timings, 'pivots': results}, ensure_ascii=False, indent=2), encoding='utf8')
            finally:
                try:
                    if book is not None:
                        book.Close(SaveChanges=False)
                finally:
                    if app is not None:
                        app.Quit()
                    book = app = None
                    pids = _read_owned_pid_file(owned)
                    if not _wait_for_owned_excel_exit(pids, timeout_sec=5):
                        _terminate_owned_excel_processes(pids)
    finally:
        pythoncom.CoUninitialize()


@pytest.mark.integration
def test_real_script_composes_results_across_existing_ipc(tmp_path):
    from openpyxl import Workbook, load_workbook
    from tableflow.processing.sandbox.python_runner import run_solution_script
    workspace, output = tmp_path/'in', tmp_path/'out'
    workspace.mkdir()
    output.mkdir()
    book = Workbook()
    book.active.title = 'Source'
    for row in [('Item', 'Amount'), ('A', 10), ('A', 20), ('B', 30)]:
        book.active.append(row)
    book.save(workspace/'input.xlsx')
    book.close()
    script = tmp_path/'candidate.py'
    script.write_text('''import argparse
from tableflow_workbook import open_workbook
p=argparse.ArgumentParser(); p.add_argument('--input'); p.add_argument('--output_path_dir'); p.parse_args()
with open_workbook('input.xlsx','output.xlsx') as w:
    name=w.add_sheet('Summary',1)
    assert name == 'Summary'
    written=w.write(name,'H1',[[1,2],[3,4]])
    assert written['result_ranges']['target'] == ['H1:I2']
    r=w.pivot(name,'P',source_sheet='Source',source_range='A1:B4',destination='A1',
              rows=['Item'],values=[{'field':'Amount','aggregate':'sum'}])
    assert r['range_partition_status']=='complete', r
    assert r['result_ranges']['data']==['B2:B3'], r
    assert r['result_ranges']['data_row_labels']==['A2:A3'], r
    c=w.chart(name,'C','column',[{'sheet':name,'x':r['result_ranges']['data_row_labels'][0],
                                 'y':r['result_ranges']['data'][0]}])
    assert c['series_count']==1 and c['series'][0]['point_count']==2, c
''', encoding='utf8')
    result = run_solution_script(script_path=script, input_dir=workspace, output_dir=output,
                                 timeout_sec=120, workbook_recalculation_mode='auto')
    assert result.ok, (result.stdout, result.stderr)
    saved = load_workbook(output/'output.xlsx')
    assert len(saved['Summary']._charts) == 1
    assert len(saved['Summary']._pivots) == 1
    saved.close()
