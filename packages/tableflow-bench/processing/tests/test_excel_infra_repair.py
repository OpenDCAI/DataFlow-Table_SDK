"""No provider calls or real Excel: copy recovery must not replay mutations."""
import hashlib
import copy
import json
import sys
import zipfile
from types import SimpleNamespace, ModuleType
from pathlib import Path

import pytest

from tableflow.processing.runtime import excel_recalculation as xl
from tableflow.processing.runtime.ooxml_preflight import stage_public_input


@pytest.fixture(autouse=True)
def fixed_stall_policy(monkeypatch):
    monkeypatch.setenv('TABLEFLOW_EXCEL_PENDING_STALL_SECONDS', '30')


def package(path, *, linked=False, vml=False, prefix='r', comment=False):
    sheet=(f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
           f'xmlns:{prefix}="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
           '<sheetData><row r="1"><c r="A1"><f>1+1</f><v>2</v></c></row></sheetData>'
           f'<legacyDrawing {prefix}:id="missing-vml"/>' +
           ('<!-- <legacyDrawing r:id="not-a-node"/> -->' if comment else '') + '</worksheet>').encode()
    relationships=(b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'+
                   (b'<Relationship Id="missing-vml" Target="../drawings/real.vml"/>' if linked else b'')+b'</Relationships>')
    with zipfile.ZipFile(path,'w') as z:
        z.writestr('xl/worksheets/sheet1.xml',sheet)
        z.writestr('xl/worksheets/_rels/sheet1.xml.rels',relationships)
        z.writestr('xl/charts/chart1.xml',b'<chart/>')
        z.writestr('xl/styles.xml',b'<style/>')
        if vml:z.writestr('xl/drawings/real.vml',b'<vml/>')


@pytest.mark.parametrize('prefix',['r','rel'])
def test_stage_removes_only_proven_orphan_preserving_original(tmp_path,prefix):
    source=tmp_path/'input.xlsx';target=tmp_path/'copy.xlsx';package(source,prefix=prefix)
    before=hashlib.sha256(source.read_bytes()).hexdigest()
    result=stage_public_input(source,target)
    assert result['unbound_legacy_drawing_repairs']=={'xl/worksheets/sheet1.xml':['missing-vml']}
    assert hashlib.sha256(source.read_bytes()).hexdigest()==before
    with zipfile.ZipFile(source) as a,zipfile.ZipFile(target) as b:
        assert a.namelist()==b.namelist()
        assert [n for n in a.namelist() if a.read(n)!=b.read(n)]==['xl/worksheets/sheet1.xml']
        assert b'<f>1+1</f><v>2</v>' in b.read('xl/worksheets/sheet1.xml')
    assert not stage_public_input(target,tmp_path/'again.xlsx')['unbound_legacy_drawing_repairs']


@pytest.mark.parametrize('kwargs',[{'linked':True},{'vml':True},{'comment':True}])
def test_real_or_ambiguous_vml_never_removed(tmp_path,kwargs):
    source=tmp_path/'input.xlsx';target=tmp_path/'copy.xlsx';package(source,**kwargs)
    assert not stage_public_input(source,target)['unbound_legacy_drawing_repairs']
    assert source.read_bytes()==target.read_bytes()


def test_input_preflight_refuses_source_overwrite(tmp_path):
    source=tmp_path/'input.xlsx';package(source)
    before=source.read_bytes()
    with pytest.raises(ValueError,match='overwrite'):stage_public_input(source,source)
    assert source.read_bytes()==before


def test_signed_package_is_not_automatically_edited(tmp_path):
    source=tmp_path/'input.xlsx';target=tmp_path/'copy.xlsx';package(source)
    with zipfile.ZipFile(source,'a') as z:z.writestr('_xmlsignatures/sig1.xml',b'<signature/>')
    assert not stage_public_input(source,target)['unbound_legacy_drawing_repairs']
    assert source.read_bytes()==target.read_bytes()


def test_invalid_worksheet_root_is_not_guessed(tmp_path):
    source=tmp_path/'input.xlsx';target=tmp_path/'copy.xlsx'
    with zipfile.ZipFile(source,'w') as z:
        z.writestr('xl/worksheets/sheet1.xml',b'<other xmlns:s="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><s:legacyDrawing r:id="bad"/></other>')
    assert not stage_public_input(source,target)['unbound_legacy_drawing_repairs']
    assert source.read_bytes()==target.read_bytes()


