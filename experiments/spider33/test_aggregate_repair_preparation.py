import hashlib
import json

import duckdb
import pytest

import prepare_aggregate_repair_diagnostic as helper


def save(path, value):
    helper.write(path, value)
    return path


def test_classification_contains_only_public_inputs_original_sql_and_observations():
    contract = {'description': 'Calculate each average independently.'}
    packet = {'question': 'Return average a and average b.', 'semantic_context': json.dumps({
        'public_model_contract': contract, 'untrusted_sql_proposal': 'DO NOT COPY PROPOSAL'})}
    original = {'model': 'captured-model', 'messages': [{'role': 'user', 'content': 'old'}],
                'max_tokens': 8192, 'temperature': 0, 'response_format': {'type': 'json_object'}}
    report = {'lost_non_null_contributions': {'a': 2}}
    result = helper.classification_body(original, packet, 'SELECT original', report)
    payload = json.loads(result['messages'][1]['content'])
    assert set(payload) == {'public_question', 'public_model_contract', 'original_sql', 'measured_aggregate_population'}
    assert payload['public_model_contract'] == contract
    assert payload['original_sql'] == 'SELECT original'
    assert 'DO NOT COPY' not in json.dumps(result)
    assert result['max_tokens'] == 256 and original['max_tokens'] == 8192
    assert result['model'] == original['model']
    assert original['messages'][0]['content'] == 'old'


@pytest.mark.parametrize('name', ['../escape', '/absolute', 'C:\\outside', 'C:relative', '..\\escape'])
def test_owned_paths_cannot_escape(tmp_path, name):
    with pytest.raises(ValueError):
        helper.child(tmp_path, name)


def test_public_input_hashes_fail_closed(tmp_path):
    file = tmp_path / 'public.sql'
    file.write_text('SELECT 1', encoding='utf-8')
    helper.verify_public(tmp_path, {'public.sql': helper.sha(file)})
    file.write_text('SELECT 2', encoding='utf-8')
    with pytest.raises(ValueError, match='hash changed'):
        helper.verify_public(tmp_path, {'public.sql': 'old'})


def module_write():
    return {'action': 'write_file', 'arguments': {'path': 'models/out.sql'},
            'response': {'success': True, 'module_invoked': True}}


def test_prefix_replays_explicit_yaml_without_executing_prior_reads():
    prefix = [{'action': 'query_duckdb', 'arguments': {'sql': 'SELECT 1; SELECT 2'},
               'response': {'success': False}},
              {'action': 'write_file', 'arguments': {'path': 'models/report.yml', 'content': 'public edit'},
               'response': {'success': True}}, module_write()]
    assert helper.prefix_writes(prefix, 'models/out.sql') == [{'path': 'models/report.yml', 'content': 'public edit'}]


@pytest.mark.parametrize('action', [
    {'action': 'run_dbt'},
    {'action': 'query_duckdb', 'arguments': {'sql': 'DELETE FROM source'}, 'response': {'success': True}},
    {'action': 'query_duckdb', 'arguments': {'sql': 'DELETE FROM source; SELECT 1'}, 'response': {'success': False}},
    {'action': 'write_file', 'arguments': {'path': 'models/other.sql'}, 'response': {'success': True}},
])
def test_prefix_refuses_dbt_and_mutations(action):
    with pytest.raises(ValueError):
        helper.prefix_writes([action, module_write()], 'models/out.sql')


def test_exact_native_body_requires_question_context_and_snapshot_hash(tmp_path):
    packet = {'question': 'Average each value', 'semantic_context': '{"public":true}'}
    context = {'semantic_context': packet['semantic_context'], 'tables': []}
    body = {'model': 'captured', 'messages': [{'role': 'system', 'content': 'Generate SQL'},
        {'role': 'user', 'content': 'Question:\n' + packet['question'] + '\n\nSchema context JSON:\n' + json.dumps(context)}]}
    path = save(tmp_path / 'request-snapshots/one.json', body)
    ledger = tmp_path / 'attempt-starts/one.jsonl'
    save(ledger, {'request_snapshot': {'path': 'request-snapshots/one.json', 'sha256': helper.sha(path)}})
    # Ledgers are JSONL, not pretty JSON documents.
    ledger.write_text(json.dumps({'request_snapshot': {'path': 'request-snapshots/one.json',
                      'sha256': helper.sha(path)}}) + '\n', encoding='utf-8')
    found, original, observed = helper.native_request(tmp_path, packet)
    assert found == path and original == body and observed == context
    path.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='hash/redaction'):
        helper.native_request(tmp_path, packet)


@pytest.mark.parametrize('options', [['--vars', '{}'], ['--vars={}'], ['--target-path=x'],
                                  ['--profiles-dir', 'x'], ['--project-dir=x'], ['C:\\outside']])
