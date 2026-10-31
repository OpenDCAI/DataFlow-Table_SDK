"""One bounded semantic decision, followed by an offline deterministic candidate.

No SQL generation, paid retries or cohort expansion. Uses an offline proof and
durable request accounting. A saved-project counterfactual is not a fresh run.
"""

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
from tableflow.extraction.core.aggregate_population import independent_average_candidate
from tableflow.extraction.core.judge_reply import decode_judge_reply
from prepare_aggregate_repair_diagnostic import rebuild
import run_portfolio_selection as common


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepared', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    prepared, output = args.prepared.resolve(), args.output.resolve()
    if not prepared.is_relative_to(ROOT / 'runs') or not output.is_relative_to(ROOT / 'runs') or output.exists():
        raise SystemExit('Existing owned preparation and fresh paid output required.')
    manifest = common.read(prepared / 'manifest.json')
    for relative, expected in manifest['runtime_hashes'].items():
        if common.digest(ROOT / relative) != expected:
            raise SystemExit('Offline runtime changed; no paid call.')
    for relative, expected in manifest['frozen_hashes'].items():
        if common.digest(prepared / relative) != expected:
            raise SystemExit('Frozen preparation changed; no paid call.')
    payload = common.read(prepared / 'frozen/classification_request.json')
    # The decision is intent only, not SQL, a reference score or guessed values.
    if payload.get('max_tokens') != 256 or len(json.dumps(payload)) > 24000:
        raise SystemExit('Classifier payload exceeds the small diagnostic boundary.')
    output.mkdir(parents=True)
    common.write(output / 'experiment_manifest.json', {'maximum_model_calls': 1, 'automatic_retries': False,
        'generate_sql': False, 'benchmark_accuracy_verified': False, 'prepared_manifest_sha256': common.digest(prepared / 'manifest.json'),
        'request_payload_sha256': common.digest(prepared / 'frozen/classification_request.json'),
        'runtime_hashes': {str(path.relative_to(ROOT)): common.digest(path) for path in [Path(__file__).resolve(),
            ROOT / 'src/tableflow/extraction/core/aggregate_population.py',
            ROOT / 'src/tableflow/extraction/core/judge_reply.py']}})
    runpy.run_path(str(ROOT / 'config.local.py'))
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    journal = common.load('aggregate_journal', common.SCRIPTS / 'run_extraction_baseline.py')
    quota_api = common.load('aggregate_quota', common.SCRIPTS / 'run_spider2_module_paired.py')
    def snapshot():
        quota = quota_api.quota_snapshot(base, key)
        journal.append_json(output / 'quota_checks.jsonl', {'checked_utc': datetime.now(timezone.utc).isoformat(), 'quota': quota})
        return quota
    initial = snapshot()
    initial_time = time.monotonic()
    if initial['total_available'] < 25000000:
        raise SystemExit('Preserve USD50 reserve, no model call.')
    attempt = uuid.uuid4().hex
    event = {'attempt_id': attempt, 'task': manifest['task_id'], 'requested_model': payload['model'],
        'time_utc': datetime.now(timezone.utc).isoformat(), 'usage_known': False,
        'request_snapshot': journal.capture_request_payload(output, attempt, payload)}
    journal.append_json(output / 'attempt-starts/classifier.jsonl', event)
    started, reply = time.monotonic(), None
    try:
        with requests.Session() as session:
            session.mount('http://', requests.adapters.HTTPAdapter(max_retries=0))
            session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
            response = session.post(base.rstrip('/') + '/chat/completions', json=payload,
                headers={'Authorization': 'Bearer ' + key}, timeout=(10, 90), allow_redirects=False)
        event['http_status'] = response.status_code
        body = response.json()
        event.update(usage=body.get('usage'), usage_known=isinstance(body.get('usage'), dict),
                     reported_model=body.get('model'), request_id=body.get('id'))
        response.raise_for_status()
        common.write(output / 'raw_response.json', body)
        choice = body['choices'][0]
        if choice.get('finish_reason') == 'length':
            raise ValueError('Truncated semantic decision, no retry.')
        reply = decode_judge_reply(choice['message']['content'])
        if (not isinstance(reply, dict) or set(reply) != {'decision', 'quote'}
                or reply['decision'] not in {'independent', 'complete_case', 'uncertain'}):
            raise ValueError('Invalid semantic decision, no retry.')
    except Exception as exc:
        event['error_type'] = type(exc).__name__
        reply = None
    finally:
        event['elapsed_seconds'] = time.monotonic() - started
        journal.append_json(output / 'usage-ledger/classifier.jsonl', event)
        time.sleep(max(0, 60 - (time.monotonic() - initial_time)))
        try:
            final = snapshot()
            billing = {'initial': initial, 'final': final,
                'observed_account_delta_usd': (initial['total_available'] - final['total_available']) / 500000}
        except Exception as exc:
            billing = {'initial': initial, 'final_error_type': type(exc).__name__, 'observed_account_delta_usd': None}
        common.write(output / 'billing.json', billing)
        common.write(output / 'terminal.json', {'model_calls': 1, 'grant_closed': True,
                                               'paid_retries': 0, 'usage_known': event['usage_known']})
    if reply is None:
        common.write(output / 'candidate_decision.json', {'status': 'kept', 'reason': 'invalid_or_failed_decision'})
        return
    public = json.loads(payload['messages'][1]['content'])
    documentation = public['public_question'] + '\n' + json.dumps(public['public_model_contract'], ensure_ascii=False)
    candidate = independent_average_candidate(public['original_sql'], decision=reply['decision'],
        evidence_quote=reply['quote'], documentation=documentation)
    common.write(output / 'candidate_decision.json', {**candidate, 'semantic_reply': reply,
        'intent_scope': 'No caller non-null group requirement; public test declarations do not authorize dropping entities.'})
    if candidate['status'] != 'candidate':
        return
    file = output / 'candidate.sql'
    file.write_text(candidate['sql'], encoding='utf-8')
    rebuild(prepared, output.parent / (output.name + '_rebuild'), candidate_sql=file, score=True)
    print(json.dumps({'classifier_calls': 1, 'candidate': candidate['status'],
                      'observed_cost_usd': billing['observed_account_delta_usd'], 'fresh_benchmark_score': None}))


if __name__ == '__main__':
    main()
