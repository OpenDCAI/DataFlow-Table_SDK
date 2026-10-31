"""Four bounded replays of real native requests, not a new whole-task score."""

import argparse
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src'), str(Path(__file__).parent)]
from extraction.spider2_dbt.module_adapter import export_sources
from tableflow.extraction.core.native_engine import load_native_tables
from tableflow.extraction.core.logical_inputs import _query
from tableflow.extraction.core.output_contract import validate_output_contract
from audit_public_test_observations import declared_checks
import duckdb
import requests

TASKS = ('analytics_engineering001', 'netflix001')
FRESH = ROOT / 'runs/spider33_20261024/provided_validation_r2/paid_controller'
PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt/examples'
OUTPUT = ROOT / 'runs/spider33_20261024/proposal_influence_r1'


def read(file):
    return json.loads(file.read_text(encoding='utf-8'))


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def owned(file, root):
    file = file.resolve()
    if not file.is_relative_to(root.resolve()):
        raise ValueError('Diagnostic path escaped its owner.')
    return file


def save(file, value):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(value, indent=2, default=str) + '\n', encoding='utf-8')


def schema_context(payload):
    if len(payload['messages']) != 2 or payload['messages'][1]['role'] != 'user':
        raise ValueError('Exactly one original native prompt required.')
    lines = payload['messages'][1]['content'].splitlines()
    index = lines.index('Schema context JSON:') + 1
    return lines, index, json.loads(lines[index])


def without_proposal(payload):
    candidate = deepcopy(payload)
    lines, index, context = schema_context(candidate)
    documentation = json.loads(context['semantic_context'])
    if not isinstance(documentation.get('untrusted_sql_proposal'), str) or not documentation['untrusted_sql_proposal'].strip():
        raise ValueError('Original caller proposal is absent; not a matched diagnostic.')
    documentation['untrusted_sql_proposal'] = None
    context['semantic_context'] = json.dumps(documentation, ensure_ascii=False)
    lines[index] = json.dumps(context, ensure_ascii=False)
    candidate['messages'][1]['content'] = '\n'.join(lines)
    return candidate


def validate_pair(control, treatment):
    if {k: v for k, v in control.items() if k != 'messages'} != {k: v for k, v in treatment.items() if k != 'messages'}:
        raise ValueError('Non-message generation policy changed.')
    old_lines, old_index, old = schema_context(control)
    new_lines, new_index, new = schema_context(treatment)
    if old_index != new_index or old_lines[:old_index] != new_lines[:new_index] or old_lines[old_index+1:] != new_lines[new_index+1:]:
        raise ValueError('Question or deterministic planning evidence changed.')
    if control['messages'][0] != treatment['messages'][0]:
        raise ValueError('System policy changed.')
    old_doc, new_doc = json.loads(old.pop('semantic_context')), json.loads(new.pop('semantic_context'))
    if old != new or new_doc.get('untrusted_sql_proposal', 'missing') is not None:
        raise ValueError('Schemas or treatment changed unexpectedly.')
    old_doc.pop('untrusted_sql_proposal')
    new_doc.pop('untrusted_sql_proposal')
    if old_doc != new_doc:
        raise ValueError('Actual public contracts, definitions or source bindings changed.')


