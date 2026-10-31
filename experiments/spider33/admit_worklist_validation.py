"""Admit immutable scoreable proofs; keep blocked tasks in the fixed denominator."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import zipfile

import launch_worklist_validation as launch
import prepare_worklist_validation as preparation

ROOT = preparation.ROOT
ORIGINAL = ROOT / 'runs/spider33_20261025/worklist_validation_r2'


def command(output):
    manifest = preparation.read(output / 'admission_manifest.json')
    args = launch.command(output)
    for flag in ('--control-source', '--enhanced-source'):
        args[args.index(flag) + 1] = manifest['frozen_source']
    return args + ['--preflight-proof-root', str(output / 'proofs'),
        '--preflight-proof-lock-json', str(output / 'proof_lock.json'), '--allow-offline-self-test-timeout']


def inspect_proofs(original, inputs, source_hashes):
    jobs = preparation.read(original / 'jobs.json')
    progress = preparation.read(original / 'offline/progress.json')
    expected = {(row['task_id'], row['profile']) for row in jobs}
    if (len(jobs) != 62 or len(expected) != 62 or progress.get('state') != 'completed'
            or progress.get('workers_active') != 0 or len(progress['jobs']) != 62
            or {(row['task_id'], row['profile']) for row in progress['jobs']} != expected
            or any(profile != 'enhanced' for _, profile in expected)
            or progress['usage'].get('requests_started', 0) != 0):
        raise ValueError('The original fixed62 offline queue must be closed and model-free.')
    receipts = []
    for job in progress['jobs']:
        base = original / 'offline' / job['id'] / 'preflight'
        proof, config = preparation.read(base / 'preflight.json'), preparation.read(base / 'trial_config.json')
        if (config.get('sources') != source_hashes or config.get('public_input_hashes') != inputs[job['task_id']]
                or config.get('shared_model_request_limit') != 20 or config.get('model') != 'claude-sonnet-5'
                or proof.get('model_calls') != 0 or proof.get('task_id') != job['task_id']
                or proof.get('profile') != job['profile']):
            raise ValueError('Original offline gate identity or inputs differ: ' + job['id'])
        if job['state'] == 'preflight_ready':
            preparation.validate_proof(proof, job['task_id'], inputs[job['task_id']])
            status = 'ready'
        elif (job['state'] == 'preflight_blocked' and job.get('exit_code') == 0
                and proof.get('gold_self_match') == {
                    'success': False, 'error': 'official_gold_self_match_timeout'}):
            status = 'unscored_offline_self_test_timeout'
        else:
            raise ValueError('An unrelated failure must not receive a timeout waiver: ' + job['id'])
        receipts.append({'id': job['id'], 'task_id': job['task_id'], 'profile': job['profile'],
            'status': status, 'proof': str(base / 'preflight.json'),
            'proof_sha256': preparation.digest(base / 'preflight.json'),
            'config_sha256': preparation.digest(base / 'trial_config.json'), 'excluded_from_denominator': False})
    if sum(row['status'] == 'ready' for row in receipts) != 61:
        raise ValueError('This one-shot admission permits exactly61 ready and one offline self-test timeout.')
    return jobs, receipts


def validate(output, consent_id, requests):
    output = output.resolve()
    if consent_id != launch.CONSENT_ID or requests != 1240:
        raise ValueError('The existing fixed62 grant, not a new or expanded cohort, is required.')
    if not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('Owned admission required.')
    if (launch.authorization_marker().exists() or (output / 'paid_launch.json').exists()
            or (output / 'paid_controller').exists()):
        raise ValueError('Grant already used; no paid retry.')
    manifest = preparation.read(output / 'admission_manifest.json')
    if (manifest.get('fixed_denominator') != 62 or manifest.get('ready') != 61 or manifest.get('unscored') != 1
            or manifest.get('historical_answers_merged') is not False
            or manifest.get('original_proofs_relabelled') is not False):
        raise ValueError('Exact transparent fixed62 admission required.')
    queue = launch.load('admitted_worklist_queue_validation', preparation.SCRIPTS / 'run_spider2_module_paired.py')
    locks = preparation.read(output / 'runtime_lock.json')
    if queue.runtime_lock_errors(ROOT, locks):
        raise ValueError('Admitted runtime changed before launch.')
    jobs = preparation.read(output / 'jobs.json')
    if jobs != preparation.read(ORIGINAL / 'jobs.json'):
        raise ValueError('Fixed cohort changed.')
    for row in manifest['receipts']:
        file = output / 'proofs' / row['id'] / 'preflight/preflight.json'
        if preparation.digest(file) != row['proof_sha256']:
            raise ValueError('Offline proof changed before dispatch.')
    if preparation.read(output / 'proof_lock.json') != {row['id']: row['proof_sha256'] for row in manifest['receipts']}:
        raise ValueError('Proof lock differs from the admitted set.')


def prepare(output):
    output = output.resolve()
    if not output.is_relative_to(ROOT / 'runs') or output.exists() or launch.authorization_marker().exists():
        raise ValueError('A fresh owned admission and unused grant are required.')
    if (ORIGINAL / 'paid_launch.json').exists() or (ORIGINAL / 'paid_controller').exists():
        raise ValueError('Do not replace any paid run.')
    _, tasks, inputs = preparation.frozen_inputs()
    source = ORIGINAL / 'frozen_source'
    source_hashes = {str(file.relative_to(source)): preparation.digest(file)
                     for file in sorted((source / 'tableflow/extraction').rglob('*.py'))}
    jobs, receipts = inspect_proofs(ORIGINAL, inputs, source_hashes)
    if {row['task_id'] for row in jobs} != set(tasks):
        raise ValueError('Do not narrow the fixed denominator.')
    old_locks = preparation.read(ORIGINAL / 'runtime_lock.json')
    queue_path = (preparation.SCRIPTS / 'run_spider2_module_paired.py').relative_to(ROOT).as_posix()
    for name, expected in old_locks.items():
        if name != queue_path and preparation.digest(ROOT / name) != expected:
            raise ValueError('Generation/runtime changed beyond queue admission: ' + name)
    for row in receipts:
        base = Path(row['proof']).parent
        config = preparation.read(base / 'trial_config.json')
        for name, expected in config['harness_sources'].items():
            if preparation.digest(ROOT / name) != expected:
                raise ValueError('The per-task execution harness changed: ' + name)
    output.mkdir(parents=True)
    for row in receipts:
        destination = output / 'proofs' / row['id'] / 'preflight'
        destination.mkdir(parents=True)
        original = Path(row['proof']).parent
        for name in ('preflight.json', 'trial_config.json'):
            shutil.copyfile(original / name, destination / name)
    preparation.write(output / 'jobs.json', jobs)
    preparation.write(output / 'public_input_lock.json', inputs)
    preparation.write(output / 'proof_lock.json', {row['id']: row['proof_sha256'] for row in receipts})
    manifest = {'created_utc': datetime.now(timezone.utc).isoformat(), 'fixed_denominator': 62,
        'ready': 61, 'unscored': 1, 'frozen_source': str(source), 'receipts': receipts,
        'historical_answers_merged': False, 'original_proofs_relabelled': False,
        'admission_change_only': True, 'model_calls': 0, 'quota_queries': 0,
        'blocked_tasks_receive_no_model_calls': True, 'quality_gate': 'No old answers or scores select admission.'}
    preparation.write(output / 'admission_manifest.json', manifest)
    locks = dict(old_locks)
    locks[queue_path] = preparation.digest(ROOT / queue_path)
    for file in (Path(__file__), Path(launch.__file__), output / 'jobs.json', output / 'proof_lock.json',
                 output / 'admission_manifest.json', output / 'public_input_lock.json'):
        locks[file.relative_to(ROOT).as_posix()] = preparation.digest(file)
    preparation.write(output / 'runtime_lock.json', locks)
    with zipfile.ZipFile(output / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in locks:
            archive.write(ROOT / name, name)
    for name in locks:
        destination = output / 'runtime_snapshot' / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    validate(output, launch.CONSENT_ID, 1240)
    print(json.dumps({'fixed_denominator': 62, 'ready': 61, 'unscored': 1,
                      'model_calls': 0, 'quota_queries': 0, 'new_generation_changes': False}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    if args.run_models:
        raise SystemExit(launch.run(args.output, launch.CONSENT_ID, 1240,
                                   validator=validate, command_builder=command))
    prepare(args.output)