@pytest.mark.parametrize('actual_part',[False,True])
def test_vml_content_type_requires_an_actual_part_not_only_stale_default(tmp_path,actual_part):
    source=tmp_path/'input.xlsx';target=tmp_path/'copy.xlsx';package(source)
    with zipfile.ZipFile(source,'a') as z:
        content=(b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                 b'<Default Extension="vml" ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/>')
        if actual_part:
            content+=b'<Override PartName="/xl/drawings/shape.xml" ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/>'
            z.writestr('xl/drawings/shape.xml',b'<vml/>')
        z.writestr('[Content_Types].xml',content+b'</Types>')
    result=stage_public_input(source,target)
    assert bool(result['unbound_legacy_drawing_repairs']) is not actual_part


def failed(path,kind='automatic_calculation_never_started',*,cleanup=True,elapsed=31):
    return {'ok':False,'items':[{'file':path.name,'ok':False,'recovery_kind':kind,
        'error':'original failure','elapsed_seconds':elapsed}],
        'cleanup':{'confirmed':cleanup},'queue_wait_seconds':0,'failures':[]}


@pytest.mark.parametrize('kind',['automatic_calculation_never_started','transient_excel_com','iteration_setter_refused'])
def test_copy_retry_restores_bytes_and_uses_clean_process_once(tmp_path,monkeypatch,kind):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original-copy');seen=[]
    def worker(paths,executable,**kw):
        seen.append(kw)
        if len(seen)==1:
            path.write_bytes(b'partial-save');return failed(path,kind)
        assert path.read_bytes()==b'original-copy'
        assert 'task_excel_host' not in kw
        assert kw['per_workbook_timeout_sec']==59
        assert kw['calculation_method']==('full_rebuild' if kind.startswith('automatic') else 'automatic')
        return {'ok':True,'items':[{'file':path.name,'ok':True,'saved':True}],
            'cleanup':{'confirmed':True},'queue_wait_seconds':2}
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([path],tmp_path/'EXCEL.EXE',per_workbook_timeout_sec=90,
        queue_timeout_sec=90,calculation_method='automatic',task_excel_host=tmp_path/'old-host')
    assert result['ok'] and len(seen)==2 and result['copy_recovery_events'][0]['retry_ok']


@pytest.mark.parametrize('kwargs',[{'kind':None},{'cleanup':False},{'elapsed':80}])
def test_unknown_failure_cleanup_or_exhausted_deadline_never_retried(tmp_path,monkeypatch,kwargs):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original');seen=[]
    def worker(*args,**kw):seen.append(kw);return failed(path,**kwargs)
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([path],tmp_path/'EXCEL.EXE',per_workbook_timeout_sec=90,
        queue_timeout_sec=90,calculation_method='automatic')
    assert len(seen)==1 and not result['ok']


def test_repeated_failure_is_bounded_and_preserved(tmp_path,monkeypatch):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original');seen=[]
    def worker(*args,**kw):seen.append(kw);return failed(path)
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([path],tmp_path/'EXCEL.EXE',per_workbook_timeout_sec=90,
        queue_timeout_sec=90,calculation_method='automatic')
    assert len(seen)==2 and not result['ok']
    assert result['copy_recovery_events'][0]['original_failure']['error']=='original failure'


def test_global_lease_failure_is_not_cleared_by_recovering_one_file(tmp_path,monkeypatch):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original');seen=[]
    def worker(*args,**kw):
        seen.append(kw);result=failed(path)
        result['failures']=[{'file':'','stage':'quit','error':'uncertain transaction release'}]
        return result
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([path],tmp_path/'EXCEL.EXE',per_workbook_timeout_sec=90,
        queue_timeout_sec=90,calculation_method='automatic')
    assert len(seen)==1 and not result['ok'] and result['failures'][0]['stage']=='quit'


def test_successful_files_not_recalculated_during_other_file_recovery(tmp_path,monkeypatch):
    good=tmp_path/'good.xlsx';bad=tmp_path/'bad.xlsx'
    good.write_bytes(b'good');bad.write_bytes(b'bad');seen=[]
    def worker(paths,*args,**kw):
        seen.append(list(paths))
        if len(seen)==1:
            result=failed(bad);result['items'].insert(0,{'file':good.name,'ok':True});return result
        assert paths==[bad]
        return {'ok':True,'items':[{'file':bad.name,'ok':True}],'cleanup':{'confirmed':True}}
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([good,bad],tmp_path/'EXCEL.EXE',per_workbook_timeout_sec=90,
        queue_timeout_sec=90,calculation_method='automatic')
    assert result['ok'] and len(seen)==2 and good.read_bytes()==b'good'


