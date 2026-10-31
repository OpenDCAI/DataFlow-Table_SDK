"""Execute the explicitly authorized fixed62 validation, once, without retries."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
PREPARED = ROOT / 'runs/spider33_20261024/provided_validation_r2'
OUTPUT = PREPARED / 'paid_controller'
QUEUE = ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def command():
    return [sys.executable, str(QUEUE), '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'),
        '--output', str(OUTPUT), '--control-source', str(PREPARED / 'frozen_source'),
        '--enhanced-source', str(PREPARED / 'frozen_source'),
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'),
        '--workers', '4', '--job-selection-json', str(PREPARED / 'jobs.json'),
        '--runtime-lock-json', str(PREPARED / 'runtime_lock.json'),
        '--model', 'claude-sonnet-5', '--max-model-steps', '20',
        '--module-max-output-tokens', '8192', '--module-request-timeout-seconds', '180',
        '--module-quality-preset', 'profile', '--module-candidate-mode', 'off',
        '--module-plan-mode', 'model', '--module-provided-relation-mode', 'initial_snapshot',
        '--provided-completion-mode', 'all_missing', '--module-context-mode', 'prefix',
        '--module-input-mode', 'all', '--project-request-timeout-seconds', '90',
        '--scorer-timeout-seconds', '360', '--watchdog-seconds', '1800',
        '--minimum-remaining-quota', '0', '--maximum-spend-quota', '10000000',
        '--quota-check-interval-seconds', '60', '--run-models']


def validate():
    if OUTPUT.exists() or (PREPARED / 'paid_launch.json').exists():
        raise ValueError('This authorization has already been used; no restart or automatic paid retry.')
    locks = read(PREPARED / 'runtime_lock.json')
    if len(locks) != 203 or any(digest(ROOT / name) != expected for name, expected in locks.items()):
        raise ValueError('Frozen runtime changed; no paid dispatch.')
    jobs = read(PREPARED / 'jobs.json')
    expected = {(row['task_id'], row['profile']) for row in jobs}
    gates = read(PREPARED / 'offline_scoring360/progress.json')
    config = read(PREPARED / 'offline_scoring360/controller_config.json')
    if (len(jobs) != 62 or len(expected) != 62 or any(profile != 'enhanced' for _, profile in expected)
            or gates['state'] != 'completed' or len(gates['jobs']) != 62
            or {(row['task_id'], row['profile']) for row in gates['jobs']} != expected
            or any(row['state'] != 'preflight_ready' for row in gates['jobs'])
            or gates['usage']['requests_started'] != 0
            or config['scorer_timeout_seconds'] != 360
            or config['module_provided_relation_mode'] != 'initial_snapshot'
            or config['provided_completion_mode'] != 'all_missing'):
        raise ValueError('Exactly the authorized fixed62 and completed offline gates are required.')


def main():
    validate()
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    address = urlsplit(os.environ.get('BIRD_API_BASE', ''))
    if address.netloc != '39.96.222.203:3000' or not os.environ.get('BIRD_API_KEY'):
        raise ValueError('The previously authorized gateway/account is not configured.')
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'}
    authorization = {'authorized_user_date': '2026-10-24',
        'question_item_id': 'call_b5e9f19bc5e7457391dd5dbb90f52a53',
        'authorization': 'One complete fixed62 validation; observed USD20 stop dispatch.',
        'workers': 4, 'max_shared_requests_per_task': 20, 'max_planned_requests': 1240,
        'automatic_retries': False, 'grace': 0, 'model': 'claude-sonnet-5',
        'maximum_observed_spend_usd': 20, 'maximum_spend_quota': 10000000,
        'quota_units_per_usd': 500000, 'quota_check_interval_seconds': 60,
        'guard_scope': 'Observed account movement, not a server-enforced cap; in-flight requests may exceed it.',
        'historical_answers_merged': False, 'separate_provided_inputs_from_modeled_sql': True,
        'gateway_host': address.netloc, 'created_utc': datetime.now(timezone.utc).isoformat(),
        'launcher_sha256': digest(Path(__file__)), 'runtime_lock_sha256': digest(PREPARED / 'runtime_lock.json'),
        'jobs_sha256': digest(PREPARED / 'jobs.json'), 'argv_without_credentials': command()}
    # Exclusive creation makes a second launch fail before any worker or API call.
    with (PREPARED / 'paid_launch.json').open('x', encoding='utf-8') as handle:
        handle.write(json.dumps(authorization, indent=2) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    print(json.dumps({'launching': 62, 'workers': 4, 'max_steps': 20,
                      'observed_spend_stop_usd': 20, 'gateway_host': address.netloc}), flush=True)
    result = subprocess.run(command(), cwd=ROOT, env=environment, check=False)
    write(PREPARED / 'paid_exit.json', {'exit_code': result.returncode,
        'finished_utc': datetime.now(timezone.utc).isoformat(), 'automatic_restart': False})
    # Reconcile even a bounded partial run, without retrying model work.
    snapshot_file = OUTPUT / 'quota_snapshot.json'
    if snapshot_file.exists():
        snapshot = read(snapshot_file)
        checked = datetime.fromisoformat(snapshot['checked_utc'])
        wait = 60 - (datetime.now(timezone.utc) - checked).total_seconds()
        if wait > 0:
            time.sleep(wait)
        spec = __import__('importlib.util', fromlist=['util'])
        loader = spec.spec_from_file_location('provided_validation_final_quota', QUEUE)
        module = spec.module_from_spec(loader)
        loader.loader.exec_module(module)
        accounting = {'initial': snapshot.get('initial_quota'),
            'checked_utc': datetime.now(timezone.utc).isoformat(), 'conversion_quota_per_usd': 500000,
            'scope': 'Observed account movement, not a verified per-request invoice.'}
        try:
            final = module.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
            accounting['final'] = final
            initial = accounting['initial']
            if initial and initial['total_granted'] == final['total_granted']:
                accounting['observed_account_delta_usd'] = (initial['total_available'] - final['total_available']) / 500000
        except Exception as exc:
            accounting['final_snapshot_error'] = type(exc).__name__
            accounting['quota_failure_policy'] = module.quota_failure_policy(exc)
        write(OUTPUT / 'pilot_accounting.json', accounting)
    return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
