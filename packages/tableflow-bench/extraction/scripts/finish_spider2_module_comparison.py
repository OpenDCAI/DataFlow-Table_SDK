"""One bounded infrastructure recovery pass after the first cohort has finished."""

import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time

SCRIPTS = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(SCRIPTS))
from run_spider2_module_paired import write


def retryable_transport(trial):
    events = [json.loads(line) for file in (trial / 'usage-ledger').glob('*.jsonl')
              for line in file.read_text(encoding='utf-8').splitlines() if line.strip()]
    failed = [event for event in events if event.get('http_status') != 200]
    if not failed:
        return False
    event = max(failed, key=lambda row: row.get('time_utc', ''))
    status = event.get('http_status')
    return ((isinstance(status, int) and 500 <= status < 600)
            or (status is None and event.get('error_type') in {
                'ReadTimeout', 'ConnectTimeout', 'ConnectionError', 'ProxyError', 'ChunkedEncodingError'}))


def verified_preflight_rechecks(run):
    file = run.parent / 'verified_preflight_rechecks.json'
    if not file.exists():
        return set()
    entries = json.loads(file.read_text(encoding='utf-8'))
    known = {job['id'] for job in json.loads((run / 'progress.json').read_text(encoding='utf-8'))['jobs']}
    verified = set()
    for entry in entries:
        job_id, proof_file = entry['job_id'], Path(entry['proof_file'])
        if job_id not in known or hashlib.sha256(proof_file.read_bytes()).hexdigest() != entry['proof_sha256']:
            raise ValueError('Untrusted offline preflight recheck')
        proof = json.loads(proof_file.read_text(encoding='utf-8'))
        original = json.loads((run / job_id / 'preflight/trial_config.json').read_text(encoding='utf-8'))
        if (not proof.get('ready_for_model') or proof.get('model_calls') != 0
                or not proof.get('official_gold_self_match')
                or any(key not in proof or key not in original or proof[key] != original[key] for key in (
                    'task_id', 'profile', 'sources', 'harness_sources', 'public_input_hashes',
                    'module_generation_policy', 'scorer_policy', 'scorer_timeout_seconds',
                    'project_request_timeout_seconds'))):
            raise ValueError('Offline preflight recheck changes task, source or protocol')
        verified.add(job_id)
    return verified


def recovery_plan(run, *, verified_interruptions=(), verified_preflights=()):
    progress = json.loads((run / 'progress.json').read_text(encoding='utf-8'))
    if progress['state'] != 'completed' or progress['workers_active']:
        raise ValueError('First sweep must be terminal with no active jobs before recovery')
    chosen, manual = [], []
    for job in progress['jobs']:
        trial = run / job['id'] / 'trial'
        summary = trial / 'summary.json'
        reason = None
        if summary.exists():
            data = json.loads(summary.read_text(encoding='utf-8'))
            if data['record'].get('error_class') == 'infra_failure' and data['score']['submitted'] == 0:
                if retryable_transport(trial):
                    reason = 'unsubmitted_transient_transport_failure'
                else:
                    manual.append({'id': job['id'], 'reason': 'infrastructure_failure_requires_cause_inspection'})
        elif job['state'] == 'infra_watchdog':
            if (trial / 'records.jsonl').exists() or list((trial / 'submission').glob('**/*.duckdb')):
                manual.append({'id': job['id'], 'reason': 'preserved_record_or_candidate_needs_offline_recovery'})
            elif job['id'] in verified_interruptions:
                reason = 'verified_system_interruption_without_preserved_candidate'
            else:
                manual.append({'id': job['id'], 'reason': 'watchdog_requires_cause_inspection'})
        elif job['state'] == 'worker_error':
            manual.append({'id': job['id'], 'reason': 'worker_error_requires_inspection'})
        elif job['state'] == 'preflight_blocked' and job['id'] in verified_preflights:
            reason = 'same_protocol_offline_preflight_recheck_passed_without_model_calls'
        if reason:
            chosen.append({'task_id': job['task_id'], 'profile': job['profile'], 'reason': reason})
    return {'jobs': chosen, 'manual_attention': manual, 'maximum_new_attempts_per_selected_job': 1,
            'valid_scored_and_agent_failure_tasks_retried': False}


