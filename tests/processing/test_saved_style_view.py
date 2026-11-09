import copy
import json
import random
import socket
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Color, Font, PatternFill, Protection, Side
from openpyxl.utils import get_column_letter

from tableflow.processing import ProcessingTask
from tableflow.processing.runtime.swe_workspace import WorkspaceOwner, WorkspaceRequestError, digest
from tableflow.processing.runtime.style_observation import read_saved_styles, project, expand, _properties


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*args,**kwargs):raise AssertionError('No network in saved-style tests')
    monkeypatch.setattr(socket.socket,'connect',deny)
    monkeypatch.setattr(socket.socket,'connect_ex',deny)


def make_book(path):
    book=Workbook(); sheet=book.active; sheet.title="Bob's ! sheet"
    for row in range(1,31):
        for column in range(1,13):
            cell=sheet.cell(row,column)
            cell.font=Font(name='Calibri',size=10,bold=False,color=Color(theme=1,tint=.25))
            cell.number_format='0.00%'
            cell.alignment=Alignment(wrap_text=False,indent=0,textRotation=0)
            cell.protection=Protection(locked=False,hidden=False)
    sheet['D13'].font=Font(name='different',size=12,bold=True,color='FFFF0000')
    sheet['D13'].fill=PatternFill('solid',fgColor='FFFFFF00')
    sheet['D13'].border=Border(bottom=Side(style='thin',color=Color(indexed=3)))
    sheet['A1']=0;sheet['A2']=False;sheet['A3']='=literal';sheet['A3'].data_type='s';sheet['A4']='=1+1'
    sheet.row_dimensions[7].height=24;sheet.row_dimensions[7].hidden=True
    sheet.column_dimensions['F'].width=22;sheet.column_dimensions['F'].font=Font(bold=True)
    sheet.merge_cells('G20:H20');book.save(path);book.close()


def unpack(owner,value):
    return json.loads(owner._logs[value['handle']].read_text(encoding='utf8')) if value.get('handle') else value


def test_typed_styles_are_exact_and_compact(tmp_path):
    path=tmp_path/'input.xlsx';make_book(path);before=digest(path)
    raw=read_saved_styles(path,"Bob's ! sheet",'A1:L30');compact=project(raw)
    assert expand(compact)==raw and digest(path)==before
    assert len(json.dumps(compact))<len(json.dumps(raw))
    book=load_workbook(path);sheet=book.active
    for r,row in enumerate(raw['style_ids'],1):
        for c,index in enumerate(row,1):
            cell=sheet.cell(r,c);fact=raw['styles'][str(index)]
            assert fact['font']==_properties(copy.copy(cell.font))
            assert fact['fill']==_properties(copy.copy(cell.fill))
            assert fact['border']==_properties(copy.copy(cell.border))
            assert fact['alignment']==_properties(copy.copy(cell.alignment))
            assert fact['protection']==_properties(copy.copy(cell.protection))
            assert fact['number_format']==cell.number_format
    assert raw['styles'][str(sheet['A1'].style_id)]['font']['color']=={'type':'theme','value':1,'tint':.25}
    assert raw['row_defaults'] and raw['column_defaults']
    assert 'Values must be of type' not in json.dumps(raw)
    book.close()


def test_public_style_view_preserves_content_and_literal_paths(tmp_path):
    path=tmp_path/'input.xlsx';make_book(path);book=load_workbook(path)
    literal=str(tmp_path/'run/workspace/input/literal.ttf');book.active['D13'].font=Font(name=literal);book.save(path);book.close()
    before=digest(path)
    owner=WorkspaceOwner(ProcessingTask('Inspect.',[path],tmp_path/'deliver'),tmp_path/'run',native_enabled=False)
    try:
        name=next(iter(owner.inputs));content_before=unpack(owner,owner.view_xlsx(name,sheet="Bob's ! sheet",address='A1:D4'))
        public=unpack(owner,owner.view_xlsx(name,sheet="Bob's ! sheet",address='A1:L30',mode='styles'))
        assert any(fact['font']['name']==literal for fact in expand(public)['styles'].values())
        assert 'native' not in public and public['read_only'] and not public['submitted']
        assert public['address']=='A1:L30' and public['complete']
        assert unpack(owner,owner.view_xlsx(name,sheet="Bob's ! sheet",address='A1:D4'))==content_before
        assert digest(path)==before
        values=content_before['values'];assert values[0][0]==0 and values[1][0] is False
        with pytest.raises(WorkspaceRequestError):owner.view_xlsx(name,mode='styles',formulas=False)
    finally:owner.close()


