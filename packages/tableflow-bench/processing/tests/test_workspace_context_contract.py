"""Offline provider-boundary contracts. No model requests or Excel execution."""
import copy
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from tableflow.processing import ProcessingTask, ProcessingClaudeSDKConfig
from tableflow.processing.agents import swe_controller as controller
from tableflow.processing.agents.swe_responses import ResponsesCompletion
from tableflow.processing.runtime import swe_workspace as workspace


@pytest.fixture(autouse=True)
def no_network_or_paid(monkeypatch):
    monkeypatch.setenv('DF_PROCESSING_ALLOW_PAID', '0')
    def reject(*args, **kwargs):
        raise AssertionError('Network requests are forbidden in this audit')
    monkeypatch.setattr(socket.socket, 'connect', reject)
    monkeypatch.setattr(socket.socket, 'connect_ex', reject)


@pytest.fixture
def owner(tmp_path):
    source = tmp_path / 'input.csv'
    source.write_text('x\n1\n', encoding='utf8')
    task = ProcessingTask('Set x to 2.', [source], tmp_path / 'delivered')
    obj = workspace.WorkspaceOwner(task, tmp_path / 'owner', native_enabled=False)
    try:
        yield obj
    finally:
        obj.close()


def config(**kwargs):
    return ProcessingClaudeSDKConfig(api_key='offline-not-a-credential',
        base_url='http://127.0.0.1:1', swe_allow_paid=False, **kwargs)


def native_result(value='data'):
    return {'execution': {'ok': True, 'returncode': 0}, 'committed': True,
            'submitted': False, 'path': 'work/result.xlsx', 'workbook_sha256': 'a'*64,
            'operations': [{'method': 'read', 'operation_index': 0, 'source': 'work/result.xlsx',
                'sheet': 'S', 'address': 'A1:D1', 'view': 'values',
                'value_source': 'calculated_copy', 'workbook_sha256': 'a'*64,
                'result': [[value, 0, False, None]]}]}


def test_metadata_is_not_cell_data(owner):
    raw = native_result({'sha256': 'b'*64, 'workbook_sha256': 'c'*64})
    before = copy.deepcopy(raw)
    public = owner.model_view(raw)
    assert 'a'*64 not in json.dumps(public)
    assert public['workbook_version'] == public['operations'][0]['workbook_version'] == 'workbook_v1'
    cells = public['operations'][0]['result']['cells']
    assert cells[0][1] == raw['operations'][0]['result'][0][0]
    assert cells[1:] == [['B1', 0], ['C1', False], ['D1', None]]
    assert raw == before and owner.model_view(public) == public
    other = owner.model_view({'status': 'available', 'workbook_sha256': 'd'*64})
    assert other['workbook_version'] != public['workbook_version']
    assert owner.model_view(raw)['workbook_version'] == public['workbook_version']


def test_paged_native_receipt_preserves_commit_and_all_values(owner):
    raw = native_result('needle' + '中🙂'*15000)
    first = owner._snapshot_delivery(raw, native_receipt=True)
    public = owner.model_view(first)
    assert public['committed'] is True and public['submitted'] is False
    assert 'snapshot_sha256' not in public and 'a'*64 not in json.dumps(public)
    text = ''; cursor = public['handle']
    while cursor:
        page = owner.observe(cursor=cursor)
        text += page['text']; cursor = page['next_cursor']
    recovered = json.loads(text)
    assert recovered['operations'][0]['result']['cells'][0][1] == raw['operations'][0]['result'][0][0]
    assert 'a'*64 not in text
    assert owner.observe(cursor=public['handle'], find='needle')['matches']
    raw_files = list(owner.private.glob('native-receipt-raw-*.json'))
    assert any(json.loads(p.read_text(encoding='utf8')) == raw for p in raw_files)


def test_large_saved_result_without_top_hash_does_not_fail(owner):
    raw = native_result('x'*20000)
    raw.pop('workbook_sha256')
    first = owner._snapshot_delivery(raw)
    assert first['committed'] and first['handle'] and first['complete'] is False


def test_continuation_hashes_stay_private(owner):
    path = owner.private / 'sample.log'; path.write_text('needle', encoding='utf8')
    owner._logs['log_sample'] = path
    raw = owner.observe(cursor='log_sample', find='needle')
    public = owner.model_view(raw)
    assert 'sha256' in raw and 'sha256' not in public
    assert public['matches'] == raw['matches'] and public['handle'] == raw['handle']


