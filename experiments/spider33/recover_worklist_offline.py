"""One serial, zero-model recheck of timed-out gold self-tests; preserve originals."""

import argparse
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import prepare_worklist_validation as preparation


def eligible_jobs(output):
    progress = preparation.read(output / 'offline/progress.json')
    if progress.get('state') != 'completed' or progress.get('workers_active') != 0:
        raise ValueError('Wait for the original offline queue to finish; never overlap heavy rechecks.')
    jobs = []
    for job in progress['jobs']:
        if job['state'] == 'preflight_ready':
            continue
        proof = preparation.read(output / 'offline' / job['id'] / 'preflight/preflight.json')
        if (job['state'] != 'preflight_blocked' or job.get('exit_code') != 0
                or proof.get('model_calls') != 0
                or proof.get('gold_self_match') != {'success': False, 'error': 'official_gold_self_match_timeout'}):
            raise ValueError('Only an offline gold self-match timeout is eligible: ' + job['id'])
        jobs.append(job)
    return progress, jobs


def recover(output):
    output = output.resolve()
    if (not output.is_relative_to(preparation.ROOT / 'runs') or (output / 'paid_launch.json').exists()
            or (output / 'paid_controller').exists() or (output / 'offline_recheck').exists()):
        raise ValueError('Fresh owned offline-only recovery required; no repeated recovery or paid work.')
    progress, jobs = eligible_jobs(output)
    config = preparation.read(output / 'offline/controller_config.json')
    if config.get('run_models') is not False:
        raise ValueError('The original queue must be offline-only.')
    spec = importlib.util.spec_from_file_location('worklist_offline_recheck_queue',
        preparation.SCRIPTS / 'run_spider2_module_paired.py')
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    if queue.runtime_lock_errors(preparation.ROOT, preparation.read(output / 'runtime_lock.json')):
        raise ValueError('Frozen runtime changed; no recovery.')
    recovery = output / 'offline_recheck'
    recovery.mkdir()
    shutil.copyfile(Path(__file__), recovery / 'recovery_source.py')
    preparation.write(recovery / 'original_progress.json', progress)
    for key in ('control_source', 'enhanced_source', 'dbt_executable'):
        config[key] = Path(config[key])
    args = SimpleNamespace(**config)
    inputs = preparation.read(output / 'public_input_lock.json')
    receipts = []
    environment = {**os.environ, 'PYTHONUTF8': '1', 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false',
                   'DBT_VERSION_CHECK': 'false'}
    for job in jobs:
        base = recovery / job['id']
        base.mkdir()
        command = queue.trial_command(args, {**job, 'phase': 'preflight'}, Path(config['root']), base)
        if '--preflight' not in command or '--run-models' in command:
            raise ValueError('Offline-only recheck command required.')
        with (base / 'stdout.log').open('w', encoding='utf-8') as log:
            result = subprocess.run(command, cwd=preparation.ROOT, env=environment,
                stdout=log, stderr=subprocess.STDOUT, timeout=queue.phase_timeout_seconds(args, 'preflight'))
        if result.returncode:
            raise ValueError('Serial offline self-test failed; no paid work.')
        proof = preparation.read(base / 'preflight/preflight.json')
        preparation.validate_proof(proof, job['task_id'], inputs[job['task_id']])
        original = output / 'offline' / job['id'] / 'preflight'
        shutil.copytree(original, base / 'original_preflight')
        # Promote only a passed offline receipt. The original failed proof is retained.
        for file in (base / 'preflight').iterdir():
            if file.is_file():
                shutil.copyfile(file, original / file.name)
        job.update(state='preflight_ready', offline_serial_recheck=True)
        receipts.append({'task_id': job['task_id'], 'model_calls': 0, 'original_retained': True,
                         'scorer_timeout_seconds': args.scorer_timeout_seconds})
    preparation.write(output / 'offline/progress.json', progress)
    preparation.validate_preparation(output)
    manifest = preparation.read(output / 'preparation.json')
    manifest.update(state='offline_ready_awaiting_authorization', model_calls=0, quota_queries=0,
        offline_serial_rechecks=receipts, runtime_files=len(preparation.read(output / 'runtime_lock.json')))
    preparation.write(output / 'preparation.json', manifest)
    preparation.write(recovery / 'report.json', {'state': 'completed', 'model_calls': 0,
        'quota_queries': 0, 'jobs': receipts, 'unchanged_request_and_scoring_policy': True})
    print({'state': 'offline_ready', 'rechecked': len(receipts), 'model_calls': 0}, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    recover(parser.parse_args().output)
