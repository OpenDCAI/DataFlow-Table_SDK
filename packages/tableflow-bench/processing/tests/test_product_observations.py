"""Runtime presentation preserves actionable facts and immutable diagnostics."""
import copy
import json
from pathlib import Path

from test_interaction_projection import owner


def failed_calculation():
    failure = {'file': 'result.xlsx', 'stage': 'open', 'error': 'Excel is busy',
               'worker_returncode': 3, 'terminated_owned_excel_pids': [],
               'elapsed_seconds': 4.0, 'recovery_kind': None}
    return {'status': 'failed', 'engine': 'microsoft_excel', 'processed': 0,
            'startup_method': 'owned_excel_process', 'engine_identity': {'owned_pid': 12345},
            'isolation': 'queued_owned_process', 'queue_wait_seconds': 2.0,
            'stage_timings': [{'stage': 'open', 'seconds': 4.0, 'outcome': 'error'}],
            'com_retry_count': 2, 'com_retry_events': [], 'last_stage': 'cleanup',
            'cleanup': {'confirmed': False, 'terminated_owned_excel_pids': [12345]},
            'failures': [failure], 'lifecycle_failures': [dict(failure)],
            'items': [dict(failure, ok=False)]}


def test_failed_calculation_keeps_reason_cleanup_and_retry_safety(owner):
    report = failed_calculation()
    raw = {'status': 'blocked', 'committed': False, 'submitted': False,
           'error': {'code': 'calculation_failed', 'origin': 'infrastructure',
                     'message': 'Excel calculation failed', 'model_actionable': False,
                     'safe_to_retry': None, 'side_effects': 'unknown', 'calculation': report}}
    original = copy.deepcopy(raw)
    public = owner.model_view(raw)
    failure = public['error']['calculation']
    assert failure['failures'] == [{'file': 'result.xlsx', 'stage': 'open', 'error': 'Excel is busy'}]
    assert failure['cleanup'] == {'confirmed': False}
    assert failure['processed'] == 0 and failure['com_retry_count'] == 2
    assert 'engine_identity' not in failure and 'stage_timings' not in failure
    assert 'lifecycle_failures' not in failure and 'items' not in failure
    assert public['status'] == 'blocked' and public['committed'] is False
    assert public['error']['safe_to_retry'] is None and public['error']['side_effects'] == 'unknown'
    assert json.loads(owner.observe(cursor=failure['details_cursor'])['text']) == report
    assert raw == original
    assert owner.model_view(public) == public


def test_partial_results_warnings_and_unrecognized_fields_remain_visible(owner):
    report = failed_calculation()
    report['stage_timings'][0]['warnings'] = ['cleanup requires operator attention']
    report['items'].append({'file': 'other.xlsx', 'ok': True, 'saved': True,
                            'calculation': {'iteration_enabled': True}})
    report['future_safety_fact'] = {'retry_allowed': False}
    public = owner.model_view({'calculation': report})['calculation']
    assert public['items'][-1] == report['items'][-1]
    assert public['future_safety_fact'] == report['future_safety_fact']
    assert public['diagnostic_alerts'][0]['value'] == ['cleanup requires operator attention']


def test_diagnostic_persistence_failure_keeps_full_calculation_inline(owner, monkeypatch):
    report = failed_calculation()
    original = Path.write_text
    def fail_diagnostics(path, *args, **kwargs):
        if path.parent.name == 'diagnostics':
            raise OSError('storage unavailable')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_text', fail_diagnostics)
    assert owner.model_view({'calculation': report})['calculation'] == report


def test_failure_history_stays_inline_when_it_is_the_only_cause(owner):
    report = {'engine': 'microsoft_excel', 'status': 'failed', 'failures': [],
              'copy_recovery_events': [{'original_failure': {'error': 'RPC disconnected'}}]}
    assert owner.model_view({'calculation': report})['calculation'] == report


def test_runtime_error_exposes_a_readable_diagnostic_instead_of_a_private_id(owner):
    raw = {'status': 'blocked', 'error': {'origin': 'harness', 'code': 'harness_failure',
           'model_actionable': False, 'message': 'Reader response is invalid',
           'diagnostic_id': 'a' * 32, 'safe_to_retry': False}}
    original = copy.deepcopy(raw)
    public = owner.model_view(raw)
    assert public['error']['origin'] == 'runtime'
    assert public['error']['code'] == 'runtime_failure'
    assert public['error']['safe_to_retry'] is False
    assert 'diagnostic_id' not in public['error']
    assert json.loads(owner.observe(cursor=public['error']['details_cursor'])['text']) == original['error']
    assert owner.model_view(public) == public and raw == original