def test_public_versions_survive_workspace_checkpoint(owner, tmp_path):
    label = owner.model_view(native_result())['workbook_version']
    owner.save_recovery_state()
    restored = workspace.WorkspaceOwner(owner.task, tmp_path / 'restored', native_enabled=False)
    try:
        restored.restore_recovery_state(owner.run_dir)
        assert restored.model_view(native_result())['workbook_version'] == label
        assert restored.model_view({'workbook_sha256': 'b'*64})['workbook_version'] == 'workbook_v2'
    finally:
        restored.close()


def test_internal_dedup_still_uses_verified_versions(owner):
    op = native_result()['operations'][0]
    # A snapshot can already have crossed the presentation boundary internally.
    snapshot = owner.model_view({'path': 'work/result.xlsx', 'workbook_sha256': 'a'*64,
        'value_source': 'calculated_copy', 'regions': [{'sheet': 'S', 'address': 'A1:D1',
            'values': [['data', 0, False, None]]}]})
    payload = {'operations': [op], 'readback': [snapshot]}
    owner._deduplicate_readback(payload, [{'method': 'read', 'arguments': {}}])
    assert payload['readback'][0]['regions'][0]['values_from'] == '/operations/0/result'
    assert 'values' not in payload['readback'][0]['regions'][0]


def test_optional_observation_failure_does_not_erase_execution(owner, monkeypatch):
    owner.precise_queries = True
    calls = []
    def execute(**kwargs):
        calls.append(kwargs)
        folder = kwargs['execution_dir']; folder.mkdir(parents=True)
        (folder/'stdout.log').write_text('program completed', encoding='utf8')
        (folder/'stderr.log').write_text('', encoding='utf8')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(workspace, 'run_workspace_python', execute)
    def missing(**kwargs):
        raise workspace.WorkspaceRequestError('requested output does not exist')
    monkeypatch.setattr(owner, 'observe', missing)
    result = owner.run_python(code='print("completed")', observe=[{
        'kind': 'cells', 'path': 'output/missing.xlsx', 'sheet': 'S', 'cells': ['A1']}])
    assert len(calls) == 1 and result['execution']['ok'] is True
    assert result['execution']['stdout'] == 'program completed'
    assert result['requested_observation']['error']['code'] == 'invalid_request'
    assert result['submitted'] is False


def test_provider_history_contains_one_system_and_no_host_bookkeeping(owner):
    cfg = controller.make_config(owner, config())
    agent = controller.make_agent(owner, cfg)
    public = owner.model_view(native_result())
    agent.history = [
        {'agent': agent.name, 'role': 'system', 'content': controller.SYSTEM},
        {'agent': agent.name, 'role': 'user', 'content': 'Set x to 2.'},
        {'agent': agent.name, 'role': 'assistant', 'content': '',
         'thought': 'PRIVATE_TRAJECTORY_ONLY', 'action': 'PRIVATE_ACTION_ONLY',
         'tool_calls': [{'id': 'call1', 'type': 'function', 'function': {'name': 'table_native', 'arguments': '{}'}}]},
        {'agent': agent.name, 'role': 'tool', 'content': json.dumps(public), 'tool_call_ids': ['call1'],
         'extra_info': {'ledger': 'PRIVATE_LEDGER', 'sdk_sha256': 'e'*64}},
    ]
    original = copy.deepcopy(agent.history)
    wire = agent.model._history_to_messages(agent.messages)
    assert agent.history == original
    assert [m['role'] for m in wire] == ['system', 'user', 'assistant', 'tool']
    assert wire[0]['content'] == controller.SYSTEM
    for secret in ('PRIVATE_TRAJECTORY_ONLY', 'PRIVATE_ACTION_ONLY', 'PRIVATE_LEDGER', 'e'*64, 'a'*64):
        assert secret not in json.dumps(wire)
    assert 'submit_candidate' not in wire[0]['content']
    assert wire[-1]['tool_call_id'] == wire[-2]['tool_calls'][0]['id']
    # Append-only history: no rolling deletion or rewriting of previous facts.
    agent.history.append({'agent': agent.name, 'role': 'user', 'content': 'Continue.'})
    assert agent.model._history_to_messages(agent.messages)[:-1] == wire


