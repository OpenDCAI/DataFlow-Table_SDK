"""Bounded paired-module queue: offline gates, isolated workers, no paid retries."""

import argparse
import hashlib
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[4]
TRIAL = Path(__file__).with_name('run_spider2_module_trial.py')
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))
from extraction.spider2_dbt.provided_completion import trial_proof_ready


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    for attempt in range(40):
        try:
            temporary.replace(path)
            return
        except PermissionError:
            # Windows readers can briefly deny replacement of the destination.
            # Retry only publication, never the paid job or model request.
            if attempt == 39:
                raise
            time.sleep(0.05)


def delivery_mechanism(metadata):
    if metadata.get('pipeline') == 'provided_input_database_reuse_baseline':
        return 'provided_input_only'
    calls = metadata.get('extraction_module_calls') or []
    reused = sum(row.get('mechanism') == 'provided_result_reuse_not_sql_reasoning' for row in calls)
    if reused:
        return 'provided_relations_only' if reused == len(calls) else 'mixed_sql_and_reuse'
    return 'modeled_sql' if calls else 'unclassified_or_failed'


def mechanism_metrics(jobs):
    result = {}
    for job in jobs:
        if job['state'] != 'completed':
            continue
        category = job.get('delivery_mechanism', 'unclassified_or_failed')
        row = result.setdefault(category, {'completed': 0, 'submitted': 0, 'correct': 0, 'scorer_unknown': 0})
        row['completed'] += 1
        row['submitted'] += job.get('submitted', 0)
        row['correct'] += job.get('score', 0)
        row['scorer_unknown'] += bool(job.get('scorer_error'))
    return result


def runtime_lock_errors(root, hashes):
    errors = []
    for relative, expected in hashes.items():
        file = (root / relative).resolve()
        if not file.is_relative_to(root.resolve()):
            errors.append({'file': relative, 'reason': 'unsafe_runtime_lock_path'})
        elif not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != expected:
            errors.append({'file': relative, 'reason': 'locked_runtime_changed'})
    return errors


def ledger_totals(output):
    totals = Counter()
    fatal = []
    for file in output.glob('*/trial/usage-ledger/*.jsonl'):
        for line in file.read_text(encoding='utf-8').splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue  # A live writer may have an incomplete final line.
            usage = row.get('usage') or {}
            totals['requests_completed'] += 1
            totals['input_tokens'] += int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
            totals['output_tokens'] += int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
            totals['cached_input_tokens'] += int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
            totals['unknown_usage'] += int(not row.get('usage_known'))
            if row.get('http_status') != 200:
                totals['request_errors'] += 1
                if row.get('http_status') in {401, 402, 403, 429}:
                    fatal.append({'file': str(file), 'http_status': row.get('http_status')})
    totals['requests_started'] = 0
    for file in output.glob('*/trial/attempt-starts/*.jsonl'):
        for line in file.read_text(encoding='utf-8').splitlines():
            try:
                json.loads(line)
            except ValueError:
                continue
            totals['requests_started'] += 1
    totals['requests_inflight_or_unfinished'] = totals['requests_started'] - totals['requests_completed']
    return dict(totals), fatal


def terminate_tree(process):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True, check=False)
    else:
        process.terminate()
    process.wait(timeout=15)


def gate_accepted(jobs, run_models):
    if not jobs:
        return True
    if not run_models:
        return all(job['state'] == 'preflight_ready' for job in jobs)
    return (all(job['state'] == 'completed' and job.get('module_calls', 0) > 0
                and job.get('error_class') != 'infra_failure' and not job.get('scorer_error') for job in jobs)
            and any(job.get('submitted', 0) > 0 for job in jobs))


