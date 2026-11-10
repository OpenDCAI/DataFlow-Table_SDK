"""Application reuse never reuses workbook state or weakens verification."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from tableflow.processing.runtime import excel_recalculation as xl


def host_files(tmp_path):
    bootstrap = tmp_path / 'bootstrap.xlsx'
    identity = xl._OwnedPID(123, 456, str(tmp_path / 'EXCEL.EXE'))
    xl._write_owned_pid_file(tmp_path / 'owned.json', [identity])
    (tmp_path / 'ready.json').write_text(json.dumps({
        'bootstrap':str(bootstrap), 'settings':{'Calculation':-4105, 'Iteration':False}}))
    return identity, bootstrap


def test_borrow_requires_exact_os_and_com_identity(monkeypatch, tmp_path):
    identity, bootstrap = host_files(tmp_path)
    app = SimpleNamespace(Workbooks=SimpleNamespace(Count=1), Calculation=-4135, Iteration=True)
    monkeypatch.setattr(xl, '_capture_owned_pid', lambda pid:identity)
    monkeypatch.setattr(xl, '_find_excel_application_by_window', lambda *a, **kw:app)
    monkeypatch.setattr(xl, '_excel_process_id', lambda obj:123)
    monkeypatch.setattr(xl, '_application_has_bootstrap', lambda obj, path:path==bootstrap)
    monkeypatch.setattr(xl, '_record_runtime_timing', lambda event:None)
    borrowed, route = xl._borrow_task_excel(None, Path(identity.image), tmp_path)
    assert borrowed is app and route == 'verified_task_excel_reuse'
    assert app.Calculation == -4105 and app.Iteration is False and app.Visible is False
    monkeypatch.setattr(xl, '_capture_owned_pid', lambda pid:xl._OwnedPID(123, 999, identity.image))
    with pytest.raises(xl._PrivateExcelOwnershipError, match='identity'):
        xl._borrow_task_excel(None, Path(identity.image), tmp_path)


def test_no_open_business_workbook_survives_lease(tmp_path, monkeypatch):
    host_files(tmp_path)
    monkeypatch.setattr(xl, '_application_has_bootstrap', lambda *a:True)
    with pytest.raises(xl._PrivateExcelOwnershipError, match='transaction'):
        xl._verify_task_excel_idle(SimpleNamespace(Workbooks=SimpleNamespace(Count=2)), tmp_path)


def borrow_fixture(monkeypatch,tmp_path):
    identity,bootstrap=host_files(tmp_path)
    app=SimpleNamespace(Workbooks=SimpleNamespace(Count=1))
    monkeypatch.setattr(xl,'_capture_owned_pid',lambda pid:identity)
    monkeypatch.setattr(xl,'_excel_process_id',lambda obj:123)
    monkeypatch.setattr(xl,'_application_has_bootstrap',lambda *a:True)
    monkeypatch.setattr(xl,'_find_running_excel_application',lambda *a,**kw:None)
    return identity,app


def test_transient_discovery_reuses_exact_owner_without_restarting(monkeypatch,tmp_path):
    identity,app=borrow_fixture(monkeypatch,tmp_path)
    replies=iter([None,None,app])
    monkeypatch.setattr(xl,'_find_excel_application_by_window',lambda *a,**kw:next(replies))
    monkeypatch.setattr(xl,'_open_excel_application',lambda *a,**kw:pytest.fail('No cold start needed'))
    found,route=xl._borrow_task_excel(None,Path(identity.image),tmp_path)
    assert found is app and route=='verified_task_excel_reuse'
    trace=json.loads(next(tmp_path.glob('borrow-*.json')).read_text())
    assert trace['outcome']=='ok' and trace['attempts']==3
    assert trace['business_workbook_opened'] is False


def test_busy_configuration_is_retried_without_opening_a_workbook(monkeypatch,tmp_path):
    identity,_=borrow_fixture(monkeypatch,tmp_path)
    class Busy(RuntimeError):hresult=0x800AC472
    class App:
        Workbooks=SimpleNamespace(Count=1)
        failures=1
        def __setattr__(self,name,value):
            if name=='Calculation' and self.failures:
                self.failures-=1;raise Busy('Excel temporarily busy')
            object.__setattr__(self,name,value)
    app=App()
    monkeypatch.setattr(xl,'_find_excel_application_by_window',lambda *a,**kw:app)
    assert xl._borrow_task_excel(None,Path(identity.image),tmp_path)[0] is app
    trace=json.loads(next(tmp_path.glob('borrow-*.json')).read_text())
    assert trace['discovery_errors'][0]['hresult_hex']=='0x800AC472'


@pytest.mark.parametrize('failure',['pid','bootstrap','process_identity'])
def test_identity_violation_never_falls_back_to_cold_start(monkeypatch,tmp_path,failure):
    identity,app=borrow_fixture(monkeypatch,tmp_path)
    monkeypatch.setattr(xl,'_find_excel_application_by_window',lambda *a,**kw:app)
    if failure=='pid':monkeypatch.setattr(xl,'_excel_process_id',lambda obj:999)
    if failure=='bootstrap':monkeypatch.setattr(xl,'_application_has_bootstrap',lambda *a:False)
    if failure=='process_identity':monkeypatch.setattr(xl,'_capture_owned_pid',lambda pid:xl._OwnedPID(123,999,identity.image))
    monkeypatch.setattr(xl,'_open_excel_application',lambda *a,**kw:pytest.fail('Unsafe fallback'))
    with pytest.raises(xl._PrivateExcelOwnershipError):
        xl._acquire_excel_application(None,Path(identity.image),task_excel_host=tmp_path,
            owned_pid_file=tmp_path/'new-owned.json',timeout_sec=0)


def test_discovery_timeout_is_distinct_from_identity_mismatch(monkeypatch,tmp_path):
    identity,_=borrow_fixture(monkeypatch,tmp_path)
    def missing(*a,**kw):
        xl._lookup_diagnostic(kw['diagnostics'],'window_native_object',RuntimeError('Captured discovery error'))
        return None
    monkeypatch.setattr(xl,'_find_excel_application_by_window',missing)
    with pytest.raises(xl._TaskExcelUnavailable,match='before opening'):
        xl._borrow_task_excel(None,Path(identity.image),tmp_path,timeout_sec=0)
    trace=json.loads(next(tmp_path.glob('borrow-*.json')).read_text())
    assert trace['error_type']=='_TaskExcelUnavailable'
    assert trace['discovery_errors'][0]['message']=='Captured discovery error'


def test_com_proxy_truthiness_is_never_evaluated(monkeypatch,tmp_path):
    identity,_=borrow_fixture(monkeypatch,tmp_path)
    class App:
        Workbooks=SimpleNamespace(Count=1)
        def __bool__(self):raise AssertionError('COM truthiness is not a connection check')
    app=App()
    monkeypatch.setattr(xl,'_find_excel_application_by_window',lambda *a,**kw:app)
    assert xl._borrow_task_excel(None,Path(identity.image),tmp_path)[0] is app


def test_pid_recycling_between_discovery_and_use_is_rejected(monkeypatch,tmp_path):
    identity,app=borrow_fixture(monkeypatch,tmp_path)
    replies=iter([identity,xl._OwnedPID(123,999,identity.image)])
    monkeypatch.setattr(xl,'_capture_owned_pid',lambda pid:next(replies))
    monkeypatch.setattr(xl,'_find_excel_application_by_window',lambda *a,**kw:app)
    with pytest.raises(xl._PrivateExcelOwnershipError,match='identity changed'):
        xl._borrow_task_excel(None,Path(identity.image),tmp_path)


def test_rot_exception_is_retained_in_discovery_evidence(monkeypatch,tmp_path):
    import sys
    from types import ModuleType
    class Busy(RuntimeError):hresult=0x80010001
    module=ModuleType('pythoncom')
    def unavailable():raise Busy('Captured ROT rejection')
    module.GetRunningObjectTable=unavailable
    monkeypatch.setitem(sys.modules,'pythoncom',module)
    evidence=[]
    assert xl._find_running_excel_application(None,tmp_path/'EXCEL.EXE',eligible_pids={123},
        bootstrap_path=tmp_path/'bootstrap.xlsx',diagnostics=evidence) is None
    assert evidence==[{'stage':'rot_initialization','error_type':'Busy','message':'Captured ROT rejection','hresult_hex':'0x80010001'}]


@pytest.mark.parametrize('confirmed',[False,True])
def test_cold_recovery_requires_cleanup_and_occurs_only_before_work(monkeypatch,tmp_path,confirmed):
    calls=[];app=object()
    def unavailable(*a,**kw):raise xl._TaskExcelUnavailable('Captured task connection failure')
    monkeypatch.setattr(xl,'_borrow_task_excel',unavailable)
    monkeypatch.setattr(xl,'_invalidate_task_excel',lambda *a:{'confirmed':confirmed})
    monkeypatch.setattr(xl,'_open_excel_application',lambda *a,**kw:calls.append(kw) or (app,'cold'))
    if not confirmed:
        with pytest.raises(RuntimeError,match='cleanup'):
            xl._acquire_excel_application(None,Path('EXCEL.EXE'),task_excel_host=tmp_path,
                owned_pid_file=tmp_path/'owned.json',timeout_sec=0)
        assert not calls
    else:
        assert xl._acquire_excel_application(None,Path('EXCEL.EXE'),task_excel_host=tmp_path,
            owned_pid_file=tmp_path/'owned.json',timeout_sec=0)==(app,'cold',None)
        assert len(calls)==1


def test_eight_concurrent_owners_never_cross_bind(monkeypatch,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    identities={};apps={};directories=[]
    for n in range(8):
        directory=tmp_path/str(n);directory.mkdir();directories.append(directory)
        identity=xl._OwnedPID(100+n,200+n,str(tmp_path/'EXCEL.EXE'))
        identities[100+n]=identity
        xl._write_owned_pid_file(directory/'owned.json',[identity])
        (directory/'ready.json').write_text(json.dumps({'bootstrap':str(directory/'bootstrap.xlsx'),'settings':{}}))
        apps[100+n]=SimpleNamespace(pid=100+n,Workbooks=SimpleNamespace(Count=1))
    monkeypatch.setattr(xl,'_capture_owned_pid',lambda pid:identities[pid])
    monkeypatch.setattr(xl,'_find_excel_application_by_window',lambda *a,**kw:apps[next(iter(kw['eligible_pids']))])
    monkeypatch.setattr(xl,'_excel_process_id',lambda app:app.pid)
    monkeypatch.setattr(xl,'_application_has_bootstrap',lambda *a:True)
    def borrow(n):
        for _ in range(4):
            app,_=xl._borrow_task_excel(None,tmp_path/'EXCEL.EXE',directories[n])
            assert app.pid==100+n
    with ThreadPoolExecutor(max_workers=8) as pool:list(pool.map(borrow,range(8)))
    assert all(len(list(d.glob('borrow-*.json')))==4 for d in directories)


@pytest.mark.parametrize('marker', ['invalid','stop'])
def test_poisoned_or_stopping_owner_is_never_borrowed(tmp_path, marker):
    host_files(tmp_path)
    (tmp_path / marker).touch()
    with pytest.raises(xl._PrivateExcelOwnershipError, match='not reusable'):
        xl._borrow_task_excel(None, tmp_path / 'EXCEL.EXE', tmp_path)


def test_live_host_is_reused_but_other_task_gets_own_owner(tmp_path):
    owner=xl.TaskExcelHost(tmp_path/'a');owner.directory=tmp_path/'a';owner.directory.mkdir()
    owner.process=SimpleNamespace(poll=lambda:None)
    assert owner.ensure(1)==tmp_path/'a'
    other=xl.TaskExcelHost(tmp_path/'b')
    assert other.process is None and other.root != owner.root


def test_invalidation_only_cleans_verified_owner(monkeypatch,tmp_path):
    expected,_=host_files(tmp_path);seen=[]
    monkeypatch.setattr(xl,'_confirm_owned_cleanup',lambda pids:seen.extend(pids) or {'confirmed':True})
    assert xl._invalidate_task_excel(tmp_path)['confirmed']
    assert (tmp_path/'invalid').exists() and len(seen)==1 and xl._same_identity(seen[0],expected)


def test_unconfirmed_owner_cleanup_blocks_task_success(monkeypatch,tmp_path):
    host=xl.TaskExcelHost(tmp_path);host.directory=tmp_path
    host.process=SimpleNamespace(wait=lambda **kw:0)
    host.log=SimpleNamespace(close=lambda:None)
    monkeypatch.setattr(xl,'_confirm_owned_cleanup',lambda pids:{'confirmed':False})
    with pytest.raises(RuntimeError,match='cleanup unconfirmed'):host.close()
    assert (tmp_path/'stop').exists()


def test_cleanup_failure_is_retained_until_exit_is_verified(monkeypatch, tmp_path):
    identity, _ = host_files(tmp_path)
    host = xl.TaskExcelHost(tmp_path)
    host.directory = tmp_path
    process = host.process = SimpleNamespace(wait=lambda **kw: 0, poll=lambda: 0)
    closed = []
    host.log = SimpleNamespace(close=lambda: closed.append(True))
    checks = []
    outcomes = iter((False, False, True))

    def confirm(pids):
        assert len(pids) == 1 and xl._same_identity(pids[0], identity)
        checks.append(True)
        return {'confirmed': next(outcomes)}

    monkeypatch.setattr(xl, '_confirm_owned_cleanup', confirm)
    for _ in range(2):
        with pytest.raises(RuntimeError, match='cleanup unconfirmed'):
            host.close()
        assert host.process is process and host.log is not None
        assert not closed
    host.close()
    assert host.process is None and host.log is None
    assert len(checks) == 3 and closed == [True]
    host.close()  # Only confirmed cleanup is idempotently successful.
    assert len(checks) == 3 and closed == [True]


@pytest.mark.parametrize('marker', ['invalid', 'stop'])
def test_ensure_never_reuses_or_replaces_a_pending_cleanup(monkeypatch, tmp_path, marker):
    host_files(tmp_path)
    host = xl.TaskExcelHost(tmp_path)
    host.directory = tmp_path
    process = host.process = SimpleNamespace(wait=lambda **kw: 0, poll=lambda: None)
    host.log = SimpleNamespace(close=lambda: None)
    (tmp_path / marker).touch()
    monkeypatch.setattr(xl, '_confirm_owned_cleanup', lambda pids: {'confirmed': False})
    monkeypatch.setattr(xl.subprocess, 'Popen', lambda *a, **kw: pytest.fail('Must not launch a replacement'))
    for _ in range(2):
        with pytest.raises(RuntimeError, match='cleanup unconfirmed'):
            host.ensure(1)
        assert host.process is process and host.directory == tmp_path


def test_failed_tool_cleanup_cannot_publish_a_resumable_checkpoint(monkeypatch, tmp_path):
    from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingTask
    from tableflow.processing.agents import swe_controller as controller

    # Exercise the real task-finally path after an earlier tool admission
    # already tried (and failed) to clean the same Excel owner. No COM/API.
    host_root = tmp_path / 'host'
    host_root.mkdir()
    host_files(host_root)
    host = xl.TaskExcelHost(host_root)
    host.directory = host_root
    host.process = SimpleNamespace(wait=lambda **kw: 0, poll=lambda: 0)
    host.log = SimpleNamespace(close=lambda: None)
    checks = []

    def confirm(pids):
        checks.append(True)
        return {'confirmed': False}

    def interrupted_tool(owner, code):
        owner._task_excel_host = host
        host.ensure(1)

    monkeypatch.setattr(xl, '_confirm_owned_cleanup', confirm)
    monkeypatch.setattr(controller.WorkspaceOwner, 'run_python', interrupted_tool)
    config = ProcessingClaudeSDKConfig(output_root=tmp_path / 'runs',
        swe_allow_paid=False, swe_native_excel=False, swe_max_calls=1,
        swe_offline_actions=[{'tool': 'run_python', 'arguments': {'code': 'pass'}}])
    result = controller.run_swe_task(ProcessingTask('Offline cleanup probe.', [], tmp_path / 'delivery'), config)
    assert len(checks) == 2  # Tool admission and the outer final cleanup.
    assert result.task_outcome['cleanup_complete'] is False
    assert result.task_outcome['failure']['stage'] == 'cleanup'
    assert result.task_outcome['checkpoint_status'] == 'unavailable'
    assert not result.success and not result.selected_artifacts
    assert not (Path(result.run_dir) / 'private/CONTINUATION_STATE.json').exists()


def test_recalculation_protocol_still_requires_success_and_cleanup(tmp_path, monkeypatch):
    copy=tmp_path/'copy.xlsx';copy.write_bytes(b'private test copy')
    monkeypatch.setattr(xl.os,'name','nt')
    monkeypatch.setattr(xl,'find_microsoft_excel',lambda *a:tmp_path/'EXCEL.EXE')
    seen={}
    def worker(*a,**kw):
        seen.update(kw)
        return {'ok':False,'processed':1,'items':[{'file':copy.name,'ok':True,'saved':True}],
                'cleanup':{'confirmed':False},'failures':[]}
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',worker)
    result=xl.recalculate_workbook_copies([copy],calculation_method='full_rebuild',task_excel_host=tmp_path/'host')
    assert result['status']=='failed' and result['processed']==0
    assert seen['calculation_method']=='full_rebuild' and seen['task_excel_host']==tmp_path/'host'


def test_failed_shared_release_is_not_promoted_by_successful_kill(tmp_path,monkeypatch):
    copy=tmp_path/'copy.xlsx';copy.write_bytes(b'test')
    monkeypatch.setattr(xl.os,'name','nt')
    monkeypatch.setattr(xl,'find_microsoft_excel',lambda *a:tmp_path/'EXCEL.EXE')
    monkeypatch.setattr(xl,'_run_recalculation_batch_worker',lambda *a,**kw:{
        'ok':False,'items':[{'file':copy.name,'ok':True,'saved':True}],
        'cleanup':{'confirmed':True},'failures':[{'file':'','stage':'task_host_release','error':'uncertain workbook state'}]})
    result=xl.recalculate_workbook_copies([copy],task_excel_host=tmp_path/'host')
    assert result['status']=='failed' and result['processed']==0


@pytest.mark.integration
def test_live_public_paths_cold_and_reused_are_equivalent(tmp_path, monkeypatch):
    """Real Excel: Python facade -> native edit -> live read -> calc -> submit.

    Charts, pivot caches, dependent formulas, literal strings, date storage,
    input immutability and explicit submission all remain exercised.
    """
    import hashlib,time,os
    from openpyxl import Workbook,load_workbook
    from tableflow.processing import ProcessingTask
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    if os.name!='nt' or xl.find_microsoft_excel() is None:
        pytest.skip('Native Microsoft Excel unavailable')
    book=Workbook();sheet=book.active;sheet.title='Model'
    for row in [('Category','Amount','Period'),('A',1,'Q1'),('A',2,'Q2'),('B',3,'Q1')]:sheet.append(row)
    sheet['E2']=45001;sheet['E2'].number_format='yyyy-mm-dd'
    source=tmp_path/'input.xlsx';book.save(source);book.close()
    before=hashlib.sha256(source.read_bytes()).hexdigest()
    outputs={};timings={};queues={};starts={}
    for reuse in (False,True):
        monkeypatch.setenv('TABLEFLOW_EXCEL_TASK_REUSE','1' if reuse else '0')
        runtime=tmp_path/('warm-timing' if reuse else 'cold-timing')
        monkeypatch.setenv('DF_PROCESSING_RUNTIME_TIMING_DIR',str(runtime))
        owner=WorkspaceOwner(ProcessingTask('Synthetic lifecycle parity.',[source],tmp_path/'delivered'),
                             tmp_path/('warm' if reuse else 'cold'),native_enabled=True)
        started=time.monotonic()
        try:
            result=owner.run_python(code='''import tableflow_workbook
with tableflow_workbook.open_workbook('input.xlsx','python.xlsx') as w:
    w.write('Model','D1:D4',[['Total'],['=B2*2'],['=B3*2'],['=B4*2']],formulas=True)
    w.write('Model','F2','001')
    w.chart('Model','Amount','column',[{'sheet':'Model','x':'A2:A4','y':'B2:B4'}])
    w.pivot('Model','Counts',source_sheet='Model',source_range='A1:C4',destination='H1',
            rows=['Category'],values=[{'field':'Category','aggregate':'count'}])
''')
            assert result.get('execution',{}).get('ok'),result
            result=owner.native('output/python.xlsx','output/edited.xlsx',operations=[
                {'method':'write','arguments':{'sheet':'Model','address':'B2','values':7}},
                {'method':'format','arguments':{'sheet':'Model','address':'D2:D4','number_format':'0.00'}}])
            assert result.get('committed'),result
            result=owner.native('output/edited.xlsx',operations=[
                {'method':'chart_info','arguments':{'sheet':'Model','name':'Amount','series_properties':True}}],read_state='live')
            assert result['execution']['ok'],result
            result=owner.native('output/edited.xlsx','output/calculated.xlsx',operations=[
                {'method':'calculate','arguments':{'focus_cells':['Model!D2:D4'],'baseline':'input/input.xlsx'}},
                {'method':'read','arguments':{'sheet':'Model','address':'D2:D4'}}])
            assert result['status']=='ok',result
            calculated=owner.root/'output/calculated.xlsx'
            assert owner._calculation_reports[str(calculated)]['processed']==1
            values=load_workbook(calculated,data_only=True);formulas=load_workbook(calculated,data_only=False)
            try:
                outputs[reuse]={'dependent_values':[values['Model'][f'D{r}'].value for r in range(2,5)],
                    'formulas':[formulas['Model'][f'D{r}'].value for r in range(2,5)],
                    'literal':values['Model']['F2'].value,'date':str(values['Model']['E2'].value),
                    'format':formulas['Model']['D2'].number_format,'charts':len(formulas['Model']._charts),
                    'pivot_names':[pivot.name for pivot in formulas['Model']._pivots]}
            finally:values.close();formulas.close()
            assert owner.submission is None
            assert owner.submit_artifacts(paths=['output/calculated.xlsx'])['status']=='accepted'
        finally:
            owner.close()
            timings[reuse]=time.monotonic()-started
        events=[json.loads(line) for f in runtime.glob('*.jsonl') for line in f.read_text(encoding='utf8').splitlines()]
        queues[reuse]=sum(e.get('queue_seconds',0) for e in events if e.get('event')=='excel_reservation')
        starts[reuse]=sum(e.get('event')=='excel_binding' for e in events)
        assert hashlib.sha256(source.read_bytes()).hexdigest()==before
    assert outputs[True]==outputs[False]
    assert outputs[True]['dependent_values']==[14,4,6]
    assert outputs[True]['literal']=='001' and outputs[True]['charts']==1 and outputs[True]['pivot_names']==['Counts']
    assert starts[True]==1 and starts[False]>=4
    print(json.dumps({'cold_seconds':timings[False],'reused_seconds':timings[True],
        'cold_excel_queue_seconds':queues[False],'reused_excel_queue_seconds':queues[True],
        'cold_without_queue_seconds':timings[False]-queues[False],
        'reused_without_queue_seconds':timings[True]-queues[True],
        'cold_excel_starts':starts[False],'reused_excel_starts':starts[True],
        'semantic_parity':outputs[True]}))


@pytest.mark.integration
def test_live_rollback_reuse_and_required_calculation_preserved(tmp_path):
    import os
    from openpyxl import Workbook,load_workbook
    from tableflow.processing.sandbox.python_runner import run_solution_script
    if os.name!='nt' or xl.find_microsoft_excel() is None:
        pytest.skip('Native Microsoft Excel unavailable')
    inputs=tmp_path/'input';inputs.mkdir()
    book=Workbook();book.active.title='Data';book.active['A1']=7
    book.active['B1']='=A1*2';book.save(inputs/'input.xlsx');book.close()
    host=xl.TaskExcelHost(tmp_path/'host')
    def run(code, name, mode='required'):
        script=tmp_path/(name+'.py');script.write_text(code,encoding='utf8')
        return run_solution_script(script_path=script,input_dir=inputs,output_dir=tmp_path/name,
                                   timeout_sec=120,workbook_recalculation_mode=mode,task_excel_host=host)
    try:
        failure=run("import tableflow_workbook\nwith tableflow_workbook.open_workbook('input.xlsx','rolled-back.xlsx') as w:\n    w.write('Data','A1',999)\n    raise RuntimeError('rollback test')\n",'failure')
        assert not failure.ok and not (tmp_path/'failure/rolled-back.xlsx').exists()
        first=xl._read_owned_pid_file(host.directory/'owned.json')[0]
        good=run("import tableflow_workbook\nwith tableflow_workbook.open_workbook('input.xlsx','output.xlsx') as w:\n    assert w.read('Data','A1')==[[7]]\n    w.write('Data','A1',9)\n",'success')
        assert good.ok,(good.stdout,good.stderr)
        second=xl._read_owned_pid_file(host.directory/'owned.json')[0]
        assert xl._same_identity(first,second)
        report=good.workbook_operations['output.xlsx']['excel_recalculation']
        assert report['status']=='available' and report['saved'] is True,report
        assert report['calculation_method']=='full_rebuild' and report['coverage_complete'] is True
        assert report['input_baseline']['status']=='available'
        values=load_workbook(tmp_path/'success/output.xlsx',data_only=True)
        try:assert values.active['B1'].value==18
        finally:values.close()
    finally:host.close()
    assert json.loads((host.directory/'cleanup.json').read_text())['confirmed'] is True


@pytest.mark.integration
def test_live_discovery_failure_recovers_before_work_without_replay(tmp_path,monkeypatch,capsys):
    """Captured attach failure injection, followed by actual private Excel calc."""
    import os
    from openpyxl import Workbook,load_workbook
    if os.name!='nt' or xl.find_microsoft_excel() is None:pytest.skip('Native Excel unavailable')
    source=tmp_path/'copy.xlsx'
    book=Workbook();book.active['A1']=7;book.active['B1']='=A1*2';book.save(source);book.close()
    host=xl.TaskExcelHost(tmp_path/'host')
    try:
        directory=host.ensure(120)
        old=xl._read_owned_pid_file(directory/'owned.json')[0]
        real_borrow=xl._borrow_task_excel
        def unavailable(*a,**kw):raise xl._TaskExcelUnavailable('Captured task COM discovery failure')
        monkeypatch.setattr(xl,'_borrow_task_excel',unavailable)
        with xl._excel_host_lock(timeout_sec=120):
            assert xl._worker([str(source)],str(xl.find_microsoft_excel()),
                task_excel_host=directory,owned_pid_file=tmp_path/'cold-owned.json',calculation_timeout_sec=60)==0
        report=json.loads(capsys.readouterr().out.splitlines()[-1])
        assert report['processed']==1 and report['owned_process_exit_confirmed']
        assert report['application_owner']=='recalculation_worker'
        assert report['startup_method']!='verified_task_excel_reuse'
        assert not xl._owned_process_still_present(old)
        values=load_workbook(source,data_only=True)
        try:assert values.active['B1'].value==14
        finally:values.close()
        assert (directory/'invalid').exists()
        monkeypatch.setattr(xl,'_borrow_task_excel',real_borrow)
        replacement=host.ensure(120)
        assert replacement!=directory
        with xl._excel_host_lock(timeout_sec=120):
            assert xl._worker([str(source)],str(xl.find_microsoft_excel()),
                task_excel_host=replacement,owned_pid_file=tmp_path/'next-owned.json',calculation_timeout_sec=60)==0
        next_report=json.loads(capsys.readouterr().out.splitlines()[-1])
        assert next_report['startup_method']=='verified_task_excel_reuse'
        assert next_report['application_owner']=='task_excel_host'
        assert next_report['processed']==1
    finally:host.close()
    assert json.loads((host.directory/'cleanup.json').read_text())['confirmed']
