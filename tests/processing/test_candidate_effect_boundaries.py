"""Script draft ownership and observed effects; no provider or benchmark answers."""
from contextlib import contextmanager
import asyncio
import copy
import hashlib
import json
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill
from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula
from mcp.types import CallToolRequestParams

from tableflow.processing.runtime import workbook_service as service
from tableflow.processing.runtime.candidate_probe import (
    _bounded_workbook_diff, _observe_declared_effect,
)
from tableflow.processing.sandbox import python_runner as runner
from tableflow.processing.runtime.workbook_contract import json_safe
from tableflow.processing.runtime.workbook_evidence_store import _basic_openpyxl_fact
from tableflow.processing.runtime.workbook_sheet_roles import SheetRole
from tableflow.processing.tools.processing_tools import (
    _public_candidate_receipt, _openpyxl_cell_fact, _visible_cell_value, build_processing_mcp_server,
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def saved_record(path):
    return {"sha256": digest(path), "source": "input.xlsx", "operations": [],
            "state": {"status": "available", "objects": [{"name": "Original"}]},
            "excel_recalculation": {"status": "available", "calculated_values": [{"value": 7}]},
            "workbook_version": "session:1:rev:2", "workbook_revision": 2,
            "read_calculation_barriers": [{"revision": 2}]}


def test_unchanged_native_draft_reuses_receipt_without_another_excel_call(tmp_path):
    output = tmp_path / 'output.xlsx'
    output.write_bytes(b'unchanged')
    records = {output.name: saved_record(output)}
    before = copy.deepcopy(records)
    runner._finalize_native_drafts(records, tmp_path)
    assert records == before


@pytest.mark.parametrize('missing', [False, True])
def test_revised_or_removed_draft_never_inherits_native_state_or_calculations(tmp_path, missing):
    output = tmp_path / 'output.xlsx'
    output.write_bytes(b'native')
    records = {output.name: saved_record(output)}
    original = copy.deepcopy(records[output.name])
    if missing:
        output.unlink()
    else:
        output.write_bytes(b'python')
    runner._finalize_native_drafts(records, tmp_path)
    record = records[output.name]
    assert record['sha256'] == (None if missing else digest(output))
    assert record['native_session_snapshot']['sha256'] == original['sha256']
    assert record['excel_recalculation']['status'] == 'stale'
    assert record['excel_recalculation']['calculated_values'] == []
    assert record['state']['objects'] == []
    assert record['read_calculation_barriers'] == []
    assert record['workbook_revision'] is None


@pytest.mark.parametrize('returncode', [0, 1, 124])
def test_script_boundary_allows_sequential_edit_without_hiding_script_failure(tmp_path, monkeypatch, returncode):
    script = tmp_path / 'script.py'
    script.write_text('from tableflow_workbook import open_workbook\n', encoding='utf-8')
    output = tmp_path / 'out'
    output.mkdir()
    records = {}
    calls = []

    @contextmanager
    def fake_service(*args, **kwargs):
        yield {}, records

    def execute(**kwargs):
        calls.append(kwargs)
        artifact = output / 'output.xlsx'
        artifact.write_bytes(b'native')
        records[artifact.name] = saved_record(artifact)
        artifact.write_bytes(b'python final')
        return runner.PythonExecutionResult(
            returncode, 'script output', 'ValueError: primary' if returncode else '', [],
            [str(artifact)], execution_event={'code': 'script_error' if returncode else 'process_exit'})

    monkeypatch.setattr(service, 'workbook_service', fake_service)
    monkeypatch.setattr(runner, '_run_prepared_solution_inner', execute)
    result = runner._run_prepared_solution_script(
        script_path=script, input_dir=tmp_path, output_dir=output, timeout_sec=3)
    assert len(calls) == 1
    assert result.returncode == returncode
    assert result.execution_event['code'] == ('script_error' if returncode else 'process_exit')
    assert result.stderr == ('ValueError: primary' if returncode else '')
    assert result.workbook_operations['output.xlsx']['finalization']['status'] == 'draft_revised'


def workbook_pair(tmp_path):
    source, candidate = tmp_path / 'input.xlsx', tmp_path / 'output.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = 'Model'
    sheet['B2'] = DataTableFormula(ref='B2:C3', dt2D=True, r1='E1', r2='E2')
    sheet['B3'] = 3
    sheet['C2'] = 4
    sheet['C3'] = 5
    sheet['G5'] = '=A1+1'
    book.save(source)
    book.save(candidate)
    book.close()
    return source, candidate


def test_diff_separates_formula_data_table_results_and_style_without_hiding_changes(tmp_path):
    source, candidate = workbook_pair(tmp_path)
    book = load_workbook(candidate)
    sheet = book.active
    sheet['A1'].fill = PatternFill('solid', fgColor='00FF00')
    sheet['B3'] = 99
    sheet['G5'] = '=A1+2'
    book.save(candidate)
    book.close()
    before = (digest(source), digest(candidate))
    report = _bounded_workbook_diff(source, candidate, max_changed_samples=2)
    assert report['change_kind_counts'] == {
        'formula': 1, 'value': 0, 'calculation_output': 1, 'style_only': 1}
    assert [x['cell'] for x in report['changed_cells']] == ['Model!G5', 'Model!B3']
    assert report['changed_cell_count'] == 3
    assert report['changed_cell_samples_truncated'] is True
    assert all(x['change_origin'] == 'not_attributed' for x in report['changed_cells'])
    assert before == (digest(source), digest(candidate))


@pytest.mark.parametrize('remove', [False, True])
def test_data_table_binding_change_or_deletion_is_not_hidden_as_calculation(tmp_path, remove):
    source, candidate = workbook_pair(tmp_path)
    book = load_workbook(candidate)
    if remove:
        book.active['B2'] = 0
    else:
        book.active['B2'].value.r1 = 'F1'
    book.active['B3'] = 99
    book.save(candidate)
    book.close()
    report = _bounded_workbook_diff(source, candidate)
    assert report['change_kind_counts']['calculation_output'] == 0
    assert report['change_kind_counts']['formula'] == 1
    assert report['formula_change_count'] == 1
    assert {x['cell'] for x in report['changed_cells']} == {'Model!B2', 'Model!B3'}


def test_calculation_output_is_not_proof_of_scope_violation_but_formula_write_is(tmp_path):
    source, candidate = workbook_pair(tmp_path)
    book = load_workbook(candidate)
    book.active['B3'] = 99
    book.active['G5'] = '=A1+2'
    book.save(candidate)
    book.close()
    report = _bounded_workbook_diff(source, candidate)
    observation = {'artifacts': [{'kind': 'workbook', 'workbook_diff': report}]}
    declared = _observe_declared_effect(observation,
        declared_targets=[{'sheet': 'Model', 'range': 'A1', 'min_col': 1, 'min_row': 1,
                           'max_col': 1, 'max_row': 1, 'change_mode': 'replace'}],
        harness_hints=[], declaration_complete=True, grounding_issues=[])
    assert declared['status'] == 'mismatch'
    assert declared['observed_change_count'] == 2
    assert [x['cell'] for x in declared['mismatches']] == ['Model!G5']


def test_public_receipt_never_calls_sampled_changed_ranges_complete():
    receipt = _public_candidate_receipt({
        'accepted': True, 'candidate_id': 'candidate_1', 'execution': {'ok': True, 'returncode': 0},
        'artifacts': [{'kind': 'workbook', 'name': 'output.xlsx', 'readable': True,
            'workbook_diff': {'changed_cell_count': 100, 'changed_cell_samples_truncated': True,
                'changed_cells': [{'cell': 'Model!A1', 'before': 0, 'after': 1,
                    'value_changed': True, 'change_kind': 'value', 'change_origin': 'not_attributed'}]}}]})
    diff = receipt['artifacts'][0]['workbook_diff']
    assert diff['changed_ranges_complete'] is False
    assert diff['changed_cells'][0]['change_kind'] == 'value'


def test_full_change_topology_is_not_limited_by_changed_cell_samples(tmp_path):
    source, candidate = tmp_path / 'input.xlsx', tmp_path / 'output.xlsx'
    book = Workbook()
    book.active.title = 'Model'
    book.save(source)
    for row in range(1, 141, 2):
        book.active.cell(row=row, column=1, value=row)
    book.save(candidate)
    book.close()

    report = _bounded_workbook_diff(source, candidate, max_changed_samples=2)
    assert report['changed_cell_count'] == 70
    assert report['changed_cell_samples_truncated'] is True
    assert report['changed_ranges_complete'] is True
    assert report['changed_range_count'] == 70
    assert report['changed_ranges'][-1]['range'] == 'A139'
    assert all(item['range'] != 'A1:A139' for item in report['changed_ranges'])

    receipt = _public_candidate_receipt({
        'accepted': True, 'candidate_id': 'candidate_1',
        'execution': {'ok': True, 'returncode': 0},
        'artifacts': [{'kind': 'workbook', 'name': 'output.xlsx', 'readable': True,
            'workbook_diff': report}],
    })
    public_diff = receipt['artifacts'][0]['workbook_diff']
    assert public_diff['changed_ranges'] == report['changed_ranges']
    assert public_diff['changed_ranges_complete'] is True
    assert public_diff['changed_cells_truncated'] is True


def test_hybrid_receipt_does_not_call_native_events_complete_script_history():
    receipt = _public_candidate_receipt({
        'accepted': True, 'candidate_id': 'candidate_1', 'execution': {'ok': True, 'returncode': 0},
        'artifacts': [{'kind': 'workbook', 'name': 'output.xlsx', 'readable': True,
            'workbook_operations': {'operations': [{'operation': 'write', 'range': 'A1'}],
                                   'finalization': {'status': 'draft_revised'}}}]})
    artifact = receipt['artifacts'][0]
    assert artifact['operation_events_complete'] is False
    assert artifact['operation_events_scope'] == 'native_session_history_not_all_script_edits'


def test_whole_small_sheet_view_still_reaches_model_with_formulas_and_styled_blanks(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = 'Forecast '
    sheet['A1'] = 'Period'
    sheet['E15'] = '=SUM(B2:B14)'
    sheet['F15'].fill = PatternFill('solid', fgColor='FFFF00')
    path = tmp_path / 'input.xlsx'
    book.save(path)
    book.close()
    server = build_processing_mcp_server(tmp_path)
    call = server['instance']._request_handlers['tools/call'].handler
    result = asyncio.run(call(None, CallToolRequestParams(name='inspect_table',
        arguments={'requests':[{'kind':'sheet','path': 'input.xlsx', 'sheet': 'Forecast ', 'fields':['value','formula','format','style']}]})))
    assert not result.is_error
    view = json.loads(result.content[0].text)['observations'][0]['results'][0]
    assert view['returned_range'] == 'A1:F15'
    assert view['window']['truncated'] is False
    assert view['preview'][14][4] == '=SUM(B2:B14)'
    assert view['preview'][14][5] is None
    styled_blank = next(fact for fact in view['cell_facts'] if fact['cell'] == 'F15')
    assert styled_blank['value'] is None and styled_blank['style_id'] != 0
    assert view['style_catalog']


def test_data_table_anchor_is_structured_fact_not_python_address_or_constant(tmp_path):
    source, _ = workbook_pair(tmp_path)
    book = load_workbook(source)
    cell = book.active['B2']
    fact = _basic_openpyxl_fact(cell)
    metadata = {'kind': 'data_table_formula', 'attributes': dict(cell.value)}
    assert fact['value'] == json_safe(cell.value) == metadata
    assert fact['formula'] is None  # No fabricated scalar formula text.
    assert fact['formula_metadata'] == metadata
    assert fact['storage']['type'] == 'formula'
    assert fact['calculation_status'] == 'formula_cache_unavailable'
    assert 'calculated_value' not in fact
    cached = _basic_openpyxl_fact(cell, cache_present=True, cached_value=0,
                                  cache_value_present=True, cache_data_type='n')
    assert cached['calculated_value'] == 0
    assert cached['calculation_status'] != 'constant'
    public = SheetRole('source', 'model', True, 'test')
    masked = SheetRole('answer_like', 'answer', False, 'test')
    assert _visible_cell_value(cell.value, None, public) == metadata
    assert _visible_cell_value(cell.value, None, masked) == {'kind': 'value_masked'}
    masked_fact = _openpyxl_cell_fact(cell, masked)
    assert 'formula_metadata' not in masked_fact
    assert 'storage' not in masked_fact
    book.close()
    server = build_processing_mcp_server(tmp_path)
    call = server['instance']._request_handlers['tools/call'].handler
    result = asyncio.run(call(None, CallToolRequestParams(name='inspect_table',
        arguments={'requests':[{'kind':'sheet','path': 'input.xlsx', 'sheet': 'Model'}]})))
    assert not result.is_error
    view = json.loads(result.content[0].text)['observations'][0]['results'][0]
    assert view['preview'][1][1] == metadata
    assert 'object at 0x' not in result.content[0].text


def test_scalar_and_array_formula_facts_keep_their_real_text():
    book = Workbook()
    for formula in ('=SUM(B1:B3)', ArrayFormula(ref='A1:A3', text='=B1:B3*2')):
        book.active['A1'] = formula
        fact = _basic_openpyxl_fact(book.active['A1'])
        expected = formula if isinstance(formula, str) else formula.text
        assert fact['formula'] == expected
        assert fact['value'] == expected
        assert fact['storage']['type'] == 'formula'
        assert 'formula_metadata' not in fact
    book.close()
