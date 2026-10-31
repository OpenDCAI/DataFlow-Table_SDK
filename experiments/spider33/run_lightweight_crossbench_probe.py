"""Four public-order HDR smoke tasks, eight real requests maximum, no retries."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import threading
from urllib.parse import urlparse

import requests

import launch_worklist_validation as launch
import prepare_worklist_validation as prep

ROOT = prep.ROOT
DEFAULT = ROOT / 'runs/spider33_20261025/lightweight_crossbench_fresh4_r1'


def run(output):
    if output.exists() or not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('Fresh owned diagnostic output required; no retries.')
    bench = ROOT / 'packages/tableflow-bench/extraction/data/hdrbench_baseline15'
    cases = sorted(path for path in bench.iterdir() if (path / 'variants/A/manifest_public.json').is_file())
    tasks = [{'case_id': cases[0].name, 'level': level} for level in ('l0', 'l1', 'l2', 'l3')]
    source = output / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction', ignore=shutil.ignore_patterns('__pycache__'))
    hashes = {str(file.relative_to(source)): prep.digest(file) for file in source.rglob('*.py')}
    prep.write(output / 'diagnostic_config.json', {'tasks': tasks, 'selection': 'First public case in lexical order, all four levels, no observed outcome selection.',
        'maximum_actual_requests': 8, 'automatic_retry': False, 'sources': hashes,
        'not_a_full_benchmark': True, 'authorization': 'Standing low-cost testing approval; 2026-10-25 continuation permits freer testing.'})
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    if urlparse(os.environ['BIRD_API_BASE']).netloc != '39.96.222.203:3000':
        raise ValueError('Only the previously authorized gateway may be used.')
    baseline = launch.load('lightweight_crossbench_baseline', prep.SCRIPTS / 'run_extraction_baseline.py')
    queue = launch.load('lightweight_crossbench_quota', prep.SCRIPTS / 'run_spider2_module_paired.py')
    quota = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
    original = prep.read(ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3/paid_controller/progress.json')
    if quota['total_available'] <= original['initial_gateway_quota']['total_available'] - 10000000:
        raise ValueError('Do not dispatch diagnostics after the original observed USD20 stop.')
    for name in ('COLUMN_ALIGNMENT', 'ROLE_BRIDGE', 'SINGULAR_GRAIN', 'DESCRIPTIVE_BINDING', 'CAPTURE_REQUESTS', 'CAPTURE_COMPLETIONS'):
        os.environ['EXTRACTION_DEV_' + name] = '1'
    for name in ('SEMANTIC_REVIEW', 'SEMANTIC_PLANNING', 'EVIDENCE_CHECKS', 'POPULATION_REVIEW', 'PRECISION_REVIEW'):
        os.environ['EXTRACTION_DEV_' + name] = '0'
    os.environ['EXTRACTION_DEV_FAST_MAX_OUTPUT_TOKENS'] = '1200'
    os.environ['EXTRACTION_DEV_REQUEST_TIMEOUT'] = '90'
    baseline.initialize('claude-sonnet-5', str(output), 'format_adaptive', str(source), stop_on_transport_error=True)
    recorded = requests.sessions.Session.request
    lock, count = threading.Lock(), [0]
    host = urlparse(os.environ['BIRD_API_BASE']).hostname

    def bounded(session, method, url, *args, **kwargs):
        if method.upper() == 'POST' and urlparse(url).hostname == host and urlparse(url).path.endswith('/chat/completions'):
            with lock:
                if (output / 'stop-requested').exists():
                    raise RuntimeError('Diagnostic stopped before another upstream request')
                if count[0] >= 8:
                    raise RuntimeError('Diagnostic eight-request budget exhausted before dispatch')
                count[0] += 1
        return recorded(session, method, url, *args, **kwargs)

    records = []
    requests.sessions.Session.request = bounded
    try:
        for task in tasks:
            if count[0] >= 8 or (output / 'stop-requested').exists():
                break
            row = baseline.run_task((str(bench / task['case_id']), task['level'], 'claude-sonnet-5', str(output)))
            baseline.append_json(output / 'records.jsonl', row)
            records.append(row)
            print(json.dumps({'task': row['task'], 'correct': row['correct'], 'actual_requests_so_far': count[0]}), flush=True)
    finally:
        requests.sessions.Session.request = recorded
    summary = baseline.summarize(output, records, len(tasks))
    prep.write(output / 'diagnostic_receipt.json', {'actual_requests': count[0], 'maximum_actual_requests': 8,
        'scope': 'Fresh four-task smoke only; cannot replace the prior full60 score or isolate causal gain.',
        'shared_account_delta_not_attributable_to_this_probe': True, 'summary': summary})
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=DEFAULT)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    if not args.run_models:
        raise SystemExit('Use --run-models for the explicitly bounded low-cost diagnostic.')
    run(args.output.resolve())
