"""Storage typing, not a leading equals sign, defines an Excel formula."""
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.formula import ArrayFormula

from tableflow.processing.runtime.workbook_evidence_store import _basic_openpyxl_fact, _openpyxl_formula_text
from tableflow.processing.tools.processing_tools import build_processing_mcp_server
from test_unified_tool_surface import invoke


@pytest.mark.parametrize('text', ['=E18', '=SUM(B1:B2)', '=not a formula', '=1+2'])
def test_literal_and_real_formula_have_distinct_storage_facts(tmp_path, text):
    path = tmp_path/'input.xlsx'
    book = Workbook()
    s = book.active
    s.title = 'Model'
    s['A1'] = text
    s['A1'].data_type = 's'
    s['B1'] = '=1+2'
    book.save(path)
    book.close()
    book = load_workbook(path)
    literal = _basic_openpyxl_fact(book['Model']['A1'])
    assert literal['formula'] is None
    assert literal['value'] == text
    assert literal['data_type'] == 's'
    assert literal['storage']['type'] != 'formula'
    assert _basic_openpyxl_fact(book['Model']['B1'])['formula'] == '=1+2'
    book.close()
    server = build_processing_mcp_server(tmp_path, tool_surface='unified')
    for query in [
        {'kind':'cells','sheet':'Model','cells':['A1','B1'],'fields':['value','formula']},
        {'kind':'ranges','sheet':'Model','ranges':['A1:B1'],'fields':['value','formula']},
        {'kind':'sheet','sheet':'Model','fields':['value','formula']},
    ]:
        payload = invoke(server,'inspect_table',path='input.xlsx',requests=query)
        def facts(value):
            if isinstance(value,dict):
                if value.get('cell') == 'A1':
                    yield value
                for child in value.values():
                    yield from facts(child)
            elif isinstance(value,list):
                for child in value:
                    yield from facts(child)
        found = list(facts(payload))
        assert found, payload
        assert all(f.get('formula') is None for f in found), found
        assert all(f.get('content_kind') not in {'same_sheet_formula','cross_sheet_formula'} for f in found)


def test_array_formula_identity_is_preserved():
    book = Workbook()
    cell = book.active['A1']
    cell.value = ArrayFormula(ref='A1:A2',text='=B1:B2*2')
    assert cell.data_type == 'f'
    assert _openpyxl_formula_text(cell) == '=B1:B2*2'
    book.close()