def report_command(args, parts):
    command = [sys.executable, str(SCRIPTS / 'report_spider2_module_generalization.py'),
               '--run', str(args.primary), '--output', str(args.report), '--allow-infra-recovery',
               '--all-attempts-root', str(args.recovery.parent)]
    for part in parts:
        command.extend(['--continuation-run', str(part)])
    return command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--primary', type=Path, required=True)
    parser.add_argument('--sweep', type=Path, required=True)
    parser.add_argument('--recovery', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    args.sweep = args.sweep.resolve()
    interruption_file = args.sweep.parent / 'verified_system_interruptions.json'
    interruptions = ()
    if interruption_file.exists():
        evidence = json.loads(interruption_file.read_text(encoding='utf-8'))
        if Path(evidence['run']).resolve() != args.sweep:
            raise ValueError('System interruption evidence belongs to a different run')
        interruptions = evidence['affected_jobs']
    plan = recovery_plan(args.sweep, verified_interruptions=interruptions,
                         verified_preflights=verified_preflight_rechecks(args.sweep))
    config = json.loads((args.sweep / 'controller_config.json').read_text(encoding='utf-8'))
    # No inference is allowed after an unobserved change to the paid harness.
    for file in args.sweep.glob('*/trial/trial_config.json'):
        previous = json.loads(file.read_text(encoding='utf-8'))
        source = Path(previous['source_root'])
        for relative, expected in previous['sources'].items():
            if hashlib.sha256((source / relative).read_bytes()).hexdigest() != expected:
                raise ValueError('Frozen product changed; refusing automatic paid recovery')
        for relative, expected in previous['harness_sources'].items():
            if hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() != expected:
                raise ValueError('Runtime harness changed after first sweep; refusing automatic paid recovery')
    selection = args.recovery.parent / (args.recovery.name + '_selection.json')
    plan_path = selection.with_name(args.recovery.name + '_plan.json')
    write(plan_path, plan)
    parts = [args.sweep]
    if plan['jobs']:
        if args.recovery.exists():
            raise ValueError('Recovery output already exists; no automatic paid retry of a recovery pass')
        write(selection, plan['jobs'])
        runpy.run_path(str(ROOT / 'config.local.py'))
        command = [sys.executable, str(SCRIPTS / 'run_spider2_module_paired.py'),
            '--root', config['root'], '--output', str(args.recovery),
            '--control-source', config['control_source'], '--enhanced-source', config['enhanced_source'],
            '--dbt-executable', config['dbt_executable'], '--workers', '4', '--run-models',
            '--job-selection-json', str(selection)]
        for key in ('model', 'max_model_steps', 'module_max_output_tokens', 'module_request_timeout_seconds',
                    'project_request_timeout_seconds', 'scorer_timeout_seconds', 'watchdog_seconds',
                    'minimum_remaining_quota', 'quota_check_interval_seconds'):
            if config.get(key) is not None:
                command.extend(['--' + key.replace('_', '-'), str(config[key])])
        quota_file = args.sweep / 'quota_snapshot.json'
        if quota_file.exists():
            snapshot = json.loads(quota_file.read_text(encoding='utf-8'))
            status = snapshot.get('status') or {}
            if status.get('http_status') == 429:
                until = datetime.fromisoformat(snapshot['checked_utc']) + timedelta(seconds=status['retry_after_seconds'])
                delay = max(0, math.ceil((until - datetime.now(timezone.utc)).total_seconds()))
                command.extend(['--initial-quota-delay-seconds', str(delay)])
        environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1'}
        parts.append(args.recovery)
        with (plan_path.parent / (args.recovery.name + '.stdout.log')).open('w', encoding='utf-8') as log:
            process = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
            while process.poll() is None:
                if (args.recovery / 'progress.json').exists():
                    with (plan_path.parent / 'recovery_report.log').open('a', encoding='utf-8') as report_log:
                        subprocess.run(report_command(args, parts), cwd=ROOT, stdout=report_log, stderr=subprocess.STDOUT)
                time.sleep(60)
        if process.returncode:
            raise RuntimeError('Recovery controller failed; inspect logs instead of starting another paid pass')
    subprocess.run(report_command(args, parts), cwd=ROOT, check=True)
    if len(parts) > 1:
        final = json.loads((args.recovery / 'progress.json').read_text(encoding='utf-8'))
        if final['state'] != 'completed' or final['workers_active']:
            raise RuntimeError('Recovery did not complete; report preserved and no automatic paid restart allowed')
    write(plan_path.with_name(args.recovery.name + '_finished.json'),
          {'state': 'bounded_recovery_pass_finished', 'plan': str(plan_path), 'report': str(args.report),
           'manual_attention': plan['manual_attention'], 'additional_paid_passes_launched': 0})


if __name__ == '__main__':
    main()
