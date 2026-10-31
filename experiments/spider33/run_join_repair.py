"""One paid archived-module repair attempt, durable accounting, no retry."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
import requests
from tableflow.extraction.core.judge_reply import decode_judge_reply
from tableflow.extraction.core.logical_inputs import _query
from prepare_aggregate_repair_diagnostic import rebuild
import run_portfolio_selection as common


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepared', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    prepared, output = args.prepared.resolve(), args.output.resolve()
    if output.exists() or not prepared.is_relative_to(ROOT / 'runs') or not output.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Owned preparation and fresh output required.')
    manifest = common.read(prepared / 'manifest.json')
    for name, expected in manifest['runtime_hashes'].items():
        if common.digest(ROOT / name) != expected:
            raise SystemExit('Preparation runtime changed; no model call.')
    for name, expected in manifest['frozen_hashes'].items():
        if common.digest(prepared / name) != expected:
            raise SystemExit('Frozen preparation changed; no model call.')
    payload = common.read(prepared / 'frozen/repair_request.json')
    if (payload.get('model') != 'claude-sonnet-5' or not 1 <= payload.get('max_tokens', 0) <= 8192
            or len(json.dumps(payload)) > 100000):
        raise SystemExit('The one-request diagnostic payload exceeds its boundary.')
    output.mkdir(parents=True)
    common.write(output / 'experiment_manifest.json', {'maximum_model_calls': 1, 'automatic_retries': False,
        'prepared_manifest_sha256': common.digest(prepared / 'manifest.json'),
        'payload_sha256': common.digest(prepared / 'frozen/repair_request.json'),
        'runtime_sha256': common.digest(Path(__file__)), 'fresh_cohort_accuracy': False})
    runpy.run_path(str(ROOT / 'config.local.py'))
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    journal = common.load('join_repair_journal', common.SCRIPTS / 'run_extraction_baseline.py')
    quota = common.load('join_repair_quota', common.SCRIPTS / 'run_spider2_module_paired.py')
    def snapshot():
        result = quota.quota_snapshot(base, key)
        journal.append_json(output / 'quota_checks.jsonl', {'checked_utc': datetime.now(timezone.utc).isoformat(),
                                                          'quota': result})
        return result
    initial = snapshot()
    if initial['total_available'] < 25000000:
        raise SystemExit('Preserve USD50 account reserve; no paid request.')
    before = time.monotonic()
    attempt = uuid.uuid4().hex
    event = {'attempt_id': attempt, 'task': manifest['task_id'], 'requested_model': payload['model'],
        'time_utc': datetime.now(timezone.utc).isoformat(), 'usage_known': False,
        'request_snapshot': journal.capture_request_payload(output, attempt, payload)}
    journal.append_json(output / 'attempt-starts/repair.jsonl', event)
    reply = None
    try:
        with requests.Session() as session:
            session.mount('http://', requests.adapters.HTTPAdapter(max_retries=0))
            session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
            response = session.post(base.rstrip('/') + '/chat/completions', json=payload,
                headers={'Authorization': 'Bearer ' + key}, timeout=(10, 180), allow_redirects=False)
        event['http_status'] = response.status_code
        body = response.json()
        event.update(usage=body.get('usage'), usage_known=isinstance(body.get('usage'), dict),
            reported_model=body.get('model'), request_id=response.headers.get('x-request-id') or body.get('id'))
        common.write(output / 'raw_response.json', body)
        response.raise_for_status()
        choice = body['choices'][0]
        event['finish_reason'] = choice.get('finish_reason')
        if choice.get('finish_reason') == 'length':
            raise ValueError('Truncated response, no retry.')
        value = decode_judge_reply(choice['message']['content'])
        sql = value.get('sql') if isinstance(value, dict) else None
        _, names = _query(sql)
        exposed = {row['alias'].casefold() for row in common.read(prepared / 'frozen/observations.json')['source_bridge']}
        if set(names) - exposed:
            raise ValueError('Candidate refers to an unexposed input.')
        reply = value
    except Exception as exc:
        event['error_type'] = type(exc).__name__
        event['error_detail'] = str(exc)[:300].replace(key, '[REDACTED]')
    finally:
        event['elapsed_seconds'] = time.monotonic() - before
        journal.append_json(output / 'usage-ledger/repair.jsonl', event)
        common.write(output / 'terminal.json', {'model_calls': 1, 'grant_closed': True,
            'paid_retries': 0, 'usage_known': event['usage_known'], 'candidate_parsed': reply is not None})
        time.sleep(max(0, 60 - (time.monotonic() - before)))
        try:
            final = snapshot()
            billing = {'initial': initial, 'final': final,
                'observed_account_delta_usd': (initial['total_available'] - final['total_available']) / 500000}
        except Exception as exc:
            billing = {'initial': initial, 'final_error_type': type(exc).__name__, 'observed_account_delta_usd': None}
        common.write(output / 'billing.json', billing)
    if reply is None:
        print(json.dumps({'model_calls': 1, 'candidate': 'rejected', 'reason': event.get('error_type'),
                          'cost_usd': billing['observed_account_delta_usd']}))
        return
    common.write(output / 'candidate_response.json', reply)
    file = output / 'candidate.sql'
    file.write_text(reply['sql'], encoding='utf-8')
    rebuild_output = output.parent / (output.name + '_rebuild')
    rebuild(prepared, rebuild_output, candidate_sql=file, score=True)
    report = common.read(rebuild_output / 'rebuild_report.json')
    common.write(output / 'diagnostic_result.json', {'model_calls': 1,
        'observed_cost_usd': billing['observed_account_delta_usd'], 'rebuild': report,
        'scope': 'One post-hoc module repair, not a fresh full-task agent run or cohort accuracy.'})
    print(json.dumps({'model_calls': 1, 'cost_usd': billing['observed_account_delta_usd'],
                      'rebuild_report': str(rebuild_output / 'rebuild_report.json')}))


if __name__ == '__main__':
    main()