def test_prompt_schema_help_and_runtime_contracts_agree(owner):
    owner.native_available = True  # Schema only, no native execution.
    owner.precise_queries = True
    cfg = controller.make_config(owner, config(swe_precise_queries=True))
    tools = {t['function']['name']: t['function']['parameters'] for t in cfg.tools.tools}
    assert set(tools['submit']['properties']) == {'paths'}
    for key in ('review', 'candidate_id', 'readback'):
        assert list(Draft202012Validator(tools['submit']).iter_errors({key: True}))
    diagnostics = owner.help('native', 'diagnostics')
    assert 'review' not in diagnostics['submission']
    assert 'baseline' in tools['run_python']['properties']['readback']['items']['properties']
    query = {'requests': [{'kind':'cells', 'path':'input/book.xlsx','sheet':'S','cells':['A1']}]}
    validator = Draft202012Validator(tools['table_observe'])
    validator.validate(query)
    for extra in ({'find':'x'}, {'offset':0}, {'limit':100}):
        assert list(validator.iter_errors({**query, **extra}))


def test_actual_offline_delivery_and_provider_visible_readback(tmp_path):
    from tableflow.processing import ProcessingClaudeSDKEntry, OutputArtifactContract
    from tableflow.processing.agents.model import APIModel
    source = tmp_path/'input.csv'; source.write_text('x\n1\n', encoding='utf8')
    run_config = config(output_root=tmp_path/'runs', swe_native_excel=False, swe_offline_actions=[
        {'tool':'run_python', 'arguments':{
            'code':'from openpyxl import Workbook\nw=Workbook()\nw.active.append([0,False,"text"])\nw.save("output/result.xlsx")',
            'readback':[{'path':'output/result.xlsx','sheet':'Sheet','address':'A1:C1'}]}},
        {'tool':'submit', 'arguments':{'paths':['output/result.xlsx']}},
    ])
    result = ProcessingClaudeSDKEntry(run_config).run_task(ProcessingTask('Write the requested workbook.',
        [source], tmp_path/'delivered', output_artifact_contract=OutputArtifactContract('workbook', ('result.xlsx',))))
    assert result.success and Path(result.selected_artifacts[0]).is_file()
    request = json.loads((Path(result.run_dir)/'private/model-request-2.json').read_text(encoding='utf8'))
    model = SimpleNamespace(config=SimpleNamespace(convert_system_to_user=False),
        logger=SimpleNamespace(debug=lambda *args: None))
    wire = APIModel._history_to_messages(model, request['messages'])
    assert sum(m['role']=='system' for m in wire) == 1
    visible = json.dumps(wire, ensure_ascii=False)
    assert 'workbook_sha256' not in visible and 'workbook_version' in visible
    assert 'offline-not-a-credential' not in visible and str(tmp_path) not in visible
    assert 'credits.sqlite' not in visible and 'submit_candidate' not in wire[0]['content']
    assert source.read_text(encoding='utf8') == 'x\n1\n'
    assert all(call.get('paid') is False for call in json.loads(
        (Path(result.run_dir)/'private/calls.json').read_text(encoding='utf8')))


def test_public_surface_size_report(owner):
    owner.native_available = True
    cfg = controller.make_config(owner, config())
    encoded = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(',',':')))
    metrics = {'unit':'serialized_characters_not_tokens', 'system':len(cfg.templates.system_template),
        'tools':encoded(cfg.tools.tools),
        'per_tool':{t['function']['name']:encoded(t) for t in cfg.tools.tools}}
    print('CONTEXT_SURFACE_METRICS=' + json.dumps(metrics))


def test_operator_policy_is_configurable_without_changing_defaults(owner):
    default = config()
    assert default.swe_max_calls == 50 and default.swe_max_input_tokens == 200000
    custom = config(swe_max_calls=75, swe_max_input_tokens=32000,
        swe_retry_min_seconds=1, swe_retry_max_seconds=5, swe_offline_actions=[])
    assert controller.preflight(custom)['paid'] is False
    assert controller.make_config(owner, custom).model.max_input_tokens == 32000
    assert controller.continuation_binding(owner.task, custom) != controller.continuation_binding(owner.task, default)
    with pytest.raises(TypeError): config(processing_controller='standalone')
    with pytest.raises(ValueError): config(swe_max_input_tokens=0)