def test_dbt_overrides_are_refused(options):
    with pytest.raises(ValueError, match='override'):
        helper.dbt_command({'command': 'build', 'options': options})


def test_archived_build_selection_is_preserved():
    assert helper.dbt_command({'command': 'build', 'options': ['--select', 'output']}) == ['build', '--select', 'output']
    with pytest.raises(ValueError):
        helper.dbt_command({'command': 'deps', 'options': []})


def test_generic_probe_runs_on_same_immutable_database_and_returns_counts_only(tmp_path):
    from tableflow.extraction.core.aggregate_population import cross_metric_filter_plan, inspect_aggregate_population
    path = tmp_path / 'input.duckdb'
    with duckdb.connect(str(path)) as db:
        db.execute('CREATE TABLE input AS SELECT * FROM (VALUES (1,2),(3,NULL),(NULL,4)) t(a,b)')
    digest = helper.sha(path)
    sql = 'SELECT AVG(a),AVG(b) FROM input WHERE a IS NOT NULL AND b IS NOT NULL'
    plan = cross_metric_filter_plan(sql)
    callback = helper.ReadonlyCounts(path, {'input': ('main', 'input')})
    callback.authorized_probe = plan['probe_sql']
    try:
        assert callback.baseline_count(sql) == {'data': [{'output_rows': 1}]}
        report = inspect_aggregate_population(sql, execute_probe=callback.probe, cache={})
        assert report['lost_non_null_contributions'] == {'a': 1, 'b': 1}
        with pytest.raises(ValueError, match='frozen'):
            callback.probe('SELECT a FROM input')
        with pytest.raises(ValueError):
            callback.baseline_count('DELETE FROM input')
    finally:
        callback.close()
    assert helper.sha(path) == digest


def test_timeout_is_unverified_and_deadline_is_cancelled(monkeypatch):
    from tableflow.extraction.core.aggregate_population import inspect_aggregate_population
    events = []
    class Timer:
        def __init__(self, seconds, interrupt):
            assert seconds == 2
        def start(self): events.append('start')
        def cancel(self): events.append('cancel')
        def join(self): events.append('join')
    class DB:
        def interrupt(self): pass
        def execute(self, sql): raise TimeoutError('bounded')
    monkeypatch.setattr(helper.threading, 'Timer', Timer)
    callback = helper.ReadonlyCounts.__new__(helper.ReadonlyCounts)
    callback.db, callback.bindings = DB(), {'input': ('main', 'input')}
    sql = 'SELECT AVG(a),AVG(b) FROM input WHERE a IS NOT NULL AND b IS NOT NULL'
    report = inspect_aggregate_population(sql, execute_probe=callback._execute, cache={})
    assert report['probe_status'] == 'unverified'
    assert events == ['start', 'cancel', 'join']


def test_freeze_uses_actual_final_sql_and_includes_non_sql_edits(tmp_path):
    trial, frozen = tmp_path / 'trial', tmp_path / 'frozen'
    sql_path = trial / 'module-artifacts/sql/models/out.sql'
    sql_path.parent.mkdir(parents=True)
    sql_path.write_text('SELECT actual', encoding='utf-8')
    metadata = {'actions': [
        {'action': 'write_file', 'arguments': {'path': 'models/out.sql', 'content': 'SELECT untrusted'},
         'response': {'success': True, 'written_sql': 'SELECT actual'}},
        {'action': 'write_file', 'arguments': {'path': 'models/report.yml', 'content': 'public final'},
         'response': {'success': True}},
        {'action': 'run_dbt', 'arguments': {'command': 'deps'}, 'response': {'success': True}},
        {'action': 'run_dbt', 'arguments': {'command': 'build'}, 'response': {'success': True}}]}
    result = helper.freeze_rebuild(trial, metadata, frozen)
    assert result['commands'] == [['build']]
    assert (frozen / 'final-edits/models/out.sql').read_text() == 'SELECT actual'
    assert len(result['edits']) == 2


def test_unused_dtype_drift_is_explicit_but_used_dtype_drift_still_refuses():
    observed = {'input': {'rows': 3, 'columns': [('a', 'float64'), ('unused', 'Int32')]}}
    expected = {'input': {'rows': 3, 'columns': [('a', 'float64'), ('unused', 'float64')]}}
    labels, unused = helper.verify_schema(observed, expected, {}, 'SELECT AVG(a) FROM input')
    assert not labels and unused[0]['column'] == 'unused'
    with pytest.raises(ValueError, match='Non-equivalent dtype'):
        helper.verify_schema(observed, expected, {}, 'SELECT AVG(unused) FROM input')
    with pytest.raises(ValueError, match='Wildcard'):
        helper.verify_schema(observed, expected, {}, 'SELECT * FROM input')
