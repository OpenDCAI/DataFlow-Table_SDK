"""Offline invariants; no model, Excel, or source-workbook mutation."""
import copy
import json
import random
import socket

import pytest
from openpyxl.formula.translate import Translator
from openpyxl.utils.cell import get_column_letter

from tableflow.processing.runtime.formula_observation import ENCODING, RULE, byte_size, expand, project, supported_formula


def test_public_formula_view_is_reversible_and_values_view_unchanged(tmp_path):
    import hashlib
    from openpyxl import Workbook
    from tableflow.processing import ProcessingTask
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    source=tmp_path/'book.xlsx';book=Workbook();sheet=book.active;sheet.title='Model'
    literal=str(tmp_path/'compact/workspace/input/literal.txt')
    for r in range(1,11):
        sheet.cell(r,1,literal if r==1 else 'Revenue '+str(r))
        anchor=f'=IFERROR(SUM(C$20:C$25)*$B{r}/(1+$B$15),0)'
        for c in range(3,18):sheet.cell(r,c,Translator(anchor,origin=f'C{r}').translate_formula(f'{get_column_letter(c)}{r}'))
    sheet['B1']=False;sheet['B2']=0;sheet['B3']='=literal';sheet['B3'].data_type='s'
    book.save(source);book.close();before=hashlib.sha256(source.read_bytes()).hexdigest()
    task=ProcessingTask('Read the input.',[source],tmp_path/'delivery')
    owners=[WorkspaceOwner(task,tmp_path/name,native_enabled=False,formula_patterns=flag)
            for name,flag in [('plain',False),('compact',True)]]
    try:
        raw,compact=[o.view_xlsx(next(iter(o.inputs)),sheet='Model',address='A1:Q10') for o in owners]
        assert compact['encoding']==ENCODING and raw['encoding']=='worksheet_matrix_v1'
        assert expand(compact)==raw and byte_size(compact)<byte_size(raw)
        assert expand(owners[1].model_view(compact))==raw  # facts cannot become path aliases
        assert owners[1].model_view(compact)==compact
        plain_values,compact_values=[o.view_xlsx(next(iter(o.inputs)),sheet='Model',address='A1:D4',formulas=False) for o in owners]
        assert plain_values==compact_values and compact_values['encoding']=='worksheet_matrix_v1'
        assert compact_values['values'][0][:2]==[literal,False]
        assert compact_values['values'][1][1]==0
        assert compact_values['values'][2][1]=='=literal'
        assert hashlib.sha256(source.read_bytes()).hexdigest()==before
    finally:
        for owner in owners:owner.close()


def test_patterns_flag_is_bound_and_type_checked(monkeypatch,tmp_path):
    from tableflow.processing import ProcessingClaudeSDKConfig,ProcessingTask
    from tableflow.processing.agents import swe_controller
    from dataclasses import replace
    monkeypatch.setenv('DF_PROCESSING_FORMULA_PATTERNS','0')
    config=ProcessingClaudeSDKConfig();assert config.swe_formula_patterns is False
    task=ProcessingTask('Read.',[],tmp_path/'delivery')
    assert swe_controller.continuation_binding(task,config)!=swe_controller.continuation_binding(task,replace(config,swe_formula_patterns=True))
    with pytest.raises(ValueError,match='swe_formula_patterns'):
        swe_controller.preflight(replace(config,swe_formula_patterns='yes'))




@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('network forbidden in offline acceptance')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket.socket, 'connect_ex', denied)


