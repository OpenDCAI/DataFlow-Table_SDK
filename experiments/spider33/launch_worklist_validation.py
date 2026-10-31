"""One explicitly authorized fixed62 worklist validation, never automatic retries."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

import prepare_worklist_validation as preparation

ROOT = preparation.ROOT
CONSENT_ID = 'call_d4c7afc055134e1e8c78d6b980154a5b'


def authorization_marker():
    return ROOT / 'runs/spider33_20261025/full_cohort_grants' / (CONSENT_ID + '.json')


def command(output):
    command = preparation.command(output)
    command[command.index('--output') + 1] = str(output / 'paid_controller')
    return command + ['--minimum-remaining-quota', '25000000', '--maximum-spend-quota', '10000000',
                      '--quota-check-interval-seconds', '60', '--run-models']


def validate(output, consent_id, requests):
    if consent_id != CONSENT_ID or requests != 1240:
        raise ValueError('A fresh explicit fixed62/shared20 spending authorization is required.')
    output = output.resolve()
    if not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('Owned prepared run required.')
    if (authorization_marker().exists() or (output / 'paid_launch.json').exists()
            or (output / 'paid_controller').exists()):
        raise ValueError('Authorization already used; no restart or automatic paid retry.')
    manifest = preparation.read(output / 'preparation.json')
    if (manifest.get('state') != 'offline_ready_awaiting_authorization'
            or manifest.get('fixed_denominator') != 62 or manifest.get('policy') != preparation.POLICY
            or manifest.get('model_calls') != 0 or manifest.get('quota_queries') != 0):
        raise ValueError('The complete frozen offline preparation is required.')
    preparation.validate_preparation(output)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def close_accounting(output):
    snapshot_file = output / 'paid_controller/quota_snapshot.json'
    if not snapshot_file.exists():
        return
    snapshot = preparation.read(snapshot_file)
    delay = 60 - (datetime.now(timezone.utc) - datetime.fromisoformat(snapshot['checked_utc'])).total_seconds()
    if delay > 0:
        time.sleep(delay)
    queue = load('closed_worklist_queue', preparation.SCRIPTS / 'run_spider2_module_paired.py')
    account = {'initial': snapshot.get('initial_quota'), 'conversion_quota_per_usd': 500000,
        'scope': 'Observed account movement, not a verified per-request invoice or hard cap.'}
    try:
        final = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
        account['final'] = final
        initial = account['initial']
        if initial and initial.get('total_granted') == final.get('total_granted'):
            account['observed_account_delta_usd'] = (initial['total_available'] - final['total_available']) / 500000
    except Exception as error:
        account['final_snapshot_error'] = type(error).__name__
        account['quota_failure_policy'] = queue.quota_failure_policy(error)
    account['checked_utc'] = datetime.now(timezone.utc).isoformat()
    preparation.write(output / 'paid_controller/pilot_accounting.json', account)


def stop_dispatch_on_observed_budget(output):
    path = output / 'paid_controller/progress.json'
    if not path.is_file():
        return []
    progress = preparation.read(path)
    reasons = {row.get('reason') for row in progress.get('circuit_breaker', [])}
    if not reasons.intersection({'gateway_spend_limit', 'gateway_quota_floor'}):
        return []
    stopped = []
    for job in progress.get('jobs', []):
        if job.get('state') != 'running' or job.get('phase') != 'trial':
            continue
        trial = (output / 'paid_controller' / job['id'] / 'trial').resolve()
        if not trial.is_relative_to((output / 'paid_controller').resolve()):
            raise ValueError('Unsafe active trial path.')
        trial.mkdir(parents=True, exist_ok=True)
        marker = trial / 'stop-requested'
        try:
            with marker.open('x', encoding='utf-8') as handle:
                handle.write(json.dumps({'reason': 'observed_account_budget_stop',
                    'no_further_model_dispatch': True}) + '\n')
                handle.flush()
                os.fsync(handle.fileno())
            stopped.append(job['id'])
        except FileExistsError:
            pass  # Preserve an earlier transport stop and its attribution.
    if stopped:
        preparation.write(output / 'paid_spend_stop.json', {'stopped_trials': stopped,
            'scope': 'Stop future model requests; already dispatched requests may still incur cost.'})
    return stopped


def run(output, consent_id, requests, *, validator=None, command_builder=None, authorization_context=None):
    output = output.resolve()
    (validator or validate)(output, consent_id, requests)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    address = urlsplit(os.environ.get('BIRD_API_BASE', ''))
    if address.netloc != '39.96.222.203:3000' or not os.environ.get('BIRD_API_KEY'):
        raise ValueError('The previously authorized gateway/account is not configured.')
    plan = (command_builder or command)(output)
    authorization = {'question_item_id': consent_id, 'answer': 'Allow fixed62 validation; observed USD20 stop-dispatch.',
        'created_utc': datetime.now(timezone.utc).isoformat(), 'workers': 4, 'model': 'claude-sonnet-5',
        'max_shared_requests_per_task': 20, 'max_planned_requests': 1240, 'grace': 0,
        'automatic_retries': False, 'historical_answers_merged': False,
        'maximum_observed_spend_usd': 20, 'reserve_usd': 50, 'quota_units_per_usd': 500000,
        'stop_active_trials_before_next_dispatch_on_observed_spend_limit': True,
        'guard_scope': 'Observed account movement, in-flight work may exceed the dispatch stop.',
        'argv_without_credentials': plan, 'gateway_host': address.netloc,
        'runtime_lock_sha256': preparation.digest(output / 'runtime_lock.json'),
        'jobs_sha256': preparation.digest(output / 'jobs.json'),
        'public_input_lock_sha256': preparation.digest(output / 'public_input_lock.json'),
        'launcher_sha256': preparation.digest(Path(__file__))}
    if authorization_context is not None:
        authorization.pop('question_item_id')
        authorization.pop('answer')
        authorization.update(authorization_context)
    # Exclusive creation spends this one-shot authorization before any dispatch.
    marker = authorization_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open('x', encoding='utf-8') as handle:
        reference = {'authorization_ref': consent_id} if authorization_context is not None else {'question_item_id': consent_id}
        handle.write(json.dumps({**reference, 'output': str(output),
            'created_utc': authorization['created_utc']}) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    with (output / 'paid_launch.json').open('x', encoding='utf-8') as handle:
        handle.write(json.dumps(authorization, indent=2) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    shutil.copyfile(Path(__file__), output / 'paid_launch_source.py')
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'}
    print(json.dumps({'launching': 62, 'workers': 4, 'maximum_requests': 1240,
                      'observed_spend_stop_usd': 20, 'reserve_usd': 50}), flush=True)
    with (output / 'paid_controller.stdout.log').open('w', encoding='utf-8') as log:
        process = subprocess.Popen(plan, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
        try:
            while process.poll() is None:
                stop_dispatch_on_observed_budget(output)
                time.sleep(1)
            returncode = process.returncode
        finally:
            if process.poll() is None:
                queue = load('interrupted_worklist_queue', preparation.SCRIPTS / 'run_spider2_module_paired.py')
                queue.terminate_tree(process)
    preparation.write(output / 'paid_exit.json', {'returncode': returncode,
        'finished_utc': datetime.now(timezone.utc).isoformat(), 'automatic_restart': False})
    close_accounting(output)
    if not (output / 'paid_controller/progress.json').exists():
        starts = list((output / 'paid_controller').rglob('attempt-starts/*.jsonl'))
        count = sum(len(path.read_text(encoding='utf-8').splitlines()) for path in starts)
        early = {'state': 'controller_failed_before_progress', 'returncode': returncode,
                 'requests_started': count, 'automatic_restart': False,
                 'scope': 'Inspect the retained controller stdout; absent progress is not a zero-cost assumption.'}
        preparation.write(output / 'controller_early_exit.json', early)
        print(json.dumps(early), flush=True)
        return returncode or 1
    report = load('closed_worklist_validation_report', Path(__file__).with_name('report_provided_validation.py'))
    summary = report.summarize(output)
    preparation.write(output / 'fresh_report.json', summary)
    print(json.dumps({key: summary[key] for key in (
        'state', 'complete', 'official_correct', 'fixed_denominator', 'valid_outcomes',
        'pending_or_unscored', 'observed_account_delta_usd', 'target_verified')}), flush=True)
    return returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--consent-question-id', required=True)
    parser.add_argument('--authorized-model-requests', type=int, required=True)
    args = parser.parse_args()
    raise SystemExit(run(args.output, args.consent_question_id, args.authorized_model_requests))
