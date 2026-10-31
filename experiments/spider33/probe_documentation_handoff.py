"""Two one-shot native requests isolating a literal documentation retrieval fix."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import sys
import threading
import time
from urllib.parse import urlsplit
import uuid

import duckdb
import requests

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src'), str(Path(__file__).parent)]
import probe_proposal_influence as helper
from analyze_proposal_influence import production_body
from extraction.spider2_dbt.module_adapter import export_sources, semantic_documentation
from extraction.spider2_dbt.public_docs import public_documentation_blocks
from tableflow.extraction.core.logical_inputs import _query
from tableflow.extraction.core.metric_equations import inspect_documented_metrics
from tableflow.extraction.core.native_engine import load_native_tables

OUTPUT = ROOT / 'runs/spider33_20261025/documentation_handoff_pair_r1'
HISTORY = ROOT / 'runs/spider33_20261024/model_scope_transfer_google_play_r1/trials/contract_first'
PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt/examples/google_play001'
ARMS = ('original_docs', 'repaired_docs')


def validate_pair(left, right):
    old, new = deepcopy(left), deepcopy(right)
    lines, index, context = helper.schema_context(new)
    previous = helper.schema_context(old)[2]
    before = json.loads(previous['semantic_context'])
    after = json.loads(context['semantic_context'])
    if after.get('referenced_documentation') == before.get('referenced_documentation'):
        raise ValueError('The documentation treatment is absent.')
    after['referenced_documentation'] = before['referenced_documentation']
    if before != after:
        raise ValueError('Treatment changed more than retrieved documentation.')
    context['semantic_context'] = previous['semantic_context']
    lines[index] = json.dumps(context, ensure_ascii=False)
    # Compare parsed contexts and all remaining exact prompt text separately.
    original_lines, original_index, _ = helper.schema_context(old)
    if (index != original_index or context != previous or lines[:index] != original_lines[:index]
            or lines[index + 1:] != original_lines[index + 1:]
            or old['messages'][0] != new['messages'][0]
            or {key: value for key, value in old.items() if key != 'messages'} !=
               {key: value for key, value in new.items() if key != 'messages'}):
        raise ValueError('Generation settings, schema, question or planning evidence changed.')


def prepare():
    if OUTPUT.exists():
        raise ValueError('A fresh diagnostic directory is required.')
    packet_file = next(HISTORY.glob('module-artifacts/module-requests/0001-*.json'))
    packet = helper.read(packet_file)
    candidates = []
    for file in (HISTORY / 'request-snapshots').glob('*.json'):
        payload = helper.read(file)
        if ('fast SQL generation stage' in payload['messages'][0]['content']
                and packet['question'] in payload['messages'][1]['content']):
            candidates.append((file, payload))
    if len(candidates) != 1:
        raise ValueError('Exactly one actual first-module request required.')
    snapshot, payload = candidates[0]
    _, _, context = helper.schema_context(payload)
    documentation = json.loads(context['semantic_context'])
    if documentation['public_model_contract'] != json.loads(packet['semantic_context'])['public_model_contract']:
        raise ValueError('Native contract differs from the actual module API boundary.')
    record = json.loads((HISTORY / 'records.jsonl').read_text(encoding='utf-8').splitlines()[-1])
    OUTPUT.mkdir(parents=True)
    specs, _, bridge = export_sources(PUBLIC, OUTPUT / 'inputs')
    if bridge != record['metadata']['extraction_module_calls'][0]['source_bridge']:
        raise ValueError('Pristine source export differs from the actual first invocation.')
    frames = load_native_tables(specs)
    if set(frames) != {item['name'] for item in context['tables']}:
        raise ValueError('Source aliases differ from the captured model request.')
    for item in context['tables']:
        frame = frames[item['name']]
        if (len(frame) != item['rows'] or list(frame.columns) != [c['name'] for c in item['columns']]
                or any(str(frame[c['name']].dtype) != c['dtype'] for c in item['columns'])):
            raise ValueError('Source schema, types or row count differs from original invocation.')
    # Historical snapshots precede the transport's common native token override.
    # Apply the same explicit override to both diagnostic arms, not just one.
    payload['max_tokens'] = 8192
    treatment = deepcopy(payload)
    lines, index, changed = helper.schema_context(treatment)
    documentation['referenced_documentation'] = public_documentation_blocks(
        PUBLIC, semantic_documentation(documentation['public_model_contract']))
    changed['semantic_context'] = json.dumps(documentation, ensure_ascii=False)
    lines[index] = json.dumps(changed, ensure_ascii=False)
    treatment['messages'][1]['content'] = '\n'.join(lines)
    validate_pair(payload, treatment)
    helper.save(OUTPUT / 'inputs/specs.json', specs)
    for arm, body in zip(ARMS, (payload, treatment)):
        helper.save(OUTPUT / (arm + '.json'), body)
    immutable = {str(path.relative_to(OUTPUT)): helper.digest(path)
                 for path in OUTPUT.rglob('*') if path.is_file()}
    runtime = [Path(__file__), ROOT / 'experiments/spider33/probe_proposal_influence.py',
               ROOT / 'experiments/spider33/analyze_proposal_influence.py',
               ROOT / 'src/tableflow/extraction/core/metric_equations.py',
               ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/public_docs.py']
    helper.save(OUTPUT / 'manifest.json', {
        'kind': 'two_call_documentation_component_diagnostic_not_whole_task_accuracy',
        'arms': ARMS, 'maximum_model_calls': 2, 'automatic_retries': False,
        'observed_spend_stop_usd': 1, 'frozen_sha256': immutable,
        'source_request_sha256': helper.digest(snapshot), 'source_packet_sha256': helper.digest(packet_file),
        'runtime_sha256': {str(path.relative_to(ROOT)): helper.digest(path) for path in runtime},
        'permission': 'Standing user permission for inexpensive diagnostic calls.',
        'historical_scores_merged': False, 'full_task_score': None})
    print(json.dumps({'prepared': 2, 'model_calls': 0, 'sources': len(bridge)}))


def observe(body, payload):
    context = helper.schema_context(payload)[2]
    sql = json.loads(production_body(body, context['required_columns'])['choices'][0]['message']['content'])['sql']
    tree, refs = _query(sql)
    frames = load_native_tables(helper.read(OUTPUT / 'inputs/specs.json'))
    if set(refs) - {name.casefold() for name in frames}:
        raise ValueError('Unexposed source selected.')
    with duckdb.connect(config={'threads': 1, 'memory_limit': '1GB'}) as db:
        for name, frame in frames.items():
            db.register(name, frame)
        db.execute('SET enable_external_access=false')
        timer = threading.Timer(30, db.interrupt)
        timer.start()
        try:
            result = db.execute(tree.sql(dialect='duckdb')).fetchdf()
        finally:
            timer.cancel()
            timer.join()
    # The same complete public definition checks both arms, never a gold answer.
    repaired = helper.schema_context(helper.read(OUTPUT / 'repaired_docs.json'))[2]['semantic_context']
    return {'sql': sql, 'rows': len(result), 'columns': list(result.columns),
            'metric_observations': inspect_documented_metrics(result, repaired)}


def run():
    if (OUTPUT / 'paid_launch.json').exists():
        raise ValueError('Used diagnostic; no paid restart or retry.')
    manifest = helper.read(OUTPUT / 'manifest.json')
    if (manifest['arms'] != list(ARMS) or manifest['maximum_model_calls'] != 2
            or manifest['automatic_retries'] is not False or manifest['observed_spend_stop_usd'] != 1):
        raise ValueError('Fixed two-call scope changed.')
    for key, root in [('frozen_sha256', OUTPUT), ('runtime_sha256', ROOT)]:
        if any(helper.digest(root / name) != value for name, value in manifest[key].items()):
            raise ValueError('Frozen offline input or runtime changed.')
    validate_pair(*(helper.read(OUTPUT / (arm + '.json')) for arm in ARMS))
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    if urlsplit(base).netloc != '39.96.222.203:3000':
        raise ValueError('Authorized gateway required.')
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    journal = helper.load('docs_journal', scripts / 'run_extraction_baseline.py')
    quota_api = helper.load('docs_quota', scripts / 'run_spider2_module_paired.py')
    with (OUTPUT / 'paid_launch.json').open('x', encoding='utf-8') as handle:
        json.dump({'maximum_requests': 2, 'automatic_retries': False}, handle)

    def quota():
        value = quota_api.quota_snapshot(base, key)
        journal.append_json(OUTPUT / 'quota_checks.jsonl', {
            'checked_utc': datetime.now(timezone.utc).isoformat(), 'quota': value})
        return value

    initial = latest = quota()
    rows, stop = [], None
    for arm in ARMS:
        if (initial['total_available'] - latest['total_available'] >= 500000
                or latest['total_available'] < 25000000
                or latest['total_granted'] != initial['total_granted']):
            stop = 'account_guard'
            break
        payload = helper.read(OUTPUT / (arm + '.json'))
        attempt = uuid.uuid4().hex
        event = {'attempt_id': attempt, 'task': 'google_play001', 'arm': arm, 'usage_known': False,
                 'time_utc': datetime.now(timezone.utc).isoformat(), 'requested_model': payload['model'],
                 'request_snapshot': journal.capture_request_payload(OUTPUT, attempt, payload)}
        journal.append_json(OUTPUT / 'attempt-starts/generation.jsonl', event)
        start = time.monotonic()
        row = {'arm': arm, 'status': 'unverified', 'official_score': None}
        try:
            with requests.Session() as session:
                session.mount('http://', requests.adapters.HTTPAdapter(max_retries=0))
                session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
                response = session.post(base.rstrip('/') + '/chat/completions', json=payload,
                    headers={'Authorization': 'Bearer ' + key}, timeout=(10, 180), allow_redirects=False)
            event['http_status'] = response.status_code
            body = response.json()
            event.update(usage=body.get('usage'), usage_known=isinstance(body.get('usage'), dict),
                         reported_model=body.get('model'))
            response.raise_for_status()
            journal.append_json(OUTPUT / 'completion-samples/generation.jsonl', {'attempt_id': attempt, 'response': body})
            if not event['usage_known']:
                stop = 'unknown_usage'
            row.update(status='observed', observation=observe(body, payload))
        except Exception as error:
            event['error_type'] = type(error).__name__
            row.update(error_type=type(error).__name__, error=str(error).replace(key, '[REDACTED]'))
            stop = 'failed_diagnostic_no_retry'
        finally:
            event['elapsed_seconds'] = time.monotonic() - start
            journal.append_json(OUTPUT / 'usage-ledger/generation.jsonl', event)
            rows.append(row)
            time.sleep(max(0, 60 - (time.monotonic() - start)))
            try:
                latest = quota()
            except Exception as error:
                stop = 'quota_observation_failed'
                journal.append_json(OUTPUT / 'quota_errors.jsonl', {'error_type': type(error).__name__})
            helper.save(OUTPUT / 'report.json', {'kind': manifest['kind'], 'rows': rows,
                'requests_completed': len(rows), 'whole_task_accuracy': None, 'stop': stop,
                'observed_account_delta_usd': (initial['total_available'] - latest['total_available']) / 500000,
                'inflight_can_exceed_observed_stop': True, 'automatic_expansion': False})
            print(json.dumps({'arm': arm, 'status': row['status'], 'stop': stop}), flush=True)
        if stop:
            break
    helper.save(OUTPUT / 'closed.json', {'requests_completed': len(rows), 'stop': stop, 'automatic_restart': False})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    run() if parser.parse_args().run_models else prepare()
