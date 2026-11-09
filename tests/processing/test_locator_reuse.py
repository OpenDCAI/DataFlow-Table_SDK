"""Optional, low-noise workspace helpers; all provider/network paths forbidden."""
import hashlib
import json
from pathlib import Path
import socket
import zipfile
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator, ValidationError
from openpyxl import Workbook, load_workbook

from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingTask
from tableflow.processing.agents import swe_controller as controller
from tableflow.processing.runtime import swe_workspace as workspace
from tableflow.processing.runtime import workbook_locator as locator


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a, **kw):
        raise AssertionError('Network forbidden in offline helper validation')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(socket.socket, 'connect_ex', deny)


@pytest.fixture
def obj(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Main'
    for address, value in {'B2':'Unit Cost', 'C2':0, 'D2':False, 'B6':'UNIT COST',
                           'D9':'Beginning Market Share', 'E9':.315, 'F9':None,
                           'H1':'="Unit Cost"', 'J1':'Straße', 'L1':'成本',
                           'M1':'a.b', 'N1':'axb', 'O1':'#REF!'}.items():
        ws[address] = value
    ws.merge_cells('D9:D10')
    ws = wb.create_sheet('Other')
    ws.sheet_state = 'hidden'
    ws['A1'] = 'Unit Cost'
    source = tmp_path/'book.xlsx'
    wb.save(source)
    o = workspace.WorkspaceOwner(ProcessingTask('Inspect input.', [source], tmp_path/'delivered'),
        tmp_path/'owner', label_locator=True, named_scripts=True, native_enabled=False)
    yield o
    o.close()


def test_find_retains_ambiguity_and_literal_coordinates(obj):
    p = obj.root/'input/book.xlsx'
    before = p.read_bytes()
    result = obj.dispatch('view_xlsx', {'path':'input/book.xlsx', 'find':'unit cost'})
    assert result['matches'] == [
        {'sheet':'Main', 'cell':'B2', 'value':'Unit Cost'},
        {'sheet':'Main', 'cell':'B6', 'value':'UNIT COST'},
        {'sheet':'Other', 'cell':'A1', 'value':'Unit Cost'}]
    assert result['complete'] is True
    assert result['workbook_version'] == 'workbook_v1'
    assert p.read_bytes() == before
    assert not obj.native_available


@pytest.mark.parametrize('query,coords', [('STRASSE',['J1']), ('成本',['L1']),
    ('a.b',['M1']), ('missing',[]), ('0',[]), ('#REF!',[]), ('Market Share',['D9'])])
def test_literal_unicode_numeric_error_merge_semantics(obj, query, coords):
    result = obj.view_xlsx('input/book.xlsx', sheet='Main', find=query)
    assert [x['cell'] for x in result['matches']] == coords
    assert result['complete'] is True


def test_scoped_find_then_normal_matrix_retains_blank_zero_false(obj):
    result = obj.view_xlsx('input/book.xlsx', find='cost', sheet='Main', address='A1:E4')
    assert [x['cell'] for x in result['matches']] == ['B2']
    matrix = obj.view_xlsx('input/book.xlsx', sheet='Main', address='B2:E2')
    assert matrix['values'] == [['Unit Cost',0,False,None]]
    assert 'matches' not in matrix and 'find' not in matrix
    result = obj.view_xlsx('input/book.xlsx', find='Beginning Market Share')
    m = result['matches'][0]
    matrix = obj.view_xlsx('input/book.xlsx', sheet=m['sheet'], address='D9:H9')
    assert matrix['values'] == [['Beginning Market Share',.315,None,None,None]]


@pytest.mark.parametrize('kwargs', [
    {'find':''}, {'find':' '}, {'find':'x'*161}, {'find':3}, {'mode':'find'},
    {'find':'cost','mode':'content'}, {'find':'cost','mode':'list'},
    {'find':'cost','formulas':False}, {'find':'cost','address':'A1:B3'},
    {'find':'cost','sheet':'Missing'}, {'find':'cost','sheet':1},
    {'find':'cost','sheet':'Main','address':'B2:A1'},
])
def test_invalid_find_is_request_rejection(obj, kwargs):
    result = obj.dispatch('view_xlsx', {'path':'input/book.xlsx', **kwargs})
    assert result['status'] == 'rejected'
    assert 'matches' not in result


def test_disabled_helpers_reject_without_new_files(obj):
    obj.label_locator = obj.named_scripts = False
    before = sorted(p.name for p in (obj.root/'work').iterdir())
    assert obj.dispatch('view_xlsx', {'path':'input/book.xlsx','find':'cost'})['status'] == 'rejected'
    assert obj.dispatch('run_python', {'code':'print(1)','save_as':'work/a.py'})['status'] == 'rejected'
    assert before == sorted(p.name for p in (obj.root/'work').iterdir())


def test_scan_limit_is_not_an_absence_claim(obj, monkeypatch):
    monkeypatch.setattr(locator, 'MAX_CELLS', 1)
    r = obj.view_xlsx('input/book.xlsx', find='cost')
    assert r['complete'] is False and r['matches'] == []
    assert r['incomplete_scan'][0]['reason'] == 'scan_cells_limit'


def test_oversized_shared_metadata_reports_unknown_without_opening_reader(tmp_path, monkeypatch):
    path = tmp_path/'huge.xlsx'
    with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('xl/sharedStrings.xml', ' '* (8*1024*1024+1))
    reader = Mock(side_effect=AssertionError('Oversized metadata opened'))
    monkeypatch.setattr(locator,'StreamingWorkbook',reader)
    assert locator.locate_labels(path,'cost') == {
        'status':'unavailable','reason':'locator_metadata_limit','complete':False}
    assert reader.call_count == 0


def test_exactly_ten_matches_can_still_be_complete(obj):
    wb = Workbook()
    for i in range(1,11):
        wb.active.cell(i,1,'label')
    path = obj.root/'work/ten.xlsx'
    wb.save(path)
    r = obj.view_xlsx('work/ten.xlsx', find='label')
    assert len(r['matches']) == 10 and r['complete']
    wb.active['A11'] = 'label'
    wb.save(path)
    r = obj.view_xlsx('work/ten.xlsx', find='label')
    assert len(r['matches']) == 10 and not r['complete']
    assert r['incomplete_scan'][0]['reason'] == 'match_limit'


def test_long_match_uses_existing_lossless_continuation(obj):
    wb = Workbook()
    value = 'target '+ 'long literal '*1700
    wb.active['A1'] = value
    wb.save(obj.root/'work/long.xlsx')
    r = obj.view_xlsx('work/long.xlsx', find='target')
    assert r['complete'] is False and r['handle']
    saved = json.loads(obj._logs[r['handle']].read_text(encoding='utf8'))
    assert saved['complete'] is True
    assert saved['matches'][0]['value'] == value


@pytest.mark.parametrize('limit_name,limit,reason', [
    ('MAX_MATCHES',1,'match_limit'), ('MAX_SHEET_BYTES',1,'sheet_xml_limit'),
    ('MAX_SCAN_BYTES',1,'scan_bytes_limit')])
def test_other_bounds_report_incomplete(obj, monkeypatch, limit_name, limit, reason):
    monkeypatch.setattr(locator, limit_name, limit)
    r = obj.view_xlsx('input/book.xlsx', find='cost')
    assert r['complete'] is False
    assert r['incomplete_scan'][0]['reason'] == reason


def test_no_stale_index_after_workbook_edit(obj):
    source = obj.root/'input/book.xlsx'
    target = obj.root/'work/edited.xlsx'
    target.write_bytes(source.read_bytes())
    a = obj.view_xlsx('work/edited.xlsx', find='cost')
    wb = load_workbook(target)
    wb['Main']['B2'] = 'Revenue'
    wb.save(target)
    wb.close()
    b = obj.view_xlsx('work/edited.xlsx', find='cost')
    assert len(a['matches']) == 3 and len(b['matches']) == 2
    assert a['workbook_version'] != b['workbook_version']


def test_cell_literals_are_not_runtime_path_rewritten(obj):
    target = obj.root/'work/paths.xlsx'
    wb = Workbook()
    literal = str(obj.root/'work/cost.xlsx')
    wb.active['A1'] = literal
    wb.save(target)
    r = obj.view_xlsx('work/paths.xlsx', find='cost')
    assert r['matches'][0]['value'] == literal


def test_mutating_source_invalidates_find(obj, monkeypatch):
    original = locator.locate_labels
    def mutation(source, *a, **kw):
        r = original(source, *a, **kw)
        source.write_bytes(source.read_bytes()+b'changed')
        return r
    monkeypatch.setattr(locator,'locate_labels',mutation)
    r = obj.view_xlsx('input/book.xlsx', find='cost')
    assert r == {'status':'unavailable','reason':'source_changed'}


@pytest.mark.parametrize('kwargs', [
    {'save_as':'input/a.py','code':'print(1)'}, {'save_as':'../a.py','code':'print(1)'},
    {'save_as':'work/a.txt','code':'print(1)'}, {'save_as':'work/no/a.py','code':'print(1)'},
    {'save_as':'work/a.py','script':'work/b.py'}, {'save_as':True,'code':'print(1)'},
    {'save_as':'work/a.py','code':'print('},
])
def test_invalid_save_as_never_executes(obj, monkeypatch, kwargs):
    execute = Mock(side_effect=AssertionError('Invalid request executed'))
    monkeypatch.setattr(workspace,'run_workspace_python',execute)
    result = obj.dispatch('run_python', kwargs)
    assert result['status'] == 'rejected'
    assert execute.call_count == 0
    assert not (obj.root/'work/a.py').exists()


def test_existing_script_never_overwritten(obj, monkeypatch):
    p = obj.root/'work/a.py'
    p.write_text('print(7)',encoding='utf8')
    execute = Mock(side_effect=AssertionError('Invalid request executed'))
    monkeypatch.setattr(workspace,'run_workspace_python',execute)
    r = obj.dispatch('run_python', {'code':'print(8)','save_as':'work/a.py'})
    assert r['status'] == 'rejected' and p.read_text() == 'print(7)'
    assert execute.call_count == 0


def test_real_named_script_runs_once_and_reuses_after_explicit_edit(obj):
    code = "from pathlib import Path\np=Path('work/count.txt')\np.write_text(str(int(p.read_text())+1) if p.exists() else '1')\nprint(p.read_text())"
    r = obj.run_python(code=code, save_as='work/count.py')
    assert r['execution']['ok'] and r['execution']['stdout'].strip() == '1'
    assert r['execution']['script'] == 'work/count.py'
    assert (obj.root/'work/count.txt').read_text() == '1'
    r = obj.run_python(script='work/count.py')
    assert r['execution']['ok'] and r['execution']['stdout'].strip() == '2'
    assert 'script' not in r['execution']  # no repeated metadata on ordinary calls
    script = obj.root/'work/count.py'
    script.write_text(code.replace('+1','+3'),encoding='utf8')
    r = obj.run_python(script='work/count.py')
    assert r['execution']['stdout'].strip() == '5'
    assert not r['submitted']


def test_failed_execution_keeps_script_and_does_not_retry(obj):
    code = "from pathlib import Path\np=Path('work/once.txt')\np.write_text('once')\nraise ValueError('expected')"
    r = obj.run_python(code=code, save_as='work/fail.py')
    assert r['execution']['ok'] is False
    assert r['execution']['script'] == 'work/fail.py'
    assert r['workspace_state'] == 'may_contain_partial_files'
    assert (obj.root/'work/fail.py').read_text() == code
    assert 'expected' in r['execution']['stderr']
    assert not r['submitted']


def test_helper_flags_only_add_their_declared_fields():
    for precise in (False, True):
        baseline_system, baseline_tools = controller.model_surface(precise)
        original = json.loads(json.dumps(baseline_tools))
        assert controller.model_surface(precise, label_locator=False, named_scripts=False) == (baseline_system, baseline_tools)
        system, tools = controller.model_surface(precise, label_locator=True, named_scripts=True)
        assert system == baseline_system and set(tools) == set(baseline_tools)
        for name, (description, fields) in baseline_tools.items():
            assert tools[name][0] == description
            if name == 'view_xlsx':
                assert tools[name][1][:-1] == fields and tools[name][1][-1][0] == 'find'
            elif name == 'run_python':
                assert tools[name][1][:-1] == fields and tools[name][1][-1][0] == 'save_as'
            else:
                assert tools[name] == baseline_tools[name]
        assert json.loads(json.dumps(baseline_tools)) == original
        assert controller.model_surface(precise) == (baseline_system, baseline_tools)


def test_provider_schema_and_continuation_binding(obj):
    cfg = ProcessingClaudeSDKConfig(swe_label_locator=True, swe_named_scripts=True)
    actual = controller.make_config(obj,cfg)
    tools = {t['function']['name']:t['function']['parameters'] for t in actual.tools.tools}
    for name, kwargs in [('view_xlsx',{'path':'input/book.xlsx','find':'cost'}),
                          ('run_python',{'code':'print(1)','save_as':'work/a.py'})]:
        Draft202012Validator(tools[name]).validate(kwargs)
    for name, kwargs in [('view_xlsx',{'path':'input/book.xlsx','find':'cost','mode':'list'}),
                          ('view_xlsx',{'path':'input/book.xlsx','find':'cost','address':'A1'}),
                          ('run_python',{'script':'work/a.py','save_as':'work/b.py'})]:
        with pytest.raises(ValidationError):
            Draft202012Validator(tools[name]).validate(kwargs)
    binding = controller.continuation_binding(obj.task,cfg)
    assert binding['label_locator'] and binding['named_scripts']
    cfg.swe_label_locator = cfg.swe_named_scripts = False
    binding = controller.continuation_binding(obj.task,cfg)
    assert 'label_locator' not in binding and 'named_scripts' not in binding


@pytest.mark.parametrize('name', ['swe_label_locator','swe_named_scripts'])
def test_invalid_operator_flags_are_rejected_before_paid_preflight(name):
    config = ProcessingClaudeSDKConfig(swe_offline_actions=[])
    setattr(config,name,'true')
    with pytest.raises(ValueError, match=name):
        controller.preflight(config)


def test_public_entry_find_save_edit_execute_and_submit_offline(tmp_path):
    from tableflow.processing import ProcessingClaudeSDKEntry, OutputArtifactContract
    source = tmp_path/'input.xlsx'
    wb = Workbook()
    wb.active['B2'] = 'Unit Cost'
    wb.active['C2'] = 3
    wb.save(source)
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    code = ('from openpyxl import load_workbook\nfrom pathlib import Path\n'
            'wb=load_workbook("input/input.xlsx",read_only=True)\n'
            'value=wb.active["C2"].value\nwb.close()\n'
            'Path("output/result.csv").write_text("cost\\n"+str(value*2)+"\\n")')
    edit = ('from pathlib import Path\np=Path("work/process.py")\n'
            's=p.read_text(); assert s.count("value*2")==1\n'
            'p.write_text(s.replace("value*2","value*3"))')
    cfg = ProcessingClaudeSDKConfig(output_root=tmp_path/'runs', swe_native_excel=False,
        swe_label_locator=True, swe_named_scripts=True, swe_offline_actions=[
            {'tool':'view_xlsx','arguments':{'path':'input/input.xlsx','find':'Unit Cost'}},
            {'tool':'view_xlsx','arguments':{'path':'input/input.xlsx','address':'B2:D2'}},
            {'tool':'run_python','arguments':{'code':code,'save_as':'work/process.py'}},
            {'tool':'run_python','arguments':{'code':edit}},
            {'tool':'run_python','arguments':{'script':'work/process.py'}},
            {'tool':'submit','arguments':{'paths':['output/result.csv']}},
        ])
    result = ProcessingClaudeSDKEntry(cfg).run_task(ProcessingTask('Multiply Unit Cost by three.',[source],
        tmp_path/'delivery',output_artifact_contract=OutputArtifactContract('csv',('result.csv',))))
    assert result.success and result.task_outcome['submitted']
    assert not result.task_outcome['recovered_submission']
    assert Path(result.selected_artifacts[0]).read_text() == 'cost\n9\n'
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    calls = json.loads((Path(result.run_dir)/'private/calls.json').read_text(encoding='utf8'))
    assert all(c['paid'] is False for c in calls)
    req = json.loads((Path(result.run_dir)/'private/model-request-2.json').read_text(encoding='utf8'))
    observation = next(json.loads(m['content']) for m in req['messages'] if m.get('role')=='tool')
    assert observation['matches'] == [{'sheet':'Sheet','cell':'B2','value':'Unit Cost'}]
