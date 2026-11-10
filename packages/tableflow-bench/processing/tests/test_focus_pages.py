"""Optional observation size never gates calculation; immutable cursor pages."""
import json
from pathlib import Path
import shutil
import socket
from unittest.mock import Mock

import pytest
from openpyxl import Workbook, load_workbook

from tableflow.processing import ProcessingTask
from tableflow.processing.runtime.swe_workspace import WorkspaceOwner, digest
from tableflow.processing.runtime.focus_observation import page_regions
from tableflow.processing.runtime import excel_recalculation
from tableflow.processing.runtime.workbook_contract import WorkbookProtocolError
from tableflow.processing.runtime.swe_workspace import WorkspaceRequestError


@pytest.fixture
def setup(tmp_path, monkeypatch):
    def deny(*a, **k):raise AssertionError('No network in offline focus tests')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    source=tmp_path/'book.xlsx';book=Workbook();sheet=book.active;sheet.title='S'
    for row in range(1,1101):sheet.cell(row,1,row)
    sheet['B1']=False;sheet['B2']=0;sheet['B3']='=1+1';sheet['B4']=''
    book.save(source);book.close()
    task=ProcessingTask('Inspect saved results.', [source],tmp_path/'delivered')
    obj=WorkspaceOwner(task,tmp_path/'owner',native_enabled=False);obj.native_available=True
    calls=[]
    def calculate(paths, **kwargs):
        calls.append(list(paths));return {'status':'available','processed':1,'items':[]}
    monkeypatch.setattr(excel_recalculation,'recalculate_workbook_copies',calculate)
    yield obj,calls,source,task
    obj.close()


def execute(obj, cells):
    return obj.native(next(iter(obj.inputs)), 'output/result.xlsx',
                      [{'method':'calculate','arguments':{'focus_cells':cells}}],timeout_seconds=60)


def test_ninety_cells_and_readback_are_not_rejected(setup):
    obj,calls,source,_=setup;before=digest(source)
    result=obj.native(next(iter(obj.inputs)),'output/result.xlsx',
        [{'method':'calculate','arguments':{'focus_cells':['S!A1:C30']}}],
        readback=[{'path':'output/result.xlsx','sheet':'S','address':'A1:C30'}],timeout_seconds=60)
    assert result['status']=='ok' and len(calls)==1
    focus=result['checks']['focus'];assert focus['complete'] is True
    assert focus['regions'][0]['address']=='A1:C30'
    assert focus['regions'][0]['values'][0]==[1,False,None]
    assert focus['regions'][0]['values'][1]==[2,0,None]
    assert focus['regions'][0]['values'][2][1]=={'unavailable':'formula_cache'}
    assert result['readback'][0]['status']=='available' and digest(source)==before


def test_complete_pages_are_immutable_and_do_not_recalculate(setup):
    obj,calls,_,_=setup;first=execute(obj,['S!A1:A1100'])['checks']['focus']
    assert first['complete'] is False and first['returned_cell_occurrences']==512
    assert first['regions'][0]['values'][0]==[1]
    cursor=first['next_cursor'];saved=obj.root/'output/result.xlsx'
    wb=load_workbook(saved);wb['S']['A513']=99999;wb.save(saved);wb.close()
    second=obj.observe(cursor=cursor);assert second['regions'][0]['values'][0]==[513]
    assert second==obj.observe(cursor=cursor)
    third=obj.observe(cursor=second['next_cursor']);assert third['complete'] is True
    assert third['regions'][0]['values'][-1]==[1100]
    assert sum(x['returned_cell_occurrences'] for x in [first,second,third])==1100
    assert len(calls)==1


def test_full_excel_rectangle_has_bounded_first_page(setup):
    obj,calls,_,_=setup;result=execute(obj,['S!A1:XFD1048576'])
    assert result['status']=='ok' and len(calls)==1
    focus=result['checks']['focus'];assert focus['complete'] is False
    assert focus['returned_cell_occurrences']==512
    assert len(json.dumps(focus))<18000


@pytest.mark.parametrize('cells',[['bad'],['S!A0'],['S!A1:B0'],['S!XFE1'],[42],'S!A1'])
def test_invalid_focus_still_rejects_before_side_effects(setup,cells):
    obj,calls,_,_=setup
    with pytest.raises((WorkbookProtocolError,WorkspaceRequestError)):execute(obj,cells)
    assert not calls and not (obj.root/'output/result.xlsx').exists()


def test_large_or_duplicate_selector_list_is_not_an_engine_limit(setup):
    obj,calls,_,_=setup
    result=execute(obj,['S!A1']*40+['S!A2:A40'])
    assert result['status']=='ok' and len(calls)==1
    assert result['checks']['focus']['complete'] is True


def test_snapshot_corruption_is_unknown_not_a_recalculation(setup):
    obj,calls,_,_=setup;focus=execute(obj,['S!A1:A1100'])['checks']['focus']
    data=next(p for k,p in obj._logs.items() if k.startswith('focusdata_'));data.write_bytes(b'changed')
    assert obj.observe(cursor=focus['next_cursor'])['reason']=='focus_snapshot_changed'
    assert len(calls)==1


def test_focus_pages_survive_native_workspace_checkpoint(setup,tmp_path):
    obj,calls,_,task=setup;focus=execute(obj,['S!A1:A1100'])['checks']['focus']
    obj.save_recovery_state()
    other=WorkspaceOwner(task,tmp_path/'restored',native_enabled=False)
    try:
        other.restore_recovery_state(obj.run_dir)
        assert other.observe(cursor=focus['next_cursor'])['regions'][0]['values'][0]==[513]
        assert len(calls)==1
    finally:other.close()


def test_observation_storage_failure_does_not_discard_calculation(setup,monkeypatch):
    obj,calls,_,_=setup
    monkeypatch.setattr(obj,'_focus_snapshot',Mock(side_effect=OSError('disk unavailable')))
    result=execute(obj,['S!A1:A1100'])
    assert result['status']=='ok' and (obj.root/'output/result.xlsx').is_file()
    assert result['checks']['focus']['status']=='unavailable' and len(calls)==1


def test_page_geometry_preserves_requested_occurrences():
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    regions=[{'sheet':'S','address':'B4:H100'},{'sheet':'S','address':'C5:D7'}]
    expected=[(r,c) for a,b,c2,d in [WorkspaceOwner._readback_bounds(x['address']) for x in regions]
              for r in range(b,d+1) for c in range(a,c2+1)]
    actual=[];offset=0
    while True:
        page,next_offset,_=page_regions(regions,offset,WorkspaceOwner._readback_bounds,max_cells=19,max_regions=2)
        for x in page:
            a,b,c2,d=WorkspaceOwner._readback_bounds(x['address'])
            actual.extend((r,c) for r in range(b,d+1) for c in range(a,c2+1))
        if next_offset is None:break
        offset=next_offset
    assert actual==expected
