"""Paired repair ablation with an identical, context-verified historical first response."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

import run_upgrade_crossbench as common
from eval_file_io import write_json_atomic as write

ROOT = Path(__file__).resolve().parents[1]


def events(folder):
    return [json.loads(line) for path in folder.glob('*.jsonl')
            for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def validate_initial_context(messages, model, max_tokens, request):
    if messages != request['messages'] or max_tokens != request['max_tokens'] or model != request['model']:
        raise AssertionError('Shared response context mismatch; no model dispatch allowed.')


def run(args):
    variant = args.output.resolve()
    manifest = common.read(variant / 'manifest.json')
    for name, expected in manifest['source_sha256'].items():
        if hashlib.sha256((variant / name).read_bytes()).hexdigest() != expected:
            raise ValueError('Frozen source changed.')
    job = next(job for job in manifest['jobs'] if job['id'] == args.job)
    destination = variant / 'jobs' / args.job
    source_job = args.seed_root.resolve() / 'jobs' / args.job
    starts = events(source_job / 'attempt-starts')
    initial = starts[0]
    request = common.read(source_job / initial['request_snapshot']['path'])
    receipts = [row for row in events(source_job / 'usage-ledger') if row.get('attempt_id') == initial['attempt_id']]
    completions = [row for row in events(source_job / 'completion-samples') if row.get('attempt_id') == initial['attempt_id']]
    if len(receipts) != 1 or len(completions) != 1 or receipts[0]['http_status'] != 200 or not receipts[0].get('usage_known'):
        raise ValueError('A complete known-usage historical first response is required.')
    journal = common.load('shared_initial_journal', ROOT / 'packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py')
    journal.activate_source_root(str(variant / 'source'))
    from tableflow.extraction import ExtractionEntry
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
    from tableflow_bench.extraction.hdrbench import load_case, build_datasource_specs, compare_result
    destination.mkdir(parents=True, exist_ok=True)
    verified = []
    original_chat = OpenAISQLAgent._chat
    def shared_chat(self, messages, *, max_tokens=1200):
        if not verified:
            validate_initial_context(messages, self.config.model_name, max_tokens, request)
            verified.append(True)
            return {'content': completions[0]['content'], 'finish_reason': completions[0].get('finish_reason'),
                    'usage': {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0, 'cost': 0,
                              'usage_known': True, 'historical_response_reused': True}}
        if args.phase == 'preflight':
            raise RuntimeError('Offline preflight does not issue additional model calls.')
        return original_chat(self, messages, max_tokens=max_tokens)
    async def offline_repair(self, **kwargs):
        return kwargs['fast_result']
    if args.phase == 'paid':
        common.credentials()
        os.environ.update(EXTRACTION_DEV_CAPTURE_REQUESTS='1', EXTRACTION_DEV_CAPTURE_COMPLETIONS='1')
        journal.initialize(common.MODEL, str(destination), 'format_adaptive', stop_on_transport_error=True)
        journal._task_key = args.job
        budget_module = common.load('shared_initial_budget', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_trial.py')
        budget = budget_module.install_budget(19, SimpleNamespace(runtime_metadata={}), destination)
    else:
        budget = {'used': 0}
    case_id, level = job['task'].split('/')
    case = load_case(ROOT / 'packages/tableflow-bench/extraction/data/hdrbench_baseline15' / case_id / 'variants/A', level)
    entry = ExtractionEntry(model_name=common.MODEL, fast_model_name=common.MODEL, settings_path=None, pipeline_mode='hybrid',
        fast_context_mode='format_adaptive', fast_column_alignment=True, fast_role_bridge=True,
        fast_singular_grain=True, fast_descriptive_binding=True, repair_policy_mode='adaptive_evidence',
        repair_max_evidence_calls=2, repair_max_submissions=2,
        fast_api_base=os.environ.get('BIRD_API_BASE', 'http://offline.invalid/v1'),
        fast_api_key=os.environ.get('BIRD_API_KEY', 'offline'))
    started = time.monotonic()
    with patch.object(OpenAISQLAgent, '_chat', new=shared_chat):
        if args.phase == 'preflight':
            with patch.object(ClaudeRepairAgent, 'run', new=offline_repair), \
                 patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP in preflight')):
                entry.extract(question=case['question'], datasource_specs=build_datasource_specs(case),
                              required_columns=case['deliverable_spec'].get('required_columns') or [])
            write(destination / 'preflight/preflight.json', {'ready_for_model': bool(verified), 'actual_requests': 0})
            return
        product = entry.extract(question=case['question'], datasource_specs=build_datasource_specs(case),
                                required_columns=case['deliverable_spec'].get('required_columns') or [])
    score = compare_result((product.get('query_result_data') or {}).get('data') or [], case['gold_csv'], case['deliverable_spec'])
    receipt_rows = events(destination / 'usage-ledger')
    start_rows = events(destination / 'attempt-starts')
    valid = (bool(verified) and len(receipt_rows) == len(start_rows) == budget['used']
             and all(row.get('http_status') == 200 and row.get('usage_known') for row in receipt_rows)
             and not (destination / 'stop-requested').exists())
    write(destination / 'product_result.json', product)
    write(destination / 'shared_initial_response.json', {'source': str(source_job),
        'attempt_id': initial['attempt_id'], 'request_sha256': initial['request_snapshot']['sha256'],
        'historical_usage': receipts[0]['usage'], 'reserved_historical_model_steps': 1,
        'new_request_limit': 19, 'fresh_end_to_end_run': False, 'context_equal': bool(verified)})
    write(destination / 'outcome.json', {**job, 'valid': valid, 'correct': bool(product.get('success') and score['match']),
        'execution_success': bool(product.get('success')), 'score': score, 'calls': budget['used'],
        'model_steps_including_shared_first': 1 + budget['used'], 'seconds': time.monotonic() - started,
        'escalated': (product.get('hybrid_metrics') or {}).get('escalated'),
        'shared_initial_request_sha256': initial['request_snapshot']['sha256'],
        'comparison_mode': 'shared_initial_response_repair_ablation'})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--job', required=True)
    parser.add_argument('--seed-root', type=Path, required=True)
    parser.add_argument('--phase', choices=['preflight', 'paid'], required=True)
    run(parser.parse_args())