def fixture(rows=10, cols=16, start_row=8, start_col=2):
    values, formulas, styles = [], set(), {}
    for r in range(start_row, start_row+rows):
        row = [f'现金流 {r}']
        anchor = f'{get_column_letter(start_col+1)}{r}'
        f = f'=IFERROR(SUM({get_column_letter(start_col+1)}$2:{get_column_letter(start_col+1)}$5)*$A{r}/(1+$B$1),0)'
        for c in range(start_col+1, start_col+cols):
            coord = f'{get_column_letter(c)}{r}'
            row.append(Translator(f, origin=anchor).translate_formula(coord))
            formulas.add(coord)
            styles[coord] = 4
        values.append(row)
    result = {'status': 'available', 'encoding': 'worksheet_matrix_v1',
              'source': 'input/model.xlsx', 'sheet': '财务模型',
              'address': f'{get_column_letter(start_col)}{start_row}:{get_column_letter(start_col+cols-1)}{start_row+rows-1}',
              'requested_address': 'B8:Q100', 'view': 'formulas',
              'value_source': 'saved_formula_text', 'date_system': 1904,
              'workbook_version': 'workbook_v12',
              'axes': {'rows': list(range(start_row, start_row+rows)),
                       'columns': [get_column_letter(c) for c in range(start_col, start_col+cols)]},
              'values': values, 'complete': False, 'remaining_ranges': ['B18:Q100'],
              'read_only': True, 'warning': 'saved caches may be missing'}
    return result, formulas, styles


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def test_exact_reconstruction_and_replaces_instead_of_appending():
    payload, cells, styles = fixture()
    before = canonical(payload)
    result = project(payload, formula_cells=cells, style_ids=styles)
    assert result.reason == 'compressed'
    assert 'values' not in result.payload
    assert canonical(expand(result.payload)) == before == canonical(payload)
    assert byte_size(result.payload) <= .9*byte_size(payload)
    for key in ('warning', 'value_source', 'date_system', 'remaining_ranges', 'axes', 'workbook_version'):
        assert result.payload[key] == payload[key]


@pytest.mark.parametrize('replacement', [None, '=SUM(F$2:F$5)*$A8/(1+$B$1)', '=1/0'])
def test_exceptions_remain_explicit_and_never_filled(replacement):
    payload, cells, styles = fixture()
    payload['values'][0][5] = replacement  # G8
    if replacement is None:
        cells.remove('G8')
    result = project(payload, formula_cells=cells, style_ids=styles)
    assert result.reason == 'compressed'
    assert any(part.get('other_cells', {}).get('G8', 'absent') == replacement
               for part in result.payload['rows'][0] if isinstance(part, dict))
    assert canonical(expand(result.payload)) == canonical(payload)
    assert 'not errors' in result.payload['rule']


@pytest.mark.parametrize('replacement', [0, False, '', '2026', '合计', '=C1+1'])
def test_literals_and_text_equal_formula_are_boundaries(replacement):
    payload, cells, styles = fixture()
    payload['values'][0][5] = replacement
    cells.remove('G8')  # literal text beginning '=' is not a formula
    result = project(payload, formula_cells=cells, style_ids=styles)
    assert canonical(expand(result.payload)) == canonical(payload)
    row = result.payload.get('rows', payload['values'])[0]
    assert any(type(v) is type(replacement) and v == replacement for v in row)


@pytest.mark.parametrize('formula', [
    '=SUM(Table1[Amount])', "='[old.xlsx]Data'!C1", '=Sheet1:Sheet3!A1',
    '=A1#', '=@A1', '={1,2}', '=Revenue*TaxRate', '=SUM(A:A)', '=SUM(1:1)',
    '=INDIRECT("A1")', '=OFFSET(A1,0,1)', '=_xlfn.XLOOKUP(A1,B1:B5,C1:C5)',
    '=SHARED_FORMULA[3]', '=SUM("unclosed)', '=C0', '=1  +  2', '=ZZZ1', '=A1048577',
])
def test_unsupported_syntax_is_not_compressed(formula):
    assert not supported_formula(formula, 'C8')
    payload, cells, styles = fixture()
    payload['values'][0][5] = formula
    result = project(payload, formula_cells=cells, style_ids=styles)
    assert canonical(expand(result.payload)) == canonical(payload)
    assert formula in result.payload.get('rows', payload['values'])[0]


