"""Small real-caller protocol check, never a benchmark score or formal recovery."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import requests

import run_claude_our_formal as formal
from eval_quota import spent_usd
from eval_model_windows import observed_plan_spend


ROOT = formal.ROOT
MODELS = ('claude-sonnet-5', 'gpt-5.6-terra', 'deepseek-v4-flash')


def run(output, model, request_snapshot=None, *, allow_eof_object_closure=False,
        cycle_plan_path=None, provider_json_mode=True, stages=None):
    if output.exists():
        raise ValueError('A fresh diagnostic directory is required; no automatic retry.')
    formal.common.credentials()
    key, base = os.environ['BIRD_API_KEY'], os.environ['BIRD_API_BASE']
    opening = formal.query_quota()
    if opening['total_available'] <= 20 * 500000:
        raise ValueError('The original USD20 physical reserve prevents any dispatch.')
    cycle_plan = formal.read(cycle_plan_path) if cycle_plan_path else None
    if cycle_plan is not None:
        if (cycle_plan['model'] != model or cycle_plan['observed_stop_usd'] > 350
                or cycle_plan['reserve_usd'] < 20):
            raise ValueError('Diagnostic must retain the original model-cycle financial policy.')
        if observed_plan_spend(cycle_plan, opening) >= cycle_plan['observed_stop_usd']:
            raise ValueError('Original cumulative model-cycle stop prevents diagnostic dispatch.')
    selected_stages = tuple(stages or ('direct_sql', 'interactive_action', 'internal_repair_plan'))
    if not selected_stages or not set(selected_stages) <= {
            'direct_sql', 'interactive_action', 'internal_repair_plan', 'knowledge_lookup'}:
        raise ValueError('Explicit supported synthetic stages are required.')
    output.mkdir(parents=True)
    snapshot = formal.read(request_snapshot) if request_snapshot else None
    if snapshot and (snapshot.get('model') != model or not isinstance(snapshot.get('messages'), list)):
        raise ValueError('Replay requires the original requested model and a saved message list.')
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    transport = formal.common.load('protocol_smoke_transport', scripts / 'run_extraction_baseline.py')
    # Reuse the write-ahead journal, stream decoder and credential redaction.
    os.environ['EXTRACTION_DEV_STREAM_TRANSPORT'] = '1'
    os.environ['EXTRACTION_DEV_CAPTURE_COMPLETIONS'] = '1'
    os.environ['EXTRACTION_DEV_CAPTURE_REQUESTS'] = '1'
    transport.initialize(model, str(output), source_root=str(ROOT / 'src'), stop_on_transport_error=True)
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.agents.interactive_sql_agent import InteractiveSQLAgent, InteractiveExtractionTurn
    from tableflow.extraction.config import ExtractionConfig
    from tableflow.extraction.core.model_output import completion_usage, json_object, request_json_completion

    source_paths = ['agents/openai_sql_agent.py', 'agents/interactive_sql_agent.py', 'config.py', 'core/model_output.py']
    source = ROOT / 'src/tableflow/extraction'
    manifest = {'kind': 'shared_completion_protocol_diagnostic_not_accuracy', 'model': model,
        'source_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'source_tree_clean': subprocess.run(['git', 'diff', '--quiet', 'HEAD', '--', 'src/tableflow/extraction'],
            cwd=ROOT, check=False).returncode == 0,
        'source_sha256': {p: formal.digest(source / p) for p in source_paths},
        'opening_quota': opening, 'maximum_actual_requests': 2 * len(selected_stages), 'observed_stop_usd': 1,
        'reserve_usd': 20, 'format_retry_max_output_tokens': 4000,
        'allow_eof_object_closure': allow_eof_object_closure,
        'automatic_task_retry': False, 'formal_holds_unchanged': True,
        'provider_json_mode': provider_json_mode, 'synthetic_stages': selected_stages,
        'authorization': 'standing_small_diagnostic_authorization_and_autonomy_20261107',
        'scope': 'Three synthetic caller stages; no task/GT access, SQL execution, or formal score changes.'}
    if cycle_plan is not None:
        manifest.update(original_model_cycle_plan_sha256=formal.digest(cycle_plan_path),
                        original_model_cycle_opening_quota=cycle_plan['opening_quota'],
                        original_model_cycle_stop=cycle_plan['observed_stop_usd'],
                        original_model_cycle_debit_at_open=observed_plan_spend(cycle_plan, opening))
    if snapshot:
        manifest.update(scope='Selected historical failed-request context; no tools/SQL are executed. '
            'Format validation only, not a benchmark rerun or accuracy estimate.',
            request_snapshot_sha256=formal.digest(request_snapshot), maximum_actual_requests=2,
            original_max_tokens=snapshot.get('max_tokens'))
    formal.write(output / 'manifest.json', manifest)
    original_post, dispatched = requests.post, 0
    def guarded_post(url, *args, **kwargs):
        nonlocal dispatched
        if str(url).rstrip('/').endswith('/chat/completions'):
            current = formal.query_quota()
            if (dispatched >= manifest['maximum_actual_requests'] or current['total_available'] <= 20 * 500000
                    or spent_usd(opening, current) >= 1
                    or cycle_plan is not None and observed_plan_spend(cycle_plan, current) >= cycle_plan['observed_stop_usd']):
                raise RuntimeError('Diagnostic call/spend/reserve protection prevents dispatch.')
            if not provider_json_mode:
                payload = dict(kwargs.get('json') or {})
                payload.pop('response_format', None)
                kwargs['json'] = payload
            dispatched += 1
        response = original_post(url, *args, **kwargs)
        if str(url).rstrip('/').endswith('/chat/completions'):
            body = response.json()
            choices = body.get('choices') or []
            formal.write(output / 'visible-replies' / (response._tableflow_attempt_id + '.json'), {
                'attempt_id': response._tableflow_attempt_id, 'task': transport._task_key,
                'content': (choices[0].get('message') or {}).get('content') if choices else None,
                'finish_reason': choices[0].get('finish_reason') if choices else None,
                'usage': body.get('usage'), 'reported_model': body.get('model')})
        return response
    requests.post = guarded_post
    interactive = InteractiveSQLAgent(model=model, api_base=base, api_key=key,
        timeout_seconds=120, format_retry_max_output_tokens=4000,
        allow_eof_object_closure=allow_eof_object_closure)
    interactive._MAX_TRANSIENT_REQUEST_RETRIES = 0
    direct = OpenAISQLAgent(ExtractionConfig(model_name=model, fast_request_timeout_seconds=120,
        format_retry_max_output_tokens=4000, allow_eof_object_closure=allow_eof_object_closure),
        api_base=base, api_key=key)
    turn = InteractiveExtractionTurn(task_id='synthetic-protocol', mode='interactive', phase=1,
        objective='Return one value using SELECT 1 AS value.', feedback='',
        allowed_actions=('submit_sql',), action_descriptions={'submit_sql': 'Supply read-only SQL.'})
    messages = [{'role': 'user', 'content': 'Return exactly one JSON object with action submit_sql and '
        'arguments containing sql SELECT 1 AS value. No prose or Markdown.'}]
    results, failed = [], False
    stages = ('historical_action_context',) if snapshot else selected_stages
    for stage in stages:
        transport._task_key = 'synthetic-protocol/' + stage
        started = time.monotonic()
        try:
            if stage == 'historical_action_context':
                def request(outgoing, limit):
                    payload = {**snapshot, 'messages': outgoing}
                    if limit is None:
                        payload.pop('max_tokens', None)
                    else:
                        payload['max_tokens'] = limit
                    response = requests.post(base.rstrip('/') + '/chat/completions',
                        headers={'Authorization': 'Bearer ' + key}, json=payload, timeout=(15, 180))
                    response.raise_for_status()
                    return response.json()
                def validate(action):
                    if not isinstance(action.get('action'), str) or not isinstance(action.get('arguments'), dict):
                        raise ValueError('An action name and arguments object are required.')
                    return action
                _, _ = request_json_completion(request, snapshot['messages'],
                    max_tokens=snapshot.get('max_tokens'), retry_max_tokens=4000, validate=validate,
                    allow_eof_object_closure=allow_eof_object_closure)
                valid = True
            elif stage == 'direct_sql':
                reply = direct._chat([{'role': 'user', 'content':
                    'Return JSON only with sql equal to SELECT 1 AS value.'}], max_tokens=500)
                payload = json_object(reply['content'], first_object_only=True)
                valid = bool(str(payload.get('sql') or '').strip())
            elif stage == 'interactive_action':
                action, _ = interactive._request_decision(messages, turn)
                valid = action['action'] == 'submit_sql' and bool(action['arguments'].get('sql'))
            elif stage == 'knowledge_lookup':
                lookup_turn = InteractiveExtractionTurn(task_id='synthetic-protocol', mode='interactive', phase=1,
                    objective='Retrieve the definition named Example Quality Index (EQI).', feedback='',
                    allowed_actions=('get_knowledge_definition',),
                    action_descriptions={'get_knowledge_definition': 'arguments.knowledge_name must contain the complete requested name.'})
                action, _ = interactive._request_decision([{'role': 'user', 'content':
                    'Return get_knowledge_definition with arguments.knowledge_name equal to Example Quality Index (EQI).'}], lookup_turn)
                valid = action['action'] == 'get_knowledge_definition' and action['arguments'].get('knowledge_name') == 'Example Quality Index (EQI)'
            else:
                plan, _ = interactive._request_external_repair_plan([], turn, {'failure_class': 'execution_binding',
                    'execution_message': 'Unknown column account_id. Public schema has accounts(id INTEGER).',
                    'semantic_contract': {}})
                valid = plan['recommended_action'] == 'submit_sql' and 'sql' not in plan
            results.append({'stage': stage, 'protocol_valid': valid,
                'elapsed_seconds': round(time.monotonic() - started, 3),
                **({'internal_route_fallback': bool(plan.get('protocol_recovery'))} if stage == 'internal_repair_plan' else {})})
            if not valid:
                failed = True
                break
        except Exception as error:
            results.append({'stage': stage, 'protocol_valid': False, 'error_type': type(error).__name__,
                'elapsed_seconds': round(time.monotonic() - started, 3)})
            failed = True
            break
    starts, receipts = [], []
    for directory, target in (('attempt-starts', starts), ('usage-ledger', receipts)):
        for path in (output / directory).glob('*.jsonl'):
            target.extend(json.loads(line) for line in path.read_text(encoding='utf-8').splitlines())
    if len({r['attempt_id'] for r in starts}) != len(starts) or len({r['attempt_id'] for r in receipts}) != len(receipts):
        raise ValueError('Duplicate journal identities; manual accounting review required.')
    closing = formal.query_quota()
    summary = {'kind': manifest['kind'], 'model': model, 'stages': results,
        'state': 'failed' if failed else 'protocol_check_passed_not_benchmark_accuracy',
        'starts': len(starts), 'receipts': len(receipts),
        'unmatched_requests': len({r['attempt_id'] for r in starts} - {r['attempt_id'] for r in receipts}),
        'unknown_usage': sum(not completion_usage({'usage': r.get('usage')})['usage_known'] for r in receipts),
        'http_errors': sum(r.get('http_status') != 200 for r in receipts),
        'input_tokens': sum(completion_usage({'usage': r.get('usage')})['input_tokens'] for r in receipts),
        'output_tokens': sum(completion_usage({'usage': r.get('usage')})['output_tokens'] for r in receipts),
        'observed_account_debit_usd': spent_usd(opening, closing), 'closing_quota': closing,
        'accuracy_estimate': None, 'formal_holds_unchanged': True}
    if cycle_plan is not None:
        summary.update(original_model_cycle_debit_at_close=observed_plan_spend(cycle_plan, closing),
                       original_financial_origin_reset=False)
    if (len(starts) != dispatched or len(receipts) != dispatched
            or summary['unmatched_requests'] or summary['unknown_usage'] or summary['http_errors']):
        summary['state'] = 'accounting_or_transport_review_required'
    formal.write(output / 'summary.json', summary)
    print(json.dumps(summary), flush=True)
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', choices=MODELS, required=True)
    parser.add_argument('--request-snapshot', type=Path)
    parser.add_argument('--allow-eof-object-closure', action='store_true')
    parser.add_argument('--model-cycle-plan', type=Path, required=True)
    parser.add_argument('--without-provider-json-mode', action='store_true')
    parser.add_argument('--stage', action='append', choices=(
        'direct_sql', 'interactive_action', 'internal_repair_plan', 'knowledge_lookup'))
    args = parser.parse_args()
    run(args.output.resolve(), args.model, args.request_snapshot.resolve() if args.request_snapshot else None,
        allow_eof_object_closure=args.allow_eof_object_closure,
        cycle_plan_path=args.model_cycle_plan.resolve(), provider_json_mode=not args.without_provider_json_mode,
        stages=args.stage)