def test_responses_checkpoint_preserves_reasoning_and_cache_identity(tmp_path):
    first = ResponsesCompletion(SimpleNamespace(), tmp_path/'a', client=object())
    first.outputs[('call1',)] = [{'id':'r1','type':'reasoning','encrypted_content':'opaque'},
        {'id':'fc1','type':'function_call','call_id':'call1','name':'run_python','arguments':'{}'}]
    saved = first.checkpoint()
    second = ResponsesCompletion(SimpleNamespace(), tmp_path/'b', client=object())
    assert second.prompt_cache_key != first.prompt_cache_key
    second.restore_checkpoint(saved)
    assert second.prompt_cache_key == first.prompt_cache_key
    assert second.outputs == first.outputs and second.outputs is not first.outputs
    messages = [{'role':'assistant','content':'','tool_calls':[{'id':'call1'}]},
        {'role':'tool','tool_call_id':'call1','content':'ok'}]
    assert second.input_items(messages) == first.input_items(messages)
    third = ResponsesCompletion(SimpleNamespace(), tmp_path/'c', client=object())
    old_key = third.prompt_cache_key
    third.restore_checkpoint(saved['outputs'])
    assert third.outputs == first.outputs and third.prompt_cache_key == old_key
    with pytest.raises(ValueError): third.restore_checkpoint({**saved, 'prompt_cache_key':''})


def test_published_query_help_matches_schema_and_hides_reader_abi(owner):
    import re
    from tableflow.processing.tools.tool_surface import WORKSPACE_QUERY_KINDS, workspace_query_schema
    owner.precise_queries = True
    cfg = controller.make_config(owner, config(swe_precise_queries=True))
    by_name = {t['function']['name']: t['function']['parameters'] for t in cfg.tools.tools}
    assert by_name['table_observe']['properties']['requests']['items'] == workspace_query_schema()
    texts = [cfg.templates.system_template, json.dumps(cfg.tools.tools), json.dumps(owner.help('query'))]
    from tableflow.processing.runtime.workbook_contract import WORKBOOK_PARAMETER_CONTRACTS
    for method in WORKBOOK_PARAMETER_CONTRACTS:
        if method not in owner.hidden_native_methods:
            texts.append(json.dumps(owner.help('native', method)))
    for kind in WORKSPACE_QUERY_KINDS:
        help_result = owner.help('query', kind)
        request = help_result['example']['requests'][0]
        Draft202012Validator(help_result['schema']).validate(request)
        Draft202012Validator(by_name['table_observe']).validate(help_result['example'])
        texts.append(json.dumps(help_result))
    forbidden = r'\b(?:inspect_table|inspect_workbook_cells|processing_help|investigate_python)\b|run_python\(mode=|candidate_id'
    assert not re.search(forbidden, '\n'.join(texts))
    for kind in ('files', 'table', 'rows', 'stats', 'counts', 'join_keys'):
        request = {'kind':kind,'path':'output/result.xlsx'}
        assert list(Draft202012Validator(workspace_query_schema()).iter_errors(request))
        with pytest.raises(workspace.WorkspaceRequestError): owner._validate_queries([request], exists=False)
        with pytest.raises(workspace.WorkspaceRequestError): owner.help('query', kind)


def test_query_selectors_cannot_bypass_workspace_admission(owner):
    owner.precise_queries = True
    for extra in ({'candidate_id':''}, {'artifact_name':''}, {'path':'../elsewhere.xlsx'}):
        request = {'kind':'workbook','path':'output/book.xlsx', **extra}
        with pytest.raises(workspace.WorkspaceRequestError): owner._validate_queries([request], exists=False)


def test_reader_links_are_callable_without_rewriting_cell_data():
    from tableflow.processing.tools.tool_surface import unify_continuations, workspace_continuations, workspace_query_schema
    link = {'tool':'inspect_workbook_cells', 'arguments':{'path':'work/result.xlsx',
        'cells':[{'sheet':'S','cell':'A1'}]}}
    source = {'continuation':link, 'cell_facts':[{'cell':'B1','value':copy.deepcopy(link)}]}
    public = workspace_continuations(unify_continuations(source))
    assert public['cell_facts'][0]['value'] == link
    assert public['continuation']['tool'] == 'table_observe'
    for request in public['continuation']['arguments']['requests']:
        Draft202012Validator(workspace_query_schema()).validate(request)