def test_large_style_rectangle_has_disjoint_continuation_ranges(tmp_path):
    path=tmp_path/'input.xlsx';make_book(path)
    owner=WorkspaceOwner(ProcessingTask('Inspect.',[path],tmp_path/'deliver'),tmp_path/'run',native_enabled=False)
    try:
        result=unpack(owner,owner.view_xlsx(next(iter(owner.inputs)),sheet="Bob's ! sheet",address='C5:AZ120',mode='styles'))
        assert result['address']=='C5:V54' and not result['complete']
        assert result['remaining_ranges']==['W5:AZ54','C55:AZ120']
    finally:owner.close()


def test_style_region_random_roundtrips_and_rejects_overlap():
    rng=random.Random(20261109)
    for _ in range(200):
        rows=rng.randint(1,50);columns=rng.randint(1,20)
        raw={'encoding':'cell_styles_v1','sheet':'S','address':f'A1:{get_column_letter(columns)}{rows}',
             'styles':{str(n):{'number_format':'0','locked':False} for n in range(3)},
             'style_ids':[[rng.randrange(3) if rng.random()<.1 else 0 for c in range(columns)] for r in range(rows)]}
        original=copy.deepcopy(raw);result=project(raw)
        assert expand(result)==original==raw
        assert len(json.dumps(result,ensure_ascii=False,separators=(',',':'))) <= len(json.dumps(raw,ensure_ascii=False,separators=(',',':')))
    raw={'encoding':'cell_styles_v1','sheet':'S','address':'A1:T50','styles':{'0':{}},'style_ids':[[0]*20 for _ in range(50)]}
    grouped=project(raw);assert grouped['encoding']=='style_regions_v1'
    for change in ('overlap','missing','outside','undefined','rule'):
        bad=copy.deepcopy(grouped)
        if change=='overlap':bad['regions']['0'].append('A1')
        elif change=='missing':bad['regions']['0']=[]
        elif change=='outside':bad['regions']['0']=['A1:U50']
        elif change=='undefined':bad['regions']['1']=bad['regions'].pop('0')
        else:bad['rule']='Fill these cells'
        with pytest.raises(ValueError):expand(bad)


def test_component_dictionary_gradient_and_metadata_roundtrip(tmp_path):
    from openpyxl.styles import GradientFill
    path=tmp_path/'input.xlsx';make_book(path);book=load_workbook(path)
    book.active['B8'].fill=GradientFill(stop=('FFFF0000','FF0000FF'))
    book.active['C9'].font=Font(color=Color(auto=True),bold=False,size=0)
    book.active['C9'].number_format='[Red]0.000;[Blue](0.000)'
    book.save(path);book.close()
    raw=read_saved_styles(path,"Bob's ! sheet",'A1:L30');compressed=project(raw)
    assert 'components' in compressed
    assert expand(compressed)==raw
    broken=copy.deepcopy(compressed)
    key=next(k for k,v in broken['styles'].items() if 'font' in v)
    broken['styles'][key]['font']=True
    with pytest.raises(ValueError):expand(broken)


def test_shared_coalescer_keeps_existing_query_surface():
    from tableflow.processing.tools.processing_tools import _coalesced_style_runs
    cells=[{'cell':f'{column}{row}','style_id':1,'content_kind':'blank'}
           for row in range(10,13) for column in 'DEF']
    cells.append({'cell':'G12','content_kind':'number'})
    assert _coalesced_style_runs(cells)==[
        {'range':'D10:F12','style_id':1,'content_kind':'blank'},
        {'range':'G12','content_kind':'number'}]


def test_missing_or_invalid_saved_styles_are_not_guessed(tmp_path):
    import zipfile
    path=tmp_path/'plain.xlsx';book=Workbook();book.active['A1']=1;book.save(path);book.close()
    missing=tmp_path/'missing.xlsx'
    with zipfile.ZipFile(path) as source,zipfile.ZipFile(missing,'w') as target:
        for entry in source.infolist():
            if entry.filename!='xl/styles.xml':target.writestr(entry,source.read(entry.filename))
    fact=read_saved_styles(missing,'Sheet','A1:B2')
    assert fact['styles']['0']['status']=='not_stored'
    broken=copy.deepcopy(fact);broken['style_ids'][0][0]=999
    with pytest.raises(ValueError):project(broken)
    with pytest.raises(ValueError):expand(broken)
