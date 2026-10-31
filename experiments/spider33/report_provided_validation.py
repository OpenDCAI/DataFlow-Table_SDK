"""Read-only aggregation of the authorized fresh validation; never dispatch APIs."""

from collections import Counter
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))
from extraction.spider2_dbt.provided_completion import trial_proof_ready


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'
REPORT = load('provided_validation_existing_report', SCRIPTS / 'report_spider2_module_generalization.py')
QUEUE = load('provided_validation_existing_queue', SCRIPTS / 'run_spider2_module_paired.py')


def summarize(prepared):
    prepared = prepared.resolve()
    if not prepared.is_relative_to(ROOT / 'runs'):
        raise ValueError('Owned prepared validation required.')
    run = prepared / 'paid_controller'
    jobs = REPORT.read(prepared / 'jobs.json')
    auth = REPORT.read(prepared / 'paid_launch.json')
    progress = REPORT.read(run / 'progress.json')
    planned = {(job['task_id'], job['profile']) for job in jobs}
    actual = {(job['task_id'], job['profile']) for job in progress['jobs']}
    if len(jobs) != 62 or len(planned) != 62 or len(progress['jobs']) != 62 or planned != actual:
        raise ValueError('Exactly the authorized fixed62 required; no dropped/added/duplicate jobs.')
    if auth['workers'] != 4 or auth['max_shared_requests_per_task'] != 20 or auth['automatic_retries'] is not False:
        raise ValueError('Authorization policy differs from the approved validation.')
    report = REPORT.collect(run)
    archive = prepared / 'runtime_snapshot'
    terminal = progress['state'] == 'completed' and progress['workers_active'] == 0
    runtime_root = archive if terminal and archive.is_dir() else ROOT
    if runtime_root != ROOT and not runtime_root.resolve().is_relative_to(prepared):
        raise ValueError('Archived runtime escapes the owned validation directory.')
    lock_errors = QUEUE.runtime_lock_errors(runtime_root, REPORT.read(prepared / 'runtime_lock.json'))
    rows, mechanisms, proof_errors = [], {}, []
    by_id = {row['task_id']: row for row in report['rows']}
    for job in progress['jobs']:
        identity = job['task_id']
        if identity not in by_id:
            continue
        row = dict(by_id[identity])
        summary = REPORT.read(run / job['id'] / 'trial/summary.json')
        proof = REPORT.read(run / job['id'] / 'preflight/preflight.json')
        if not trial_proof_ready(proof, 'all_missing'):
            proof_errors.append(identity)
        metadata = summary['record'].get('metadata') or {}
        mechanism = QUEUE.delivery_mechanism(metadata)
        row['delivery_mechanism'] = mechanism
        row['request_limit'] = summary['request_budget']['limit']
        row['requests_within_limit'] = (type(row['model_requests']) is int
            and type(row['request_limit']) is int and 0 <= row['request_limit'] <= 20
            and 0 <= row['model_requests'] <= row['request_limit'])
        category = mechanisms.setdefault(mechanism, Counter())
        category['completed'] += 1
        category['valid_outcomes'] += row['success'] is not None
        category['submitted'] += summary['score']['submitted']
        category['correct'] += int(row['success'] == 1)
        rows.append(row)
    valid = [row for row in rows if row['success'] is not None]
    correct = sum(row['success'] == 1 for row in valid)
    complete = (progress['state'] == 'completed' and progress['workers_active'] == 0
        and len(valid) == 62 and len(rows) == 62
        and all(job['state'] == 'completed' for job in progress['jobs']))
    baseline = REPORT.read(ROOT / 'runs/spider33_20261024/baseline_attribution_r1/report.json')
    baseline_correct = set(baseline['no_model_baseline_correct_ids'])
    fresh_correct = {row['task_id'] for row in valid if row['success'] == 1}
    fresh_wrong = {row['task_id'] for row in valid if row['success'] == 0}
    account_file = run / 'pilot_accounting.json'
    account = REPORT.read(account_file) if account_file.is_file() else None
    initial, latest = progress.get('initial_gateway_quota'), progress.get('gateway_quota')
    if account and account.get('final'):
        latest = account['final']
    delta = ((initial['total_available'] - latest['total_available']) / 500000
             if initial and latest and initial['total_granted'] == latest['total_granted'] else None)
    budget_ok = all(row['requests_within_limit'] for row in rows)
    result = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'state': progress['state'],
        'kind': 'fresh_fixed62_pipeline_validation_with_provided_input_attribution',
        'complete': complete, 'fixed_denominator': 62, 'completed': len(rows), 'valid_outcomes': len(valid),
        'official_correct': correct, 'pending_or_unscored': 62 - len(valid),
        'accuracy': correct / 62 if complete else None,
        'confirmed_correct_over_fixed62': correct / 62,
        'completed_subset_accuracy': correct / len(valid) if valid else None,
        'requests_within_budget': budget_ok, 'runtime_lock_errors': lock_errors, 'invalid_preflight_proofs': proof_errors,
        'runtime_verification_source': str(runtime_root.relative_to(ROOT)) if runtime_root != ROOT else 'current_worktree',
        'target_verified': complete and not lock_errors and not proof_errors and budget_ok and correct >= 21,
        'mechanisms': {key: dict(value) for key, value in mechanisms.items()},
        'baseline_attribution': {'no_model_baseline_correct': len(baseline_correct),
            'also_correct_without_models': sorted(fresh_correct & baseline_correct),
            'baseline_failed_fresh_pipeline_passed': sorted(fresh_correct - baseline_correct),
            'baseline_passed_fresh_pipeline_failed': sorted(fresh_wrong & baseline_correct),
            'scope': 'Pipeline attribution, not proof of newly inferred SQL expressions.'},
        'usage': report['usage'], 'observed_account_delta_usd': delta,
        'account_cost_scope': 'Observed account movement, not a per-request invoice or hard cap.',
        'historical_answers_merged': False, 'workers_active': progress['workers_active'],
        'circuit_breaker': progress['circuit_breaker'], 'rows': rows}
    return result


if __name__ == '__main__':
    prepared = ROOT / 'runs/spider33_20261024/provided_validation_r2'
    result = summarize(prepared)
    REPORT.atomic_text(prepared / 'fresh_report.json', json.dumps(result, indent=2) + '\n')
    print(json.dumps({key: value for key, value in result.items() if key not in {'rows', 'baseline_attribution'}}))
