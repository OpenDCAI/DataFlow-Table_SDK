"""Fact-preserving public projection and saved-output retrieval, no API/Excel."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator

from tableflow.processing.runtime.swe_workspace import (
    WorkspaceOwner, WorkspaceRequestError, STDOUT_WINDOW_CHARS,
    MAX_OBSERVATION_CHARS, digest, saved_literal_positions,
)
from tableflow.processing.runtime.workbook_contract import (
    WORKBOOK_PARAMETER_CONTRACTS, native_method_contract, workbook_operation_schema,
)


@pytest.fixture
def owner(tmp_path):
    obj = WorkspaceOwner.__new__(WorkspaceOwner)
    obj.root = tmp_path / 'workspace'; obj.root.mkdir()
    obj.private = tmp_path / 'private'; obj.private.mkdir()
    obj.originals = {}; obj.inputs = []; obj._logs = {}; obj._calculations = {}
    obj.precise_queries = False
    return obj


def receipt(ops, event=None):
    return {'status': 'ok', 'committed': True, 'candidate_id': 'c1',
            'path': 'work/result.xlsx', 'workbook_sha256': 'a'*64,
            'operations': ops, 'execution': {'ok': True, 'returncode': 0,
                'stdout': '', 'stderr': '', 'event': event or {
                    'state': 'completed', 'cause': {'kind': 'process_exit'},
                    'effects': [{'effect': 'workbook_saved'}]}}}


def test_success_chronology_and_coordinate_facts(owner):
    raw = receipt([
        {'method': 'write', 'operation_index': 0, 'result': {'changed_ranges': [{'sheet': 'S','range': 'C9:D10'}], 'cells': 4}},
        {'method': 'read', 'operation_index': 1, 'source': 'work/result.xlsx',
         'sheet': 'S', 'address': 'C9:D10', 'view': 'values',
         'result': [[0, False], ['', None]]},
    ])
    before = json.dumps(raw, sort_keys=True)
    public = owner.model_view(raw)
    assert [o['method'] for o in public['operations']] == ['write', 'read']
    assert public['operations'][1]['result']['cells'] == [['C9',0],['D9',False],['C10',''],['D10',None]]
    assert public['operations'][0]['result'] == raw['operations'][0]['result']
    assert public['candidate_id'] == 'c1' and public['workbook_version'] == 'workbook_v1'
    assert 'workbook_sha256' not in public
    assert public['committed'] is True
    assert 'execution' not in public
    assert owner._logs  # Full execution evidence remains retrievable privately.
    assert json.dumps(raw, sort_keys=True) == before
    assert owner.model_view(public) == public


def test_failure_and_nominal_success_warning_stay_visible(owner):
    event = {'state':'failed','code':'COM_OPEN_FAILED','partial_effects':['write'],
             'retry_safe':False,'exception':{'message':'Workbooks.Open failed','hresult':-1}}
    raw = receipt([], event); raw['status']='failed'; raw['committed']=False
    raw['execution']['ok']=False; raw['execution']['returncode']=1
    raw['error']={'code':'native_failed','message':'draft not published'}
    public=owner.model_view(raw)
    assert public['execution']['event']==event and public['error']==raw['error']
    assert public['committed'] is False and public['execution']['returncode']==1
    raw=receipt([],{'state':'completed','warnings':['cleanup incomplete'],'capture_complete':False})
    public=owner.model_view(raw)
    assert public['execution']['diagnostic_cursor']
    assert len(public['execution']['diagnostic_alerts'])==2


def test_python_success_keeps_marker_but_drops_false_transport_defaults(owner):
    raw={'execution':{'ok':True,'returncode':0,'stdout':'','stderr':'',
        'stdout_truncated':False,'stderr_truncated':False,'event':{}},
        'workspace_state':'working','submitted':False}
    public=owner.model_view(raw)
    assert public['execution']=={'ok':True}
    assert public['workspace_state']=='working' and public['submitted'] is False


def test_calculation_success_is_compact_and_full_diagnostics_are_retrievable(owner):
    raw=receipt([{'method':'calculate','operation_index':0}])
    raw['calculation']={'status':'available','engine':'microsoft_excel','processed':1,
        'calculation_method':'automatic','failures':[],'lifecycle_failures':[],
        'cleanup':{'confirmed':True},'startup_method':'owned_excel',
        'items':[{'file':'result.xlsx','ok':True,'saved':True,'calculation':{
            'calculation_method':'automatic','effective_calculation_method':'automatic',
            'calculation_state':0,'completion_basis':'xl_done','explicit_pass_returned':False,
            'background_work_absent':False,'iteration_convergence':'not_applicable',
            'iteration_enabled':False,'calculation_settings':{'status':'explicit',
                'iteration_enabled':False,'iteration_count':100,'iteration_delta':.001},
            'circular_reference':{'status':'not_reported',
                'coverage':'excel_first_reference_per_sheet','sheets_checked':4}}}]}
    public=owner.model_view(raw); calculation=public['calculation']
    assert calculation['status']=='available' and 'engine' not in calculation and 'processed' not in calculation
    assert calculation['items']==[{'file':'result.xlsx','calculation':{
        'background_work_absent':False,'iteration_enabled':False,
        'circular_reference':{'status':'not_reported'}}}]
    cursor=calculation['details_cursor']
    assert json.loads(owner.observe(cursor=cursor)['text'])==raw['calculation']
    assert owner.model_view(public)==public


def test_recovered_excel_failure_is_auditable_not_a_new_failure_to_fix(owner):
    history=[{'reason':'transient_excel_com','original_failure':{'error':'RPC disconnected'},'retry_ok':True}]
    raw=receipt([{'method':'calculate','operation_index':0}])
    raw['calculation']={'status':'available','engine':'microsoft_excel','processed':1,
        'failures':[],'lifecycle_failures':[],'cleanup':{'confirmed':True},
        'items':[],'copy_recovery_events':history,
        'copy_recovery_attempts':[{'attempt':0,'report':{'stderr_tail':'old failure'}},
                                  {'attempt':1,'report':{'ok':True,'com_retry_count':2}}]}
    visible=owner.model_view(raw)['calculation']
    assert visible['infrastructure_recovered'] is True and 'copy_recovery_events' not in visible
    assert 'copy_recovery_attempts' not in visible
    diagnostic=json.loads(owner.observe(cursor=visible['details_cursor'])['text'])
    assert diagnostic['copy_recovery_events']==history
    assert diagnostic['copy_recovery_attempts']==raw['calculation']['copy_recovery_attempts']
    raw['status']='blocked';raw['calculation']['status']='failed'
    raw['calculation']['failures'] = [{'stage': 'open', 'error': 'Final Excel open failed'}]
    failed = owner.model_view(raw)['calculation']
    assert failed['status'] == 'failed' and 'infrastructure_recovered' not in failed
    saved = json.loads(owner.observe(cursor=failed['details_cursor'])['text'])
    assert saved['copy_recovery_events'] == history
    assert saved['copy_recovery_attempts'] == raw['calculation']['copy_recovery_attempts']


def test_calculation_nondefaults_and_cycles_are_never_hidden(owner):
    raw=receipt([{'method':'calculate','operation_index':0}])
    detail={'calculation_method':'automatic','effective_calculation_method':'full',
        'calculation_state':0,'completion_basis':'xl_done','explicit_pass_returned':True,
        'background_work_absent':False,'iteration_convergence':'not_asserted',
        'iteration_enabled':True,'calculation_settings':{'status':'explicit',
            'iteration_enabled':True,'iteration_count':100,'iteration_delta':.001},
        'circular_reference':{'status':'detected','cells':[{'sheet':'S','address':'$A$1'}]}}
    raw['calculation']={'status':'available','engine':'microsoft_excel','processed':1,
        'calculation_method':'automatic','failures':[],'lifecycle_failures':[],
        'cleanup':{'confirmed':True},'items':[{'file':'result.xlsx','ok':True,
            'saved':True,'calculation':detail}]}
    public=owner.model_view(raw); visible=public['calculation']['items'][0]['calculation']
    assert visible['effective_calculation_method']=='full'
    assert visible['explicit_pass_returned'] is True
    assert visible['background_work_absent'] is False
    assert visible['iteration_enabled'] is True
    assert visible['iteration_convergence']=='not_asserted'
    assert visible['calculation_settings']==detail['calculation_settings']
    assert visible['circular_reference']==detail['circular_reference']
    assert 'calculation_state' not in visible and 'completion_basis' not in visible
    assert public['calculation']['details_cursor']
    assert owner.model_view(public)==public


def test_calculation_failure_is_not_compacted(owner):
    raw=receipt([{'method':'calculate','operation_index':0}])
    report={'status':'unavailable','engine':'microsoft_excel','processed':0,
        'failures':[{'stage':'open','error':'Workbooks.Open failed'}],
        'lifecycle_failures':[{'stage':'cleanup','confirmed':False}],
        'cleanup':{'confirmed':False},'items':[]}
    raw['calculation']=report
    assert owner.model_view(raw)['calculation']==report


def focus_receipt():
    raw=receipt([
        {'method':'calculate','operation_index':0},
        {'method':'read','operation_index':1,'source':'work/result.xlsx','sheet':'S',
         'address':'C9:D10','view':'values','workbook_sha256':'a'*64,
         'value_source':'calculated_copy',
         'result':[[1,2],[3,4]]},
    ])
    raw['checks']={'focus':{'status':'available','value_source':'calculated_copy',
        'workbook_sha256':'a'*64,'regions':[{'sheet':'S','address':'D10','values':[[4]],'formula_count':1}]}}
    return raw


def test_focus_dedup_is_exact_version_bound_and_reversible(owner):
    raw=focus_receipt(); public=owner.model_view(raw)
    region=public['checks']['focus']['regions'][0]
    assert region['values_from']=='/operations/1/result' and 'values' not in region
    assert region['formula_count']==1 and region['value_sources']==['calculate.focus_cells','read']
    assert raw['checks']['focus']['regions'][0]['values']==[[4]]
    assert json.loads((owner.private/'projection_audit.jsonl').read_text())['focus_values_deduplicated']==1
    assert owner.model_view(public)==public


@pytest.mark.parametrize('change', ['hash','source','view','state','read_state','order','value','type','missing_hash'])
def test_focus_never_merges_different_facts(owner,change):
    raw=focus_receipt(); op=raw['operations'][1]
    if change=='hash':op['workbook_sha256']='b'*64
    elif change=='source':op['source']='work/other.xlsx'
    elif change=='view':op['view']='formulas'
    elif change=='state':raw['checks']['focus']['value_source']='saved_values_cache_unverified'
    elif change=='read_state':op['value_source']='saved_values_cache_unverified'
    elif change=='order':op['operation_index']=-1
    elif change=='value':op['result'][1][1]=5
    elif change=='type':op['result'][1][1]=4.0
    else:op.pop('workbook_sha256')
    assert owner.model_view(raw)['checks']['focus']['regions'][0]['values']==[[4]]


def test_literals_formulas_and_raw_matrices_are_not_rewritten(owner):
    text=str(owner.root/'literal.xlsx')
    raw=receipt([{'method':'read','sheet':'S','address':'A1:B1','view':'formulas',
                 'result':[['="'+text+'"',text]]}])
    public=owner.model_view(raw)
    assert public['operations'][0]['result']['cells'][0][1]==raw['operations'][0]['result'][0][0]
    raw['read_encoding']='raw'
    assert owner.model_view(raw)['operations'][0]['result']==raw['operations'][0]['result']


@pytest.mark.parametrize('size',[0,9999,10001,29999,30000,30001,250000])
def test_stdout_window_and_private_hash(owner,tmp_path,size):
    folder=tmp_path/str(size);folder.mkdir()
    text=('中🙂\r\n'*((size+3)//4))[:size]
    (folder/'stdout.log').write_text(text,encoding='utf8',newline='')
    (folder/'stderr.log').write_text('',encoding='utf8')
    fingerprint=digest(folder/'stdout.log')
    result=owner._capture_receipt(SimpleNamespace(returncode=0),folder)
    execution=result['execution']
    assert execution['stdout_truncated']==(size>STDOUT_WINDOW_CHARS)
    if size<=STDOUT_WINDOW_CHARS:
        assert execution['stdout']==text and 'stdout_continuation' not in execution
    else:
        continuation=execution['stdout_continuation']
        assert continuation['characters']==len(text) and continuation['sha256']==fingerprint
        half = STDOUT_WINDOW_CHARS // 2
        assert execution['stdout'].startswith(text[:half]) and execution['stdout'].endswith(text[-half:])
        assert owner.observe(cursor=continuation['handle'], offset=15_000)['text'] == \
            text[15_000:15_000 + STDOUT_WINDOW_CHARS]
    assert len(json.dumps(result,ensure_ascii=True))<MAX_OBSERVATION_CHARS
    assert digest(folder/'stdout.log')==fingerprint


def test_literal_search_and_offset_never_execute(owner):
    text='head標籤'+('x'*25000)+'middle標籤'+('y'*20000)+'tail標籤'
    path=owner.private/'stdout.log';path.write_text(text,encoding='utf8')
    owner._logs['log_output']=path;owner._sdk=Mock(side_effect=AssertionError('No workbook query'))
    result=owner.observe(cursor='log_output',find='標籤')
    assert [x['offset'] for x in result['matches']]==[text.index('標籤'),text.index('標籤',10),text.rindex('標籤')]
    assert result['complete'] and result['next_cursor'] is None
    assert owner.observe(cursor='log_output',offset=25000,limit=30)['text']==text[25000:25030]
    for args in ({'cursor':'log_output','offset':True},{'cursor':'log_output','find':''},
                 {'cursor':'log_output','limit':30001},{'cursor':'old-sdk-cursor','find':'x'}):
        with pytest.raises(WorkspaceRequestError):owner.observe(**args)
    assert owner._sdk.call_count==0


def test_streaming_search_boundaries_and_continuation(owner):
    text='x'*8191+'needle'+'x'*8190+'needle'+(' needle'*50)
    path=owner.private/'search.log';path.write_text(text,encoding='utf8');owner._logs['log_search']=path
    positions,total=saved_literal_positions(path,'needle',0)
    assert positions[:2]==[8191,16387] and total==len(text)
    seen=[];cursor='log_search'
    while cursor:
        result=owner.observe(cursor=cursor,find='needle',limit=300)
        seen.extend(x['offset'] for x in result['matches']);cursor=result['next_cursor']
    assert len(seen)==52 and len(set(seen))==52


def test_method_help_cache_and_same_registry(owner):
    owner._sdk=Mock(return_value={'method':'chart','example':'Advanced chart example'})
    first=owner.help('native','chart');second=owner.help('native','chart')
    assert first['accepted_parameters']==sorted(WORKBOOK_PARAMETER_CONTRACTS['chart'][0])
    assert second['already_shown'] and owner._sdk.call_count==1
    recovered=json.loads(owner.observe(cursor=second['full_help_cursor'])['text'])
    assert recovered==first
    for method,(allowed,required) in WORKBOOK_PARAMETER_CONTRACTS.items():
        contract=native_method_contract(method)
        assert set(contract['required_parameters'])==required and set(contract['accepted_parameters'])==allowed
        assert all(k in contract['signature'] for k in required)


def test_saved_output_and_help_survive_checkpoint(tmp_path):
    from openpyxl import Workbook
    from tableflow.processing import ProcessingTask
    source=tmp_path/'input.xlsx';Workbook().save(source)
    task=ProcessingTask('Edit.',[source],tmp_path/'delivered')
    original=WorkspaceOwner(task,tmp_path/'original')
    restored=WorkspaceOwner(task,tmp_path/'restored')
    try:
        path=original.private/'stdout.log';path.write_text('head\nneedle\ntail',encoding='utf8',newline='')
        original._logs['log_capture']=path
        original._sdk=Mock(return_value={'method':'format','signature':'format(sheet,address,**parameters)',
            'documentation':'Only selected formatting properties are changed.'})
        first=original.help('native','format')
        assert first['signature']=='format(sheet,address,**parameters)'
        original.save_recovery_state()
        restored.restore_recovery_state(original.run_dir)
        restored._sdk=Mock(side_effect=AssertionError('Cached help must not requery'))
        assert restored.observe(cursor='log_capture',find='needle')['matches'][0]['offset']==5
        second=restored.help('native','format')
        assert second['already_shown']
        saved=json.loads(restored.observe(cursor=second['full_help_cursor'])['text'])
        assert saved['bridge_signature']==first['bridge_signature']
        assert restored._sdk.call_count==0
        assert not list((restored.root/'output').iterdir())
    finally:
        original.close();restored.close()


@pytest.mark.parametrize('method,args',[
    ('sheets',{}),('read',{'sheet':'S','address':'A1'}),
    ('write',{'sheet':'S','address':'A1','matrix':[[1]]}),
    ('format',{'sheet':'S','address':'A1','bold':True}),
    ('filter',{'sheet':'S','address':'A1:C9','field':1,'criteria':'>0'}),
    ('chart',{'sheet':'S','name':'c','kind':'line','series':[{'sheet':'S','x':'A2:A9','y':'B2:B9'}]}),
    ('pivot',{'sheet':'S','name':'p','source_sheet':'S','source_range':'A1:C9','destination':'E1','rows':['City'],'values':[{'field':'Sales','aggregate':'sum'}]}),
    ('copy_range',{'sheet':'S','address':'A1','to_sheet':'T','to_address':'B1'}),
    ('add_sheet',{'name':'T','position':2}),('objects',{'sheet':'S'}),
    ('edit_axis',{'sheet':'S','axis':'row','action':'insert','index':3}),
    ('update_chart',{'sheet':'S','name':'c','title':'Updated'}),
    ('chart_info',{'sheet':'S','name':'c'}),
    ('format_info',{'sheet':'S','address':'A1'}),
])
def test_common_contracts_remain_callable_without_help(method,args):
    schema=workbook_operation_schema([method])
    Draft202012Validator(schema).validate({'method':method,'arguments':args})
    invalid=copy.deepcopy(args);invalid['unknown_option']=True
    assert list(Draft202012Validator(schema).iter_errors({'method':method,'arguments':invalid}))