def test_noniterative_pending_is_failure_not_success(monkeypatch,tmp_path):
    clock=SimpleNamespace(now=0.)
    monkeypatch.setattr(xl.time,'monotonic',lambda:clock.now)
    monkeypatch.setattr(xl.time,'sleep',lambda seconds:setattr(clock,'now',clock.now+5))
    monkeypatch.setattr(xl,'_workbook_calculation_settings',lambda _: {'iteration_enabled':False})
    app=SimpleNamespace(Calculation=-4135,Iteration=False,MaxIterations=100,MaxChange=.001,CalculationState=2)
    with pytest.raises(xl.ExcelCalculationStalled):
        xl.calculate_open_workbook(app,None,tmp_path/'copy.xlsx',timeout_sec=600,
            retry_call=lambda fn,**kw:fn())
    assert 30<=clock.now<40


def test_genuinely_calculating_is_not_classified_as_pending_stall(monkeypatch,tmp_path):
    clock=SimpleNamespace(now=0.)
    monkeypatch.setattr(xl.time,'monotonic',lambda:clock.now)
    monkeypatch.setattr(xl.time,'sleep',lambda seconds:setattr(clock,'now',clock.now+5))
    monkeypatch.setattr(xl,'_workbook_calculation_settings',lambda _: {'iteration_enabled':False})
    app=SimpleNamespace(Calculation=-4135,Iteration=False,MaxIterations=100,MaxChange=.001,CalculationState=1)
    with pytest.raises(TimeoutError) as caught:
        xl.calculate_open_workbook(app,None,tmp_path/'copy.xlsx',timeout_sec=60,retry_call=lambda fn,**kw:fn())
    assert not isinstance(caught.value,xl.ExcelCalculationStalled) and clock.now>=60


def test_transient_codes_are_narrow_and_stage_specific():
    exc=RuntimeError('disconnected');exc.hresult=-2147417848
    assert xl._exception_recovery_kind(exc,'save')=='transient_excel_com'
    exc=RuntimeError('generic1004');exc.excepinfo=(0,'Excel','error',None,0,-2146827284)
    assert xl._exception_recovery_kind(exc,'open') is None
    assert xl._exception_recovery_kind(exc,'iteration')=='iteration_setter_refused'


def release_failure():
    return {'file':'', 'stage':'quit', 'error':'RPC disconnected during Quit',
            'recovery_kind':'transient_excel_com'}


@pytest.mark.parametrize('proof', [None, False])
def test_release_retry_requires_real_process_exit_not_only_cleanup(tmp_path, monkeypatch, proof):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original');calls=[]
    initial=failed(path, 'transient_excel_com')
    initial.update(failures=[release_failure()], owned_process_exit_confirmed=proof)
    def worker(*a, **kw):calls.append(kw);return copy.deepcopy(initial)
    monkeypatch.setattr(xl, '_run_recalculation_batch_worker', worker)
    result=xl._run_copy_batch_with_recovery([path], Path('EXCEL.EXE'),
        per_workbook_timeout_sec=90, queue_timeout_sec=90, calculation_method='automatic')
    assert len(calls)==1 and not result['ok']


@pytest.mark.parametrize('stage,kind', [('quit',None), ('startup','transient_excel_com'),
                                      ('task_host_release','iteration_setter_refused')])
def test_unknown_release_failure_is_blocked_even_with_exit_proof(tmp_path, monkeypatch, stage, kind):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original');calls=[]
    initial=failed(path)
    initial.update(failures=[{**release_failure(), 'stage':stage, 'recovery_kind':kind}],
                   owned_process_exit_confirmed=True)
    def worker(*a, **kw):calls.append(kw);return copy.deepcopy(initial)
    monkeypatch.setattr(xl, '_run_recalculation_batch_worker', worker)
    result=xl._run_copy_batch_with_recovery([path], Path('EXCEL.EXE'),
        per_workbook_timeout_sec=90, queue_timeout_sec=90, calculation_method='automatic')
    assert len(calls)==1 and not result['ok']