def prepare():
    if OUTPUT.exists():
        raise ValueError('Fresh preparation required.')
    OUTPUT.mkdir()
    immutable, jobs = {}, []
    for task in TASKS:
        trial = FRESH / (task + '__enhanced') / 'trial'
        summary = read(trial / 'summary.json')
        packet_path = sorted((trial / 'module-artifacts/module-requests').glob('0001-*.json'))[0]
        packet = read(packet_path)
        events = [json.loads(line) for file in (trial / 'usage-ledger').glob('*.jsonl')
                  for line in file.read_text(encoding='utf-8').splitlines() if line.strip()]
        natives = sorted((event for event in events if event.get('response_has_sql') and event.get('max_tokens') == 8192),
                         key=lambda event: event['time_utc'])
        event = natives[0]
        request_file = owned(trial / event['request_snapshot']['path'], trial)
        if digest(request_file) != event['request_snapshot']['sha256']:
            raise ValueError('Original request capture hash mismatch.')
        payload = read(request_file)
        _, _, context = schema_context(payload)
        if payload['max_tokens'] != 8192 or len(json.dumps(payload)) > 150000 or payload['model'] != 'claude-sonnet-5':
            raise ValueError('Native request exceeds this small diagnostic boundary.')
        if packet['question'] not in payload['messages'][1]['content'] or context['required_columns'] != packet['required_columns']:
            raise ValueError('Native request does not match the first actual module contract.')
        decisions = [json.loads(line)['decision'] for line in
            (trial / 'module-artifacts/project_decisions.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
        first = next(i for i, item in enumerate(decisions) if item['action'] == 'write_file')
        if decisions[first]['arguments']['path'].replace('\\', '/') != packet['model_path'].replace('\\', '/'):
            raise ValueError('First write is not this module; cannot reconstruct invocation data.')
        if any(item['action'] not in {'read_file', 'query_duckdb', 'list_files', 'search_project'} for item in decisions[:first]):
            raise ValueError('Source data may have changed before the first module.')
        proof = read(trial.parent / 'preflight/preflight.json')
        for name, expected in proof['public_input_hashes'].items():
            source = owned(PUBLIC / task / name, PUBLIC / task)
            if digest(source) != expected:
                raise ValueError('Original public input changed.')
            immutable[str(source)] = expected
        specs, bindings, bridge = export_sources(PUBLIC / task, OUTPUT / 'inputs' / task)
        expected_bridge = summary['record']['metadata']['extraction_module_calls'][0]['source_bridge']
        if bridge != expected_bridge:
            raise ValueError('Rebuilt source bridge differs from actual first invocation.')
        tables = load_native_tables(specs)
        if set(tables) != {item['name'] for item in context['tables']}:
            raise ValueError('Native aliases differ from the captured prompt.')
        for table in context['tables']:
            frame = tables[table['name']]
            if (len(frame) != table['rows'] or list(frame.columns) != [column['name'] for column in table['columns']]
                    or any(str(frame[column['name']].dtype) != column['dtype'] for column in table['columns'])):
                raise ValueError('Native input schema/types/row count mismatch.')
        treatment = without_proposal(payload)
        validate_pair(payload, treatment)
        documentation = json.loads(context['semantic_context'])
        checks, skips = declared_checks(documentation['public_model_contract'])
        contract = {'required_columns': context['required_columns'],
                    'not_null': [c['columns'][0] for c in checks if c['kind'] == 'not_null'],
                    'unique': [c['columns'] for c in checks if c['kind'] == 'unique']}
        save(OUTPUT / 'inputs' / task / 'specs.json', specs)
        save(OUTPUT / 'inputs' / task / 'checks.json', {'contract': contract, 'skipped_public_checks': skips})
        for arm, body in [('proposal', payload), ('contract_only', treatment)]:
            save(OUTPUT / 'requests' / (task + '__' + arm + '.json'), body)
        immutable[str(request_file)] = digest(request_file)
        immutable[str(packet_path)] = digest(packet_path)
    order = [(TASKS[0], 'proposal'), (TASKS[0], 'contract_only'), (TASKS[1], 'contract_only'), (TASKS[1], 'proposal')]
    for task, arm in order:
        jobs.append({'task': task, 'arm': arm, 'request': 'requests/' + task + '__' + arm + '.json'})
    frozen = {str(file.relative_to(OUTPUT)): digest(file) for file in OUTPUT.rglob('*') if file.is_file()}
    manifest = {'kind': 'matched_raw_module_request_diagnostic_not_whole_task_accuracy', 'model_calls': 0,
        'maximum_model_calls': 4, 'maximum_observed_spend_usd': 1, 'automatic_retries': False,
        'permission': 'User standing authorization: low-cost diagnostics need no repeated question.',
        'semantics_changed': 'Only untrusted_sql_proposal becomes null; actual schemas/contracts/definitions/planning evidence retained.',
        'diagnostic_query_timeout_seconds': 30, 'query_timeout_scope': 'Local observations only, NOT a new benchmark task timeout.',
        'frozen_sha256': frozen, 'original_sha256': immutable,
        'runtime_sha256': {str(Path(__file__).relative_to(ROOT)): digest(Path(__file__))}, 'jobs': jobs}
    save(OUTPUT / 'manifest.json', manifest)
    print(json.dumps({'prepared': len(jobs), 'model_calls': 0, 'maximum_calls': 4}))


def inspect_sql(task, body):
    content = body['choices'][0]['message']['content']
    value = json.loads(content)
    sql = value.get('sql')
    tree, refs = _query(sql)
    specs = read(OUTPUT / 'inputs' / task / 'specs.json')
    frames = load_native_tables(specs)
    if set(refs) - {name.casefold() for name in frames}:
        raise ValueError('Model selected an unexposed input.')
    with duckdb.connect(config={'threads': '1', 'memory_limit': '1GB'}) as db:
        for name, frame in frames.items():
            db.register(name, frame)
        db.execute('SET enable_external_access=false')
        timer = threading.Timer(30, db.interrupt)
        timer.start()
        try:
            result = db.execute(tree.sql(dialect='duckdb')).df()
        finally:
            timer.cancel()
            timer.join()
    checks = read(OUTPUT / 'inputs' / task / 'checks.json')
    validation = validate_output_contract({'columns': list(result.columns), 'data': result.to_dict('records'), 'row_count': len(result)},
                                         checks['contract'])
    return {'sql': sql, 'row_count': len(result), 'public_advisory_checks': validation,
            'scope': 'Necessary public checks only; passing is not business correctness or an official task score.'}


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run():
    manifest = read(OUTPUT / 'manifest.json')
    expected = [(TASKS[0], 'proposal'), (TASKS[0], 'contract_only'), (TASKS[1], 'contract_only'), (TASKS[1], 'proposal')]
    if (manifest.get('maximum_model_calls') != 4 or manifest.get('maximum_observed_spend_usd') != 1
            or manifest.get('automatic_retries') is not False
            or [(job['task'], job['arm']) for job in manifest['jobs']] != expected):
        raise ValueError('Small diagnostic authorization boundary changed.')
    if (OUTPUT / 'paid_launch.json').exists():
        raise ValueError('No duplicate paid launch or retry.')
    for names, root in [('frozen_sha256', OUTPUT), ('original_sha256', Path('.')), ('runtime_sha256', ROOT)]:
        for name, expected in manifest[names].items():
            if digest(root / name) != expected:
                raise ValueError('Offline preparation/runtime changed; no paid requests.')
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    from urllib.parse import urlsplit
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    if urlsplit(base).netloc != '39.96.222.203:3000':
        raise ValueError('Authorized gateway changed; no dispatch.')
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    journal = load('proposal_journal', scripts / 'run_extraction_baseline.py')
    quota_api = load('proposal_quota', scripts / 'run_spider2_module_paired.py')
    with (OUTPUT / 'paid_launch.json').open('x', encoding='utf-8') as handle:
        json.dump({'maximum_requests': 4, 'observed_stop_usd': 1, 'permission': manifest['permission']}, handle)
    def quota():
        value = quota_api.quota_snapshot(base, key)
        journal.append_json(OUTPUT / 'quota_checks.jsonl', {'checked_utc': datetime.now(timezone.utc).isoformat(), 'quota': value})
        return value
    initial, rows = quota(), []
    if initial['total_available'] < 25000000:
        raise ValueError('Preserve USD50 reserve; no model requests.')
    latest = initial
    for job in manifest['jobs']:
        if (initial['total_available'] - latest['total_available']) / 500000 >= 1:
            break
        payload = read(OUTPUT / job['request'])
        attempt = uuid.uuid4().hex
        event = {'attempt_id': attempt, 'task': job['task'], 'arm': job['arm'], 'usage_known': False,
                 'time_utc': datetime.now(timezone.utc).isoformat(), 'requested_model': payload['model'],
                 'request_snapshot': journal.capture_request_payload(OUTPUT, attempt, payload)}
        journal.append_json(OUTPUT / 'attempt-starts/generation.jsonl', event)
        started = time.monotonic()
        row = {**job, 'status': 'unknown', 'official_score': None}
        try:
            with requests.Session() as session:
                session.mount('http://', requests.adapters.HTTPAdapter(max_retries=0))
                session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
                response = session.post(base.rstrip('/') + '/chat/completions', json=payload,
                    headers={'Authorization': 'Bearer ' + key}, timeout=(10, 180), allow_redirects=False)
            event['http_status'] = response.status_code
            body = response.json()
            event.update(usage=body.get('usage'), usage_known=isinstance(body.get('usage'), dict), reported_model=body.get('model'))
            response.raise_for_status()
            journal.append_json(OUTPUT / 'completion-samples/generation.jsonl', {'attempt_id': attempt, 'response': body})
            if body['choices'][0].get('finish_reason') == 'length':
                raise ValueError('Truncated SQL; no retry.')
            row.update(status='observed', observation=inspect_sql(job['task'], body))
        except Exception as error:
            event['error_type'] = type(error).__name__
            row.update(error_type=type(error).__name__, error=str(error).replace(key, '[REDACTED]'))
        finally:
            event['elapsed_seconds'] = time.monotonic() - started
            journal.append_json(OUTPUT / 'usage-ledger/generation.jsonl', event)
            rows.append(row)
            time.sleep(max(0, 60 - (time.monotonic() - started)))
            try:
                latest = quota()
                if latest['total_granted'] != initial['total_granted']:
                    raise ValueError('Account grants changed; stop before another request.')
            except Exception as error:
                save(OUTPUT / 'quota_failure.json', {'error_type': type(error).__name__})
                save(OUTPUT / 'report.json', {'kind': manifest['kind'], 'rows': rows, 'requests_completed': len(rows),
                     'official_accuracy': None, 'observed_account_delta_usd': None, 'quota_guard_stopped': True})
                break
            save(OUTPUT / 'report.json', {'kind': manifest['kind'], 'rows': rows, 'requests_completed': len(rows),
                'official_accuracy': None, 'observed_account_delta_usd': (initial['total_available'] - latest['total_available']) / 500000,
                'inflight_can_exceed_observed_stop': True, 'automatic_expansion': False})
            print(json.dumps({'task': job['task'], 'arm': job['arm'], 'status': row['status'],
                              'observed_spent_usd': (initial['total_available'] - latest['total_available']) / 500000}), flush=True)
        if event.get('http_status') != 200:
            break
    save(OUTPUT / 'closed.json', {'requests_completed': len(rows), 'automatic_restart': False})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    OUTPUT = owned(args.output, ROOT / 'runs')
    if args.run_models:
        run()
    else:
        prepare()