def quota_snapshot(base, key):
    """Read only allowlisted quota fields; never persist the response or key."""
    address = urlsplit(base)
    response = requests.get(
        f'{address.scheme}://{address.netloc}/api/usage/token/',
        headers={'Authorization': 'Bearer ' + key}, timeout=(5, 15),
        allow_redirects=False,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get('success') is False:
        raise ValueError('Gateway rejected quota query')
    data = payload.get('data', payload)
    available = data.get('total_available')
    if type(available) is not int or available < 0 or data.get('unlimited_quota'):
        raise ValueError('Finite nonnegative integer quota is required')
    return {key: data.get(key) for key in ('total_available', 'total_granted', 'total_used')}


def quota_failure_policy(error):
    if getattr(error, 'shared_quota_pending', False):
        return {'http_status': None, 'retry_after_seconds': 120, 'fatal': False, 'shared_quota_pending': True}
    response = getattr(error, 'response', None)
    status = response.status_code if response is not None else None
    if status == 429:
        try:
            delay = max(60, int(response.headers.get('retry-after', '900')))
        except ValueError:
            delay = 900
        return {'http_status': status, 'retry_after_seconds': delay, 'fatal': False}
    return {'http_status': status, 'retry_after_seconds': 60, 'fatal': status in {401, 402, 403}}


def quota_guard_reason(quota, initial, minimum, maximum_spend):
    available = quota['total_available']
    if minimum is not None and available <= minimum:
        return 'gateway_quota_floor'
    if (initial is not None and maximum_spend is not None
            and initial['total_available'] - available >= maximum_spend):
        return 'gateway_spend_limit'
    return None


def selected_jobs(tasks, selection=None):
    if selection is None:
        return [{'task_id': task, 'profile': profile} for index, task in enumerate(tasks)
                for profile in (['control', 'enhanced'] if index % 2 == 0 else ['enhanced', 'control'])]
    if not isinstance(selection, list) or not selection:
        raise ValueError('Explicit job selection must be a nonempty list')
    seen, result = set(), []
    for item in selection:
        if not isinstance(item, dict):
            raise ValueError('Selected jobs must be task/profile objects')
        task, profile = item.get('task_id'), item.get('profile')
        if task not in tasks or profile not in {'control', 'enhanced'} or (task, profile) in seen:
            raise ValueError('Unknown or duplicate selected task/profile')
        seen.add((task, profile))
        result.append({'task_id': task, 'profile': profile})
    return result


def trial_command(args, job, root, base):
    source = args.control_source if job['profile'] == 'control' else args.enhanced_source
    command = [sys.executable, str(TRIAL), '--root', str(root), '--source-root', str(source.resolve()),
        '--output', str(base / job['phase']), '--profile', job['profile'], '--task-id', job['task_id'],
        '--dbt-executable', str(args.dbt_executable.resolve()), '--model', args.model,
        '--max-model-steps', str(args.max_model_steps),
        '--module-max-output-tokens', str(args.module_max_output_tokens),
        '--module-request-timeout-seconds', str(args.module_request_timeout_seconds),
        '--module-candidate-mode', args.module_candidate_mode,
        '--module-context-mode', args.module_context_mode,
        '--module-input-mode', args.module_input_mode,
        '--module-quality-preset', args.module_quality_preset,
        '--module-plan-mode', args.module_plan_mode,
        '--module-generation-mode', args.module_generation_mode,
        '--module-project-strategy', args.module_project_strategy,
        '--module-provided-relation-mode', args.module_provided_relation_mode,
        '--provided-completion-mode', args.provided_completion_mode,
        '--project-request-timeout-seconds', str(args.project_request_timeout_seconds),
        '--scorer-timeout-seconds', str(args.scorer_timeout_seconds)]
    if getattr(args, 'gold_self_match_timeout_seconds', None) is not None:
        command += ['--gold-self-match-timeout-seconds', str(args.gold_self_match_timeout_seconds)]
    if job['phase'] == 'preflight':
        command.append('--preflight')
    else:
        command += ['--preflight-proof', str(base / 'preflight/preflight.json')]
    return command


def phase_timeout_seconds(args, phase):
    if phase == 'preflight':
        return max(600, args.scorer_timeout_seconds + 180,
                   (args.gold_self_match_timeout_seconds or args.scorer_timeout_seconds) + 180)
    return args.watchdog_seconds


def preflight_outcome(proof_file, job, returncode, completion_mode):
    """A crashed offline gate is a queue error, not an unscoreable task."""
    def failed(reason):
        return {'state': 'preflight_error', 'preflight_error_reason': reason,
                'error_class': 'infra_failure', 'quality_valid': False,
                'score_available': False, 'model_dispatch_allowed': False}

    if returncode != 0:
        return failed('preflight_process_failed')
    try:
        proof = json.loads(proof_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return failed('missing_or_invalid_preflight_proof')
    if (not isinstance(proof, dict) or proof.get('task_id') != job['task_id']
            or proof.get('profile') != job['profile']
            or type(proof.get('model_calls')) is not int or proof['model_calls'] != 0):
        return failed('wrong_job_or_nonoffline_preflight_proof')
    if not isinstance(proof.get('provided_completion_probe') or {}, dict):
        return failed('invalid_preflight_proof_shape')
    if trial_proof_ready(proof, completion_mode):
        return {'state': 'preflight_ready'}
    reference = proof.get('gold_self_match')
    if isinstance(reference, dict) and reference.get('success') is False:
        return {'state': 'preflight_blocked',
                'preflight_block_reason': 'official_reference_self_match_failed',
                'quality_valid': False, 'score_available': False,
                'model_dispatch_allowed': False}
    return failed('offline_gate_not_ready')


def reuse_offline_proofs(jobs, output, proof_root, hashes, *, allow_self_test_timeout=False):
    """Reuse immutable zero-call gates; unscoreable tasks remain in the cohort."""
    proof_root = proof_root.resolve()
    if set(hashes) != {job['id'] for job in jobs}:
        raise ValueError('The proof lock must cover every declared job, without substitutions.')
    accepted = []
    for job in jobs:
        file = (proof_root / job['id'] / 'preflight/preflight.json').resolve()
        if not file.is_relative_to(proof_root) or not file.is_file():
            raise ValueError('Missing or unsafe offline proof: ' + job['id'])
        if hashlib.sha256(file.read_bytes()).hexdigest() != hashes[job['id']]:
            raise ValueError('Offline proof changed: ' + job['id'])
        proof = json.loads(file.read_text(encoding='utf-8'))
        if (proof.get('task_id') != job['task_id'] or proof.get('profile') != job['profile']
                or proof.get('model_calls') != 0):
            raise ValueError('Wrong job or non-offline proof: ' + job['id'])
        ready = trial_proof_ready(proof, 'all_missing')
        timeout = proof.get('gold_self_match') == {
            'success': False, 'error': 'official_gold_self_match_timeout'}
        if not ready and not (allow_self_test_timeout and timeout):
            raise ValueError('Offline gate failed for another reason: ' + job['id'])
        accepted.append((job, file, ready))
    # Validate the entire set before changing any job state or creating workers.
    for job, file, ready in accepted:
        destination = output / job['id'] / 'preflight/preflight.json'
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, destination)
        job.update(offline_proof_origin=str(file), offline_proof_sha256=hashes[job['id']])
        if ready:
            job.update(phase='trial', state='queued', offline_preflight_reused=True)
        else:
            job.update(state='preflight_blocked', preflight_block_reason='official_gold_self_match_timeout',
                       excluded_from_denominator=False, model_dispatch_allowed=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--control-source', type=Path, required=True)
    parser.add_argument('--enhanced-source', type=Path, required=True)
    parser.add_argument('--dbt-executable', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--task-ids', help='Optional explicit comma-separated pilot cohort; default is all source tasks.')
    parser.add_argument('--job-selection-json', type=Path,
                        help='Explicit task/profile subset for infrastructure-only recovery; never duplicates the other profile.')
    parser.add_argument('--run-models', action='store_true', help='Without this option only offline gates run.')
    parser.add_argument('--model', default='claude-sonnet-5')
    parser.add_argument('--max-model-steps', type=int, default=20)
    parser.add_argument('--module-max-output-tokens', type=int, default=8192)
    parser.add_argument('--module-request-timeout-seconds', type=float, default=180)
    parser.add_argument('--module-candidate-mode', choices=['off', 'adaptive'], default='off')
    parser.add_argument('--module-quality-preset', choices=['profile', 'enhanced'], default='profile')
    parser.add_argument('--module-plan-mode', choices=['model', 'compiled_first'], default='model')
    parser.add_argument('--module-provided-relation-mode', choices=['off', 'initial_snapshot'], default='off')
    parser.add_argument('--provided-completion-mode', choices=['off', 'all_missing'], default='off')
    parser.add_argument('--module-context-mode', choices=['prefix', 'task_relevant', 'input_aware'], default='prefix')
    parser.add_argument('--module-input-mode', choices=['all', 'logical', 'logical_catalog'], default='all')
    parser.add_argument('--module-generation-mode', choices=['proposal', 'contract_first'], default='proposal')
    parser.add_argument('--module-project-strategy', choices=['agent', 'public_worklist_first'], default='agent')
    parser.add_argument('--runtime-lock-json', type=Path,
                        help='Stop new dispatch if a frozen evaluation/runtime file changes.')
    parser.add_argument('--dispatch-stop-file', type=Path,
                        help='Optional shared parent stop marker; finish active jobs without starting new ones.')
    parser.add_argument('--preflight-proof-root', type=Path,
                        help='Reuse hash-locked per-job offline proofs; every paid trial revalidates its own proof.')
    parser.add_argument('--preflight-proof-lock-json', type=Path)
    parser.add_argument('--allow-offline-self-test-timeout', action='store_true',
                        help='Retain unscoreable offline self-test timeouts as unscored, never dispatch them.')
    parser.add_argument('--project-request-timeout-seconds', type=float, default=90)
    parser.add_argument('--scorer-timeout-seconds', type=float, default=180)
    parser.add_argument('--gold-self-match-timeout-seconds', type=float,
                        help='Offline reference self-test guard; never changes model or candidate scoring limits.')
    parser.add_argument('--gate-task', help='Run this diagnostic pair first; do not expand until it demonstrates module use and candidate handoff.')
    parser.add_argument('--watchdog-seconds', type=int, default=1800)
    parser.add_argument('--trial-memory-limit-mib', type=int,
                        default=int(os.environ.get('TABLEFLOW_TRIAL_MEMORY_LIMIT_MIB', '0')))
    parser.add_argument('--minimum-remaining-quota', type=int,
                        help='Stop new jobs at this gateway quota floor; current jobs finish without retry.')
    parser.add_argument('--maximum-spend-quota', type=int,
                        help='Stop dispatch when observed account spending reaches this limit; active jobs finish.')
    parser.add_argument('--quota-check-interval-seconds', type=int, default=900,
                        help='Balance endpoint polling interval; HTTP 429 Retry-After is honored separately.')
    parser.add_argument('--initial-quota-delay-seconds', type=int, default=0,
                        help='Honor an already observed Retry-After before the first balance query.')
    args = parser.parse_args()
    if not 1 <= args.workers <= 4 or args.watchdog_seconds < 180:
        parser.error('Use 1-4 isolated workers and an infrastructure watchdog of at least 180 seconds.')
    if args.minimum_remaining_quota is not None and args.minimum_remaining_quota < 0:
        parser.error('The quota floor must be nonnegative.')
    if args.maximum_spend_quota is not None and args.maximum_spend_quota < 1:
        parser.error('The account-spend guard must be positive.')
    if args.quota_check_interval_seconds < 60:
        parser.error('Balance polling must be at least 60 seconds apart.')
    if args.initial_quota_delay_seconds < 0:
        parser.error('The initial balance-query delay cannot be negative.')
    if bool(args.preflight_proof_root) != bool(args.preflight_proof_lock_json):
        parser.error('Offline proof reuse requires its complete hash lock.')
    if (args.preflight_proof_root or args.allow_offline_self_test_timeout) and not args.run_models:
        parser.error('Offline proof admission is only for an explicitly authorized paid queue.')
    if args.allow_offline_self_test_timeout and not args.preflight_proof_root:
        parser.error('A self-test timeout waiver requires immutable offline proofs.')
    if args.gold_self_match_timeout_seconds is not None and args.gold_self_match_timeout_seconds <= 0:
        parser.error('The offline reference self-test guard must be positive.')
    if args.module_project_strategy != 'agent' and args.module_generation_mode != 'contract_first':
        parser.error('Public-worklist strategy requires contract-first generation.')
    if args.module_generation_mode == 'contract_first' and (
            args.module_input_mode not in {'all', 'logical'} or args.module_plan_mode != 'model' or args.max_model_steps != 20):
        parser.error('Contract-first requires model with all/logical inputs and the shared20 request limit.')
    output = args.output.resolve()
    if output.exists():
        raise SystemExit('Use a fresh paired output directory. No automatic paid retries or blind resume.')
    root = args.root.resolve()
    public = [json.loads(line) for line in (root / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    eligible = [row['instance_id'] for row in public if list((root / 'examples' / row['instance_id']).glob('*.duckdb'))]
    tasks = args.task_ids.split(',') if args.task_ids else eligible
    if not tasks or len(set(tasks)) != len(tasks) or set(tasks) - set(eligible):
        raise SystemExit('Task cohort must contain distinct source-available official task IDs.')
    if args.gate_task:
        if args.gate_task not in tasks:
            raise SystemExit('The gate task must belong to the declared cohort.')
        tasks = [args.gate_task] + [task for task in tasks if task != args.gate_task]
    selection = json.loads(args.job_selection_json.read_text(encoding='utf-8')) if args.job_selection_json else None
    chosen = selected_jobs(tasks, selection)
    if args.module_generation_mode == 'contract_first' and any(job['profile'] != 'enhanced' for job in chosen):
        parser.error('Contract-first requires an explicit enhanced-only job selection.')
    if selection is not None:
        tasks = list(dict.fromkeys(job['task_id'] for job in chosen))
    jobs = [{'id': row['task_id'] + '__' + row['profile'], **row, 'state': 'queued', 'phase': 'preflight'}
            for row in chosen]
    config = {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()}
    config.update(task_ids=tasks, source_available_cohort=len(eligible), historical_scores_comparable=False,
                  request_budget_policy='20 shared actual HTTP requests per task, no grace or paid retry',
                  initial_cohort_selection='public manifest/source availability only, not observed scores')
    write(output / 'controller_config.json', config)
    locked_runtime = json.loads(args.runtime_lock_json.read_text(encoding='utf-8')) if args.runtime_lock_json else {}
    if args.preflight_proof_root:
        reuse_offline_proofs(jobs, output, args.preflight_proof_root,
            json.loads(args.preflight_proof_lock_json.read_text(encoding='utf-8')),
            allow_self_test_timeout=args.allow_offline_self_test_timeout)
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
                   'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
                   'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'}
    active, circuit = {}, []
    next_quota_check = time.monotonic() + args.initial_quota_delay_seconds
    quota, quota_start, quota_failures = None, None, 0
    quota_allowed = not (args.run_models and (
        args.minimum_remaining_quota is not None or args.maximum_spend_quota is not None))
    quota_status = ({'state': 'waiting', 'retry_after_seconds': args.initial_quota_delay_seconds,
                     'reason': 'prior_balance_endpoint_retry_after'} if args.initial_quota_delay_seconds else None)
    try:
        while True:
            if args.dispatch_stop_file and args.dispatch_stop_file.exists() and not circuit:
                circuit.append({'reason': 'shared_parent_dispatch_stop', 'marker': str(args.dispatch_stop_file)})
            if locked_runtime and not circuit:
                changed = runtime_lock_errors(ROOT, locked_runtime)
                if changed:
                    circuit.append({'reason': 'runtime_integrity_changed', 'files': changed})
            for job_id, item in list(active.items()):
                process, started, log = item
                job = next(row for row in jobs if row['id'] == job_id)
                timeout = phase_timeout_seconds(args, job['phase'])
                if process.poll() is None and time.monotonic() - started > timeout:
                    terminate_tree(process)
                    job.update(state='infra_watchdog', watchdog_seconds=timeout)
                if process.poll() is None:
                    continue
                log.close()
                active.pop(job_id)
                job['exit_code'] = process.returncode
                if job['state'] == 'infra_watchdog':
                    if job['phase'] == 'preflight':
                        job.update(state='preflight_error', preflight_error_reason='preflight_watchdog',
                                   error_class='infra_failure', quality_valid=False,
                                   score_available=False, model_dispatch_allowed=False)
                        circuit.append({'reason': 'preflight_error', 'job': job_id,
                                        'detail': 'preflight_watchdog'})
                    continue
                base = output / job_id
                resource_file = base / 'trial-resource-limit.json'
                if job['phase'] == 'trial' and resource_file.exists():
                    resource = json.loads(resource_file.read_text(encoding='utf-8'))
                    if resource.get('status') == 'resource_limit':
                        job.update(state='resource_blocked', error_class='infra_failure',
                                   quality_valid=False, score=0, submitted=0,
                                   score_available=False, resource_limit=resource)
                        continue
                if job['phase'] == 'preflight':
                    proof = base / 'preflight/preflight.json'
                    outcome = preflight_outcome(proof, job, process.returncode, args.provided_completion_mode)
                    if outcome['state'] != 'preflight_ready':
                        job.update(outcome)
                        if outcome['state'] == 'preflight_error':
                            circuit.append({'reason': 'preflight_error', 'job': job_id,
                                            'detail': outcome['preflight_error_reason']})
                    elif args.run_models:
                        job.update(state='queued', phase='trial')
                    else:
                        job['state'] = 'preflight_ready'
                else:
                    summary = base / 'trial/summary.json'
                    if process.returncode == 0 and summary.is_file():
                        data = json.loads(summary.read_text(encoding='utf-8'))
                        metadata = data['record'].get('metadata') or {}
                        job.update(state='completed', score=data['score']['correct'],
                                   submitted=data['score']['submitted'], module_calls=data['module_calls'],
                                   error_class=data['record'].get('error_class'),
                                   scorer_error=any(row.get('error') for row in data['score'].get('rows', [])),
                                   pipeline=metadata.get('pipeline'), delivery_mechanism=delivery_mechanism(metadata))
                        job['quality_valid'] = (not data.get('unknown_usage') and not data.get('errors')
                            and data['record'].get('error_class') != 'infra_failure'
                            and not data['score'].get('scorer_error') and not job['scorer_error'])
                    else:
                        job['state'] = 'worker_error'
                        circuit.append({'reason': 'worker_error', 'job': job_id})
            usage, fatal = ledger_totals(output)
            circuit.extend(row for row in fatal if row not in circuit)
            if (args.run_models and (args.minimum_remaining_quota is not None or args.maximum_spend_quota is not None)
                    and not circuit and time.monotonic() >= next_quota_check):
                next_quota_check = time.monotonic() + args.quota_check_interval_seconds
                try:
                    quota = quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
                    if quota_start is None:
                        quota_start = quota
                    floor = args.minimum_remaining_quota or 0
                    if args.maximum_spend_quota is not None:
                        floor = max(floor, quota_start['total_available'] - args.maximum_spend_quota)
                    quota_allowed = quota['total_available'] > floor
                    quota_failures = 0
                    quota_status = {'state': 'verified', 'http_status': 200}
                    if not quota_allowed:
                        reason = quota_guard_reason(quota, quota_start, args.minimum_remaining_quota,
                                                    args.maximum_spend_quota)
                        circuit.append({'reason': reason or 'gateway_quota_floor', **quota,
                                        'observed_spend_quota': quota_start['total_available'] - quota['total_available'],
                                        'maximum_spend_quota': args.maximum_spend_quota})
                except Exception as exc:
                    policy = quota_failure_policy(exc)
                    quota_allowed = False
                    next_quota_check = time.monotonic() + policy['retry_after_seconds']
                    quota_status = {'state': 'waiting', 'error_type': type(exc).__name__, **policy}
                    # A rate-limited read is not an exhausted model account.
                    # Prepare offline jobs while withholding new paid trials.
                    if policy['http_status'] != 429 and not policy.get('shared_quota_pending'):
                        quota_failures += 1
                    if policy['fatal'] or quota_failures >= 3:
                        circuit.append({'reason': 'gateway_quota_check_failed', **quota_status})
                event = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'status': quota_status,
                         'quota': quota, 'minimum_remaining_quota': args.minimum_remaining_quota,
                         'initial_quota': quota_start, 'maximum_spend_quota': args.maximum_spend_quota}
                write(output / 'quota_snapshot.json', event)
                with (output / 'quota_checks.jsonl').open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps(event) + '\n')
                    handle.flush()
                    os.fsync(handle.fileno())
            gate_jobs = [job for job in jobs if job['task_id'] == args.gate_task]
            gate_pending = any(job['state'] in {'queued', 'running'} for job in gate_jobs)
            if gate_jobs and not gate_pending and not gate_accepted(gate_jobs, args.run_models):
                circuit.append({'reason': 'diagnostic_gate_did_not_demonstrate_module_and_candidate_handoff', 'task': args.gate_task})
            if not circuit:
                for job in jobs:
                    if len(active) >= args.workers:
                        break
                    if job['state'] != 'queued':
                        continue
                    if job['phase'] == 'trial' and not quota_allowed:
                        continue
                    if gate_pending and job['task_id'] != args.gate_task:
                        continue
                    free = __import__('shutil').disk_usage(output).free
                    if free < 4 * 1024 ** 3:
                        circuit.append({'reason': 'insufficient_output_disk_space', 'free_bytes': free})
                        break
                    base = output / job['id']
                    command = trial_command(args, job, root, base)
                    if job['phase'] == 'trial' and args.trial_memory_limit_mib:
                        command = [sys.executable, str(ROOT / 'experiments/windows_memory_guard.py'),
                            '--result', str(base / 'trial-resource-limit.json'), '--limit-mib',
                            str(args.trial_memory_limit_mib), '--'] + command
                    base.mkdir(parents=True, exist_ok=True)
                    log = (base / (job['phase'] + '.stdout.log')).open('w', encoding='utf-8')
                    process = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
                    active[job['id']] = (process, time.monotonic(), log)
                    job.update(state='running', pid=process.pid, started_utc=datetime.now(timezone.utc).isoformat())
                    print(json.dumps({'job': job['id'], 'phase': job['phase'], 'pid': process.pid}), flush=True)
            state = ('running' if active else 'circuit_stopped' if circuit else
                     'waiting_for_quota_check' if any(job['state'] == 'queued' for job in jobs) else 'completed')
            metrics = {}
            for profile in ('control', 'enhanced'):
                selected = [job for job in jobs if job['profile'] == profile]
                metrics[profile] = {'planned': len(selected), 'completed': sum(job['state'] == 'completed' for job in selected),
                    'submitted': sum(job.get('submitted', 0) for job in selected),
                    'correct': sum(job.get('score', 0) for job in selected),
                    'preflight_error': sum(job['state'] == 'preflight_error' for job in selected),
                    'preflight_blocked': sum(job['state'] == 'preflight_blocked' for job in selected)}
                metrics[profile]['mechanism_breakdown'] = mechanism_metrics(selected)
                metrics[profile]['scorer_unknown'] = sum(bool(job.get('scorer_error')) for job in selected)
                metrics[profile]['accuracy_scope'] = 'Pipeline including provided inputs; inspect mechanism_breakdown, not pure SQL reasoning.'
            report = {'state': state, 'checked_utc': datetime.now(timezone.utc).isoformat(),
                      'workers_active': len(active), 'jobs': jobs, 'usage': usage,
                      'metrics': metrics, 'estimated_cost_usd': None, 'circuit_breaker': circuit}
            report['gateway_quota'] = quota
            report['initial_gateway_quota'] = quota_start
            report['quota_check'] = quota_status
            write(output / 'progress.json', report)
            if not active and (circuit or not any(job['state'] == 'queued' for job in jobs)):
                break
            time.sleep(5)
    finally:
        for process, _, log in active.values():
            terminate_tree(process)
            log.close()
    print(json.dumps({'state': state, 'job_states': dict(Counter(job['state'] for job in jobs)), 'usage': usage}), flush=True)


if __name__ == '__main__':
    main()