def test_known_release_error_revalidates_every_saved_item_after_verified_exit(tmp_path, monkeypatch):
    good=tmp_path/'good.xlsx';bad=tmp_path/'bad.xlsx'
    good.write_bytes(b'good original');bad.write_bytes(b'bad original');calls=[]
    initial=failed(bad,'transient_excel_com',elapsed=10)
    initial['items'].insert(0,{'file':good.name,'ok':True,'saved':True,'elapsed_seconds':5})
    initial.update(failures=[release_failure()], owned_process_exit_confirmed=True,
                   stderr_tail='first attempt stderr',com_retry_count=1)
    initial_snapshot=copy.deepcopy(initial)
    def worker(paths, *a, **kw):
        calls.append((list(paths),kw))
        if len(calls)==1:
            good.write_bytes(b'old-session save');bad.write_bytes(b'partial save')
            return initial
        path=paths[0]
        assert 'task_excel_host' not in kw
        assert path.read_bytes()==(b'good original' if path==good else b'bad original')
        assert kw['per_workbook_timeout_sec']==(85 if path==good else 80)
        return {'ok':True,'items':[{'file':path.name,'ok':True,'saved':True}],
                'failures':[],'cleanup':{'confirmed':True},'com_retry_count':2,
                'com_retry_events':[{'stage':'save'}], 'engine_identity':{'owned_pid':len(calls)}}
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([good,bad],Path('EXCEL.EXE'),
        per_workbook_timeout_sec=90,queue_timeout_sec=90,calculation_method='automatic',
        task_excel_host=tmp_path/'old-host')
    assert result['ok'] and result['failures']==[] and len(calls)==3
    assert [entry[0] for entry in calls]==[[good,bad],[good],[bad]]
    assert result['copy_recovery_attempts'][0]['report']==initial_snapshot
    assert len(result['copy_recovery_attempts'])==3 and result['com_retry_count']==5


def test_release_error_does_not_promote_saved_item_without_remaining_budget(tmp_path, monkeypatch):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original');calls=[]
    def worker(*a, **kw):
        calls.append(kw)
        return {'ok':False,'items':[{'file':path.name,'ok':True,'saved':True,'elapsed_seconds':80}],
                'failures':[release_failure()], 'cleanup':{'confirmed':True},
                'owned_process_exit_confirmed':True}
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([path],Path('EXCEL.EXE'),
        per_workbook_timeout_sec=90,queue_timeout_sec=90,calculation_method='automatic')
    assert len(calls)==1 and not result['ok'] and not result['items'][0]['ok']


def test_failed_retry_preserves_full_second_report_and_never_tries_a_third(tmp_path, monkeypatch):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original');calls=[]
    second={'ok':False,'items':[{'file':path.name,'ok':True,'saved':True}],
            'failures':[release_failure()], 'cleanup':{'confirmed':True},
            'stderr_tail':'second stderr', 'worker_returncode':7, 'com_retry_count':3,
            'com_retry_events':[{'stage':'save','hresult':123}], 'engine_identity':{'owned_pid':456}}
    def worker(*a, **kw):
        calls.append(kw)
        return failed(path) if len(calls)==1 else copy.deepcopy(second)
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([path],Path('EXCEL.EXE'),
        per_workbook_timeout_sec=90,queue_timeout_sec=90,calculation_method='automatic')
    assert len(calls)==2 and not result['ok']
    assert result['items'][0]['error']=='RPC disconnected during Quit'
    assert result['copy_recovery_attempts'][1]['report']==second


@pytest.mark.parametrize('threshold,stalled,minimum', [('45',True,45),('0',False,60)])
def test_pending_stall_policy_does_not_disable_normal_deadline(tmp_path, monkeypatch, threshold, stalled, minimum):
    clock=SimpleNamespace(now=0.)
    monkeypatch.setenv('TABLEFLOW_EXCEL_PENDING_STALL_SECONDS',threshold)
    monkeypatch.setattr(xl.time,'monotonic',lambda:clock.now)
    monkeypatch.setattr(xl.time,'sleep',lambda s:setattr(clock,'now',clock.now+5))
    monkeypatch.setattr(xl,'_workbook_calculation_settings',lambda _: {'iteration_enabled':False})
    app=SimpleNamespace(Calculation=-4135,Iteration=False,MaxIterations=100,MaxChange=.001,CalculationState=2)
    with pytest.raises(TimeoutError) as caught:
        xl.calculate_open_workbook(app,None,tmp_path/'copy.xlsx',timeout_sec=60,retry_call=lambda fn,**kw:fn())
    assert isinstance(caught.value,xl.ExcelCalculationStalled)==stalled and clock.now>=minimum