def test_protocol_names_and_large_negative_numbers_inside_workbook_data_are_preserved(owner):
    literal = {'schema_version': 'tableflow.processing.error.v1',
               'error': {'origin': 'harness', 'model_actionable': False, 'diagnostic_id': 'literal'}}
    raw = {'regions': [{'sheet': 'S', 'address': 'A1:C1',
                        'values': [[literal, -2146826273, False]]}]}
    assert owner.model_view(raw)['regions'][0]['values'] == raw['regions'][0]['values']
    text = 'evaluation resources, candidate_id, schema_version: user-supplied text'
    assert owner.model_view({'stdout': text})['stdout'] == text


def test_error_protocol_version_is_hidden_only_in_the_known_error_envelope(owner):
    error = {'code': 'observation_read_failed', 'message': 'Invalid cursor'}
    raw = {'schema_version': 'tableflow.processing.error.v1', 'isError': True, 'error': error}
    public = owner.model_view(raw)
    assert public == {'isError': True, 'error': error}
    unknown = dict(raw, schema_version='caller.custom.v1')
    assert owner.model_view(unknown)['schema_version'] == 'caller.custom.v1'


def test_delivery_receipt_names_files_and_keeps_operator_evidence(owner):
    raw = {'status': 'accepted', 'submission': {'names': ['result.xlsx'],
           'correctness_verified': False}, 'idempotent': True}
    assert owner.model_view(raw) == {'status': 'accepted',
        'submission': {'names': ['result.xlsx']}, 'idempotent': True}
    assert raw['submission']['correctness_verified'] is False


def test_execution_failure_retains_effects_cause_and_unsafe_retry(owner):
    from tableflow.processing.runtime.execution_events import make_execution_event
    event = make_execution_event(stage='capture', code='capture_failed', state='failed',
        origin='harness', model_actionable=False, safe_to_retry=False,
        effects={'script': 'private_saved_workbook'},
        cause_evidence={'message': 'Output capture failed'})
    visible = owner.model_view({'execution': {'ok': False, 'returncode': 1, 'event': event}})
    result = visible['execution']['event']
    assert result['origin'] == 'runtime' and 'schema_version' not in result
    assert result['effects'] == event['effects'] and result['cause_evidence'] == event['cause_evidence']
    assert result['safe_to_retry'] is False and result['state'] == 'failed'
    assert visible['execution']['returncode'] == 1
    assert event['schema_version'] == 'tableflow.processing.execution-event.v2'


def test_supplied_sheet_names_remain_readable_independently_of_old_sidecar(tmp_path):
    import hashlib
    from openpyxl import Workbook
    from tableflow.processing.tools.processing_tools import build_processing_mcp_server
    from test_reader_tool_surface import invoke
    root = tmp_path / 'workspace'
    root.mkdir()
    book = Workbook()
    book.remove(book.active)
    names = ['Answer', 'Template', 'Gold', 'Reference']
    for number, name in enumerate(names):
        book.create_sheet(name)['A1'] = 100 + number
    path = root / 'book.xlsx'
    book.save(path)
    book.close()
    fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / 'sheet_role_isolation_report.json').write_text(json.dumps({'inputs': [
        {'local_name': 'book.xlsx', 'sheets': [
            {'sheet': name, 'role': 'answer_like', 'values_accessible': False} for name in names]}]}))
    server = build_processing_mcp_server(root)
    reply = invoke(server, 'inspect_table', path='book.xlsx', requests=[
        {'kind': 'cells', 'sheet': name, 'cells': ['A1'], 'fields': ['value']} for name in names])
    def facts(node):
        if isinstance(node, dict):
            yield node
            for child in node.values():
                yield from facts(child)
        elif isinstance(node, list):
            for child in node:
                yield from facts(child)
    values = {node['value'] for node in facts(reply) if node.get('cell') == 'A1' and 'value' in node}
    assert values == {100, 101, 102, 103}
    assert hashlib.sha256(path.read_bytes()).hexdigest() == fingerprint