@pytest.mark.parametrize('formula', [
    '=SUM(C1:C7)', '=$C$1+C$2+$C3+C4', "='O''Brien 预算'!C1*0.1",
    '=IF(C1=0,"空白",C1)', '=SUM(Data!C1:Q1)',
])
def test_supported_references_and_text_preserved(formula):
    assert supported_formula(formula, 'C8')


def test_style_boundary_and_unproven_blank_are_not_bridged():
    payload, cells, styles = fixture()
    styles['G8'] = 9
    result = project(payload, formula_cells=cells, style_ids=styles)
    assert payload['values'][0][5] in result.payload['rows'][0]
    payload['values'][0][5] = None
    cells.remove('G8')
    result = project(payload, formula_cells=cells)
    assert None in result.payload['rows'][0]
    assert canonical(expand(result.payload)) == canonical(payload)


def test_small_or_irregular_matrix_has_zero_added_overhead():
    payload, cells, styles = fixture(rows=1, cols=3)
    result = project(payload, formula_cells=cells, style_ids=styles)
    assert result.payload == payload
    assert 'rule' not in result.payload
    assert byte_size(result.payload) == byte_size(payload)


@pytest.mark.parametrize('change', ['saved_values', 'shape', 'axes', 'dict', 'oversized', 'collision'])
def test_ineligible_reads_remain_untouched(change):
    payload, cells, styles = fixture()
    if change == 'saved_values': payload['view'] = 'saved_values'
    elif change == 'shape': payload['values'][0].pop()
    elif change == 'axes': payload['axes']['columns'][0] = 'Z'
    elif change == 'dict': payload['values'][0][2] = {'kind': 'data_table_formula'}
    elif change == 'oversized': payload['address'] = 'B8:AZ17'
    elif change == 'collision': payload['rows'] = []
    assert project(payload, formula_cells=cells, style_ids=styles).payload == payload


def test_optional_token_gate_can_reject_smaller_bytes():
    payload, cells, styles = fixture()
    result = project(payload, formula_cells=cells, style_ids=styles,
                     token_count=lambda text: 100000 if ENCODING in text else 100)
    assert result.reason == 'token_gate' and result.payload == payload


@pytest.mark.parametrize('corruption', ['overlap', 'off_row', 'override', 'rule', 'short_row'])
def test_decoder_rejects_corrupt_representation(corruption):
    payload, cells, styles = fixture()
    result = project(payload, formula_cells=cells, style_ids=styles).payload
    span = next(p for p in result['rows'][0] if isinstance(p, dict))
    if corruption == 'overlap': span['range'] = 'B8:Q8'
    elif corruption == 'off_row': span['range'] = 'C9:Q9'
    elif corruption == 'override': span['other_cells'] = {'Z99': None}
    elif corruption == 'rule': result['rule'] = 'fill all blanks'
    elif corruption == 'short_row': result['rows'][0].pop()
    with pytest.raises(ValueError): expand(result)


def test_randomized_types_coordinates_patterns_and_exceptions():
    rng = random.Random(20261106)
    for _ in range(256):
        payload, cells, styles = fixture(rows=rng.randint(1, 12), cols=rng.randint(4, 20),
                                         start_row=rng.randint(8, 300), start_col=rng.randint(2, 30))
        for ri, row in enumerate(payload['values']):
            for ci in range(1, len(row)):
                if rng.random() < .15:
                    coord = f"{payload['axes']['columns'][ci]}{payload['axes']['rows'][ri]}"
                    row[ci] = rng.choice([None, 0, False, '', '=1', '说明', -0.0])
                    if row[ci] != '=1': cells.remove(coord)
        before = canonical(payload)
        result = project(payload, formula_cells=cells, style_ids=styles)
        assert canonical(expand(result.payload)) == before == canonical(payload)
        assert byte_size(result.payload) <= byte_size(payload)