@pytest.mark.parametrize('shared', [False, True])
@pytest.mark.parametrize('ownership', ['verified_exited', 'unverified_pid', 'missing', 'still_present'])
def test_worker_classifies_disconnect_during_save_close_and_quit(tmp_path, monkeypatch, capsys, shared, ownership):
    # Exercise the real worker control flow, not a preconstructed success/failure
    # report. All COM/process APIs are local fakes; no Excel or process is started.
    class Disconnected(RuntimeError):
        hresult=-2147417848
    def disconnect(*a,**kw):raise Disconnected('simulated RPC disconnected')
    book=SimpleNamespace(Save=disconnect,Close=disconnect)
    app=SimpleNamespace(Path='fake-office',Version='16',Workbooks=SimpleNamespace(Open=lambda *a,**kw:book),Quit=disconnect)
    pythoncom=ModuleType('pythoncom')
    pythoncom.CoInitialize=pythoncom.CoUninitialize=pythoncom.PumpWaitingMessages=lambda:None
    win32=ModuleType('win32com');win32.client=ModuleType('win32com.client')
    monkeypatch.setitem(sys.modules,'pythoncom',pythoncom)
    monkeypatch.setitem(sys.modules,'win32com',win32)
    monkeypatch.setitem(sys.modules,'win32com.client',win32.client)
    identity=xl._OwnedPID(123,456,'fake-excel.exe')
    identities=[] if ownership=='missing' else [123 if ownership=='unverified_pid' else identity]
    monkeypatch.setattr(xl,'_open_excel_application',lambda *a,**kw:(app,'fake-private'))
    monkeypatch.setattr(xl,'_borrow_task_excel',lambda *a,**kw:(app,'fake-host'))
    monkeypatch.setattr(xl,'_verify_task_excel_idle',disconnect)
    monkeypatch.setattr(xl,'_invalidate_task_excel',lambda *a:{'confirmed':True})
    monkeypatch.setattr(xl,'_read_owned_pid_file',lambda p:identities)
    monkeypatch.setattr(xl,'_excel_process_id',lambda a:123)
    monkeypatch.setattr(xl,'_saved_calculation_policy',lambda p:{})
    monkeypatch.setattr(xl,'_clear_recalculation_scheduler_flags',lambda p:None)
    monkeypatch.setattr(xl,'_reassert_hidden',lambda *a:{})
    monkeypatch.setattr(xl,'calculate_open_workbook',lambda *a,**kw:{'completion_basis':'xl_done'})
    monkeypatch.setattr(xl,'_record_runtime_timing',lambda *a:None)
    monkeypatch.setattr(xl,'_wait_for_owned_excel_exit',lambda *a,**kw:True)
    monkeypatch.setattr(xl,'_owned_process_still_present',lambda p:ownership=='still_present')
    from tableflow.processing.runtime import ooxml_preflight
    monkeypatch.setattr(ooxml_preflight,'repair_unbound_legacy_drawings',lambda p:{})
    assert xl._worker([str(tmp_path/'copy.xlsx')],'fake-excel.exe',
                      task_excel_host=tmp_path/'host' if shared else None)!=0
    report=json.loads(capsys.readouterr().out.splitlines()[-1])
    assert report['owned_process_exit_confirmed'] is (ownership=='verified_exited')
    assert report['items'][0]['recovery_kind']=='transient_excel_com'
    assert report['items'][0]['cleanup_error']['stage']=='close'
    assert any(f.get('file')=='' and f.get('stage')==('task_host_release' if shared else 'quit')
               and f.get('recovery_kind')=='transient_excel_com' for f in report['failures'])


def test_worker_exception_is_preserved_and_does_not_claim_fresh_process(tmp_path, monkeypatch):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original');calls=[]
    def worker(*a,**kw):
        calls.append(kw)
        if len(calls)==1:return failed(path)
        raise OSError('recovery worker launch failed')
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl._run_copy_batch_with_recovery([path],Path('EXCEL.EXE'),
        per_workbook_timeout_sec=90,queue_timeout_sec=90,calculation_method='automatic')
    assert len(calls)==2 and not result['ok'] and result['cleanup']['confirmed'] is False
    assert 'recovery worker launch failed' in result['copy_recovery_attempts'][1]['report']['error']
    assert result['copy_recovery_events'][0]['fresh_process'] is False


def test_public_report_preserves_retry_evidence_and_blocks_global_release_failure(tmp_path,monkeypatch):
    path=tmp_path/'copy.xlsx';path.write_bytes(b'original')
    monkeypatch.setattr(xl,'find_microsoft_excel',lambda *a:tmp_path/'EXCEL.EXE')
    monkeypatch.setattr(xl.os,'name','nt')
    report={'ok':False,'items':[{'file':path.name,'ok':True,'saved':True}],
            'cleanup':{'confirmed':True},'failures':[release_failure()],
            'copy_recovery_attempts':[{'attempt':1,'report':{'stderr_tail':'second failure'}}]}
    monkeypatch.setattr(xl,'_run_copy_batch_with_recovery',lambda *a,**kw:copy.deepcopy(report))
    result=xl.recalculate_workbook_copies([path])
    assert result['status']=='failed' and result['processed']==0
    assert result['copy_recovery_attempts']==report['copy_recovery_attempts']
