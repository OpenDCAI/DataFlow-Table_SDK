"""One frozen 62-task measurement; no historical answer union or paid retries."""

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
import statistics
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'runs/spider33_20261022'
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'


def policy_options(name):
    if name == 'legacy_adaptive':
        return {'candidate': 'adaptive', 'context': 'prefix', 'inputs': 'all'}
    if name == 'input_catalog':
        return {'candidate': 'off', 'context': 'input_aware', 'inputs': 'logical_catalog'}
    raise ValueError('Unknown cohort policy.')


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(payload, indent=2), encoding='utf-8')
    temporary.replace(path)


def canonical(hashes):
    return {key.replace('\\', '/'): value for key, value in hashes.items()}


def report(output):
    manifest = json.loads((output / 'experiment_manifest.json').read_text(encoding='utf-8'))
    prior = json.loads((ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json').read_text(encoding='utf-8'))
    expected = {row['task_id'] for row in prior['rows'] if row['profile'] == 'enhanced'}
    if len(expected) != 62 or len(manifest['task_ids']) != 62 or set(manifest['task_ids']) != expected:
        raise ValueError('The measurement must retain exactly the predeclared 62-task cohort.')
    rows = []
    for path in (output / 'cohort').glob('*/trial/summary.json'):
        result = json.loads(path.read_text(encoding='utf-8'))
        record, score = result['record'], result['score']
        provenance = canonical(record.get('metadata', {}).get('module_source_hashes') or {}) == manifest['source_hashes']
        errors = [row['error'] for row in score['rows'] if row.get('error')]
        valid = record.get('error_class') != 'infra_failure' and not errors and provenance
        rows.append({'task_id': result['task_id'], 'correct': int(score['correct']),
            'submitted': int(score['submitted']), 'valid_outcome': valid, 'source_provenance_verified': provenance,
            'module_calls': result['module_calls'], 'error_class': record.get('error_class'), 'score_errors': errors,
            'requests': result['request_budget']['used'], 'elapsed_seconds': record['elapsed_seconds'],
            'usage': result['usage'], 'summary': str(path)})
    ids = [row['task_id'] for row in rows]
    if len(ids) != len(set(ids)) or set(ids) - set(manifest['task_ids']):
        raise ValueError('Duplicate or undeclared task result; refusing to aggregate.')
    progress_file = output / 'cohort/progress.json'
    progress = json.loads(progress_file.read_text(encoding='utf-8')) if progress_file.exists() else {}
    valid = [row for row in rows if row['valid_outcome']]
    correct = sum(row['correct'] for row in valid)
    complete = (len(valid) == len(manifest['task_ids']) and progress.get('workers_active') == 0
                and progress.get('state') == 'completed')
    lock_errors = []
    for name, expected in manifest['runtime_hashes'].items():
        path = ROOT / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            lock_errors.append(name)
    result = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'complete': complete,
        'fixed_denominator': len(manifest['task_ids']), 'valid_outcomes': len(valid),
        'official_correct': correct, 'fixed_cohort_accuracy_lower_bound': correct / len(manifest['task_ids']),
        'submitted': sum(row['submitted'] for row in rows), 'pending_or_unscored': len(manifest['task_ids']) - len(valid),
        'requests_within_budget': all(row['requests'] <= 20 for row in rows),
        'runtime_lock_errors': lock_errors,
        'target_verified': complete and not lock_errors and correct / len(manifest['task_ids']) >= .33
                           and all(row['requests'] <= 20 for row in rows),
        'mean_latency_seconds': statistics.mean(row['elapsed_seconds'] for row in valid) if valid else None,
        'p50_latency_seconds': statistics.median(row['elapsed_seconds'] for row in valid) if valid else None,
        'historical_answers_merged': False, 'rows': sorted(rows, key=lambda row: row['task_id']),
        'usage': progress.get('usage'), 'circuit_breaker': progress.get('circuit_breaker'),
        'comparison_scope': 'New frozen module and connector; not a causal single-change ablation.'}
    account_file = output / 'pilot_accounting.json'
    if account_file.exists():
        result['accounting'] = json.loads(account_file.read_text(encoding='utf-8'))
    write(output / 'cohort_report.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=BASE / 'frozen_cohort_r1')
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--report-only', action='store_true')
    parser.add_argument('--prepare-only', action='store_true', help='Freeze a plan; no workers, model calls or quota reads.')
    parser.add_argument('--module-policy', choices=['legacy_adaptive', 'input_catalog'], default='legacy_adaptive')
    parser.add_argument('--workers', type=int, choices=range(1, 5), default=4)
    parser.add_argument('--maximum-spend-usd', type=float, default=15,
                        help='Observed dispatch stop, not a hard billing cap; in-flight jobs may overshoot.')
    parser.add_argument('--authorized-model-requests', type=int,
                        help='A fresh explicit full-cohort grant must cover the1240 planned calls before paid execution.')
    args = parser.parse_args()
    if sum((args.run_models, args.report_only, args.prepare_only)) > 1:
        parser.error('Choose paid execution, report-only, preparation-only, or the default offline gates.')
    if not math.isfinite(args.maximum_spend_usd) or args.maximum_spend_usd <= 0:
        parser.error('The observed spending guard must be finite and positive.')
    if args.run_models and (args.authorized_model_requests is None or args.authorized_model_requests < 1240):
        parser.error('Fresh explicit authorization for the full1240-request plan is required.')
    policy = policy_options(args.module_policy)
    maximum_spend_quota = int(args.maximum_spend_usd * 500000)
    if maximum_spend_quota < 1:
        parser.error('Spending guard is below one quota unit.')
    output = args.output.resolve()
    if not output.is_relative_to(ROOT):
        raise SystemExit('Keep this locked measurement inside the project workspace.')
    if args.report_only:
        result = report(output)
        print(json.dumps({key: result[key] for key in ('complete', 'official_correct', 'fixed_denominator',
                                                     'valid_outcomes', 'pending_or_unscored', 'target_verified')}))
        return 0
    source = output / 'frozen_source'
    if output.exists():
        raise SystemExit('Measurement exists; never restart valid tasks or silently overwrite a frozen run.')
    prior = json.loads((ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json').read_text(encoding='utf-8'))
    valid_ids = {row['task_id'] for row in prior['rows'] if row['profile'] == 'enhanced'}
    public = [json.loads(line) for line in (ROOT / 'external/spider2-upstream/spider2-dbt/examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines()]
    tasks = [row['instance_id'] for row in public if row['instance_id'] in valid_ids]
    assert len(tasks) == 62
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    runtime = set((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update(source.rglob('*.py'))
    runtime.update({Path(__file__), SCRIPTS / 'run_spider2_module_paired.py', SCRIPTS / 'run_spider2_module_trial.py',
                    SCRIPTS / 'run_extraction_baseline.py',
                    ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py',
                    ROOT / 'external/spider2-upstream/spider2-dbt/examples/spider2-dbt.jsonl',
                    ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'})
    hashes = {file.relative_to(ROOT).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest() for file in sorted(runtime)}
    manifest = {'created_utc': datetime.now(timezone.utc).isoformat(), 'task_ids': tasks,
        'fixed_denominator': 62, 'target_correct': 21, 'model': 'claude-sonnet-5', 'run_models': args.run_models,
        'shared_model_requests': 20, 'grace': 0, 'paid_task_retries': 0, 'workers': args.workers,
        'maximum_planned_model_requests': 1240, 'authorized_model_requests': args.authorized_model_requests,
        'maximum_observed_spend_quota': maximum_spend_quota, 'quota_units_per_usd': 500000,
        'guard_scope': 'Observed dispatch stop; in-flight jobs finish. Not an exact hard dollar limit.',
        'source_hashes': {file.relative_to(source).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
                          for file in sorted(source.rglob('*.py'))}, 'runtime_hashes': hashes,
        'historical_answers_merged': False, 'module_policy': args.module_policy,
        'module_mode': {**policy, 'quality_flags': 'enhanced52'},
        'request_body_capture': 'Opt-in JSON payloads, headers excluded and known key redacted.',
        'coverage': 'Same 62 valid-score cohort. Official manifest 68; source available 67. '
                    'Four unusable gold resources and the previously accepted ATP exclusion remain outside this cohort.'}
    write(output / 'experiment_manifest.json', manifest)
    write(output / 'runtime_lock.json', hashes)
    write(output / 'job_selection.json', [{'task_id': task, 'profile': 'enhanced'} for task in tasks])
    with zipfile.ZipFile(output / 'frozen_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for relative in hashes:
            archive.write(ROOT / relative, relative)
    command = [sys.executable, str(SCRIPTS / 'run_spider2_module_paired.py'),
        '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'), '--output', str(output / 'cohort'),
        '--control-source', str(source), '--enhanced-source', str(source),
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), '--workers', str(args.workers),
        '--task-ids', ','.join(tasks), '--job-selection-json', str(output / 'job_selection.json'),
        '--runtime-lock-json', str(output / 'runtime_lock.json'), '--module-quality-preset', 'enhanced',
        '--module-candidate-mode', policy['candidate'], '--module-context-mode', policy['context'],
        '--module-input-mode', policy['inputs'], '--max-model-steps', '20', '--module-max-output-tokens', '8192',
        '--module-request-timeout-seconds', '180', '--project-request-timeout-seconds', '180',
        '--scorer-timeout-seconds', '600', '--watchdog-seconds', '1800', '--quota-check-interval-seconds', '60',
        '--minimum-remaining-quota', '25000000', '--maximum-spend-quota', str(maximum_spend_quota)]
    write(output / 'dispatch_plan.json', {'argv_without_paid_flag': command,
        'maximum_model_requests': 1240, 'explicit_full_cohort_consent_required': True,
        'required_environment': {'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'},
        'per_task_offline_preflight_required': True, 'no_resume_or_retry': True})
    if args.prepare_only:
        write(output / 'preparation_report.json', {'configuration_frozen': True, 'full_cohort_preflight_complete': False,
            'model_calls': 0, 'quota_queries': 0, 'workers_launched': 0, 'fixed_denominator': 62,
            'target_correct': 21, 'module_policy': args.module_policy, 'quality_gain_verified': False,
            'next_step': 'Fresh spending decision; every task must still pass its offline gate before paid work.'})
        print(json.dumps({'configuration_frozen': True, 'model_calls': 0, 'workers_launched': 0,
                          'fixed_denominator': 62, 'module_policy': args.module_policy}))
        return 0
    if args.run_models:
        runpy.run_path(str(ROOT / 'config.local.py'))
        command.append('--run-models')
    result = subprocess.run(command, cwd=ROOT, env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'})
    write(output / 'cohort_exit.json', {'returncode': result.returncode, 'finished_utc': datetime.now(timezone.utc).isoformat()})
    if args.run_models and (output / 'cohort/quota_snapshot.json').exists():
        spec = importlib.util.spec_from_file_location('frozen_cohort_queue', SCRIPTS / 'run_spider2_module_paired.py')
        queue = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(queue)
        snapshot = json.loads((output / 'cohort/quota_snapshot.json').read_text(encoding='utf-8'))
        accounting = {'initial': snapshot.get('initial_quota'), 'checked_utc': datetime.now(timezone.utc).isoformat(),
                      'conversion_quota_per_usd': 500000, 'scope': 'Account delta; failed and unknown HTTP usage stays in ledger.'}
        try:
            accounting['final'] = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
            if accounting['initial']:
                delta = accounting['initial']['total_available'] - accounting['final']['total_available']
                accounting.update(observed_spend_quota=delta, observed_spend_usd=delta / 500000)
        except Exception as exc:
            accounting.update(final_snapshot_error=type(exc).__name__, retry_policy=queue.quota_failure_policy(exc))
        write(output / 'pilot_accounting.json', accounting)
    summary = report(output)
    print(json.dumps({key: summary[key] for key in ('complete', 'official_correct', 'fixed_denominator', 'target_verified')}))
    return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