def test_calculated_value_guidance_uses_a_published_saved_read(owner):
    import ast
    import inspect
    from tableflow.processing.tools import processing_tools
    tree = ast.parse(inspect.getsource(processing_tools))
    guidance = [node.value for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                and node.value.startswith('Read calculated values with ')]
    assert len(guidance) == 4
    assert len(set(guidance)) == 1
    assert all('table_native' in text and 'read_state=saved' in text for text in guidance)
    assert not any(name in text for text in guidance for name in
                   ('inspect_table', 'inspect_workbook_cells', 'read_facts', 'candidate_id'))
    owner.native_available = True  # Schema validation only; never execute Excel.
    cfg = controller.make_config(owner, config())
    native = next(tool['function'] for tool in cfg.tools.tools
                  if tool['function']['name'] == 'table_native')
    Draft202012Validator(native['parameters']).validate({
        'source': 'output/result.xlsx', 'read_state': 'saved',
        'operations': [{'method': 'read', 'arguments': {'sheet': 'S', 'address': 'A1:B2'}}],
    })


def test_rates_are_explicit_and_not_inferred_from_model(monkeypatch, tmp_path):
    monkeypatch.delenv('DF_PROCESSING_CREDIT_RATES', raising=False)
    cfg = ProcessingClaudeSDKConfig(swe_allow_paid=True, api_key='offline', base_url='https://example.test',
        swe_max_total_credits=5, swe_budget_ledger=tmp_path/'credits.sqlite')
    with pytest.raises(ValueError, match='Credit rates'): controller.preflight(cfg)
    monkeypatch.setenv('DF_PROCESSING_CREDIT_RATES', '[2,8,0.2,2]')
    assert ProcessingClaudeSDKConfig().swe_credit_rates == (2,8,.2,2)


def test_meter_is_the_only_retry_owner_and_retains_accounting(owner, tmp_path):
    import httpx
    cfg = config(swe_credit_rates=(2,8,.2,2), swe_provider_protocol='openai_chat')
    agent_config = controller.make_config(owner, cfg)
    assert agent_config.model.retry.retries == 1
    calls, waits, attempts = [], [], []
    ledger = controller.CreditLedger(tmp_path/'retry.sqlite', 10)
    meter = controller.ProviderMeter(cfg, ledger, calls, owner.private, sleep=waits.append)
    def offline_failure(*args, **kwargs):
        attempts.append(kwargs)
        raise httpx.ConnectError('offline simulated connection failure')
    with pytest.raises(controller.ProviderStop):
        meter(offline_failure, messages=[{'role':'user','content':'test'}], tools=[], max_tokens=10)
    assert len(attempts) == len(calls) == 3
    assert waits == [60,120]
    assert all(a == attempts[0] for a in attempts)
    assert ledger.summary()['known_credits'] == 0


def test_entry_delivery_failure_preserves_usage_and_persisted_failure(owner, tmp_path, monkeypatch):
    from tableflow.processing import entry
    from tableflow.processing.runtime.results import ProcessingRunResult
    result = ProcessingRunResult('task', str(owner.run_dir), True, {'credits':.25}, 'private-trace',
        selected_artifacts=['sealed.csv'], task_outcome={'cleanup_complete':True})
    monkeypatch.setattr(controller, 'run_swe_task', lambda *args: result)
    def fail(*args): raise OSError('simulated disk full')
    monkeypatch.setattr(entry, '_deliver_submission', fail)
    cfg = config(output_root=tmp_path/'separate-private')
    actual = entry.ProcessingClaudeSDKEntry(cfg).run_task(owner.task)
    assert not actual.success and not actual.selected_artifacts
    assert actual.sdk_usage == {'credits':.25}
    saved = json.loads((owner.run_dir/'result.json').read_text())
    assert saved['artifact_delivery']['status'] == 'failed'
    assert saved['task_outcome']['failure']['stage'] == 'artifact_delivery'
