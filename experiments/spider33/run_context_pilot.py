"""One to three symmetric task pairs, candidates off; never expands or retries."""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'


def write(path, payload):
    path.write_text(json.dumps(payload, indent=2), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'runs/spider33_20261022/public_context_pilot_r1')
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--policy', choices=['context', 'logical', 'input_aware', 'input_aware_logical',
                                            'input_aware_catalog'], default='context')
    parser.add_argument('--task-ids', help='One to three predeclared diagnostic tasks, both arms each.')
    parser.add_argument('--maximum-spend-usd', type=float, default=3,
                        help='Observed account dispatch cutoff; active jobs can overshoot. Not an invoice cap.')
    parser.add_argument('--maximum-model-requests', type=int,
                        help='Reject the complete dispatch plan if it exceeds this authorized request count.')
    args = parser.parse_args()
    if not math.isfinite(args.maximum_spend_usd) or args.maximum_spend_usd < .000002:
        parser.error('The observed spending guard must be finite and positive.')
    maximum_spend_quota = int(args.maximum_spend_usd * 500000)
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('A fresh directory inside the project is required; no duplicate paid launches.')
    tasks = (args.task_ids.split(',') if args.task_ids else
             ['asana001', 'workday002'] if args.policy == 'context' else ['tickit002', 'workday002'])
    cohort = json.loads((ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json').read_text(encoding='utf-8'))
    allowed = {row['task_id'] for row in cohort['rows'] if row['profile'] == 'enhanced'}
    if not 1 <= len(tasks) <= 3 or len(tasks) != len(set(tasks)) or set(tasks) - allowed:
        raise SystemExit('Use one to three distinct tasks from the fixed valid cohort.')
    total_request_limit = len(tasks) * 2 * 20
    if args.maximum_model_requests is not None and not 1 <= total_request_limit <= args.maximum_model_requests:
        raise SystemExit('The full planned task/profile budget exceeds the authorized request count.')
    source = output / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    runtime = set((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update(source.rglob('*.py'))
    runtime.update({Path(__file__), SCRIPTS / 'run_spider2_module_paired.py',
                    SCRIPTS / 'run_spider2_module_trial.py', SCRIPTS / 'run_extraction_baseline.py',
                    ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py'})
    hashes = {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(runtime)}
    write(output / 'runtime_lock.json', hashes)
    write(output / 'experiment_manifest.json', {'created_utc': datetime.now(timezone.utc).isoformat(),
        'pilot_tasks': tasks, 'policy': args.policy,
        'control': 'enhanced52 flags, prefix preview, all inputs, candidates off',
        'treatment': {'context': 'same source/flags, task-relevant descriptions replace part of prefix budget',
                      'logical': 'same source/flags, literal declared upstream inputs, explicit unsupported/all-source fallback',
                      'input_aware': 'same source/flags, public descriptions and upstream definitions replace part of prefix budget',
                      'input_aware_logical': 'same source/flags, input-aware public context plus preserved literal upstream inputs; combined policy, not isolated ablation',
                      'input_aware_catalog': 'same source/flags, input-aware context plus logical inputs and at most two optional public alternatives; combined policy, not isolated ablation'
                      }[args.policy],
        'run_models': args.run_models, 'shared_request_limit': 20, 'grace': 0, 'paid_retries': 0,
        'workers': 2, 'maximum_observed_spend_quota': maximum_spend_quota, 'quota_units_per_usd': 500000,
        'guard_scope': f'Observed USD{args.maximum_spend_usd:g} dispatch stop; in-flight jobs finish and may overshoot.',
        'source_hashes': {path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in sorted(source.rglob('*.py'))}, 'runtime_hashes': hashes,
        'automatic_expansion': False, 'historical_answers_merged': False})
    manifest_file = output / 'experiment_manifest.json'
    manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
    manifest.update(maximum_planned_model_requests=total_request_limit,
                    authorized_request_limit=args.maximum_model_requests,
                    formal_project_connector=True, cached_module_fixture=False)
    write(manifest_file, manifest)
    with zipfile.ZipFile(output / 'frozen_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as bundle:
        for relative in hashes:
            bundle.write(ROOT / relative, relative)
    command = [sys.executable, str(SCRIPTS / 'run_spider2_module_paired.py'),
        '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'), '--output', str(output / 'pilot'),
        '--control-source', str(source), '--enhanced-source', str(source),
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), '--workers', '2',
        '--task-ids', ','.join(tasks), '--runtime-lock-json', str(output / 'runtime_lock.json'),
        '--module-quality-preset', 'enhanced', '--module-candidate-mode', 'off',
        '--module-context-mode', {'context': 'task_relevant', 'logical': 'prefix', 'input_aware': 'input_aware',
                                  'input_aware_logical': 'input_aware', 'input_aware_catalog': 'input_aware'}[args.policy],
        '--module-input-mode', ('logical_catalog' if args.policy == 'input_aware_catalog' else
                               'logical' if args.policy in {'logical', 'input_aware_logical'} else 'all'),
        '--max-model-steps', '20',
        '--module-max-output-tokens', '8192', '--module-request-timeout-seconds', '180',
        '--project-request-timeout-seconds', '180', '--scorer-timeout-seconds', '600',
        '--watchdog-seconds', '1800', '--minimum-remaining-quota', '25000000',
        '--maximum-spend-quota', str(maximum_spend_quota), '--quota-check-interval-seconds', '60']
    if args.run_models:
        runpy.run_path(str(ROOT / 'config.local.py'))
        command.append('--run-models')
    result = subprocess.run(command, cwd=ROOT, env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1'})
    write(output / 'pilot_exit.json', {'returncode': result.returncode, 'finished_utc': datetime.now(timezone.utc).isoformat()})
    if not args.run_models:
        progress = json.loads((output / 'pilot/progress.json').read_text(encoding='utf-8'))
        ready = (len(progress['jobs']) == 2 * len(tasks) and progress['workers_active'] == 0
                 and all(job['state'] == 'preflight_ready' for job in progress['jobs']))
        write(output / 'offline_gate_report.json', {'offline_preflight_ready': ready, 'model_calls': 0})
        print(json.dumps({'offline_preflight_ready': ready, 'model_calls': 0}))
        return result.returncode
    if args.run_models and (output / 'pilot/quota_snapshot.json').is_file():
        snapshot = json.loads((output / 'pilot/quota_snapshot.json').read_text(encoding='utf-8'))
        spec = importlib.util.spec_from_file_location('context_pilot_queue', SCRIPTS / 'run_spider2_module_paired.py')
        queue = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(queue)
        account = {'initial': snapshot.get('initial_quota'), 'checked_utc': datetime.now(timezone.utc).isoformat(),
                   'conversion_quota_per_usd': 500000, 'scope': 'Account delta, not an exact token-price invoice.'}
        try:
            account['final'] = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
            if account['initial']:
                delta = account['initial']['total_available'] - account['final']['total_available']
                account.update(observed_spend_quota=delta, observed_spend_usd=delta / 500000)
        except Exception as exc:
            account['final_snapshot_error'] = type(exc).__name__
        write(output / 'pilot_accounting.json', account)
    spec = importlib.util.spec_from_file_location('context_pilot_report', Path(__file__).with_name('pilot_report.py'))
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    summary = report.build(output)
    print(json.dumps({'complete': summary['complete'], 'next_action': summary['next_action']}))
    return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
