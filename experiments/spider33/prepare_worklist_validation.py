"""Freeze and preflight the fixed62 worklist candidate. No credentials or paid mode."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'
EXPERIMENTS = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))
from extraction.spider2_dbt.provided_completion import trial_proof_ready

STOP_POLICY = {'stop_before_next_model_dispatch': True, 'automatic_retry': False,
               'unknown_usage_stops_trial': True}
POLICY = {'effective_max_output_tokens': 8192, 'module_request_timeout_seconds': 600,
    'enhanced_candidate_mode': 'off', 'quality_preset': 'profile', 'enhanced_plan_mode': 'model',
    'enhanced_provided_relation_mode': 'initial_snapshot', 'enhanced_provided_completion_mode': 'all_missing',
    'enhanced_context_mode': 'task_relevant', 'enhanced_input_mode': 'all',
    'module_generation_mode': 'contract_first', 'project_strategy': 'public_worklist_first'}


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def command(output):
    source = output / 'frozen_source'
    return [sys.executable, str(SCRIPTS / 'run_spider2_module_paired.py'),
        '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'),
        '--output', str(output / 'offline'), '--control-source', str(source), '--enhanced-source', str(source),
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'),
        '--workers', '4', '--job-selection-json', str(output / 'jobs.json'),
        '--runtime-lock-json', str(output / 'runtime_lock.json'), '--model', 'claude-sonnet-5',
        '--max-model-steps', '20', '--module-max-output-tokens', '8192',
        '--module-request-timeout-seconds', '600', '--project-request-timeout-seconds', '600',
        '--module-candidate-mode', 'off', '--module-quality-preset', 'profile', '--module-plan-mode', 'model',
        '--module-generation-mode', 'contract_first', '--module-project-strategy', 'public_worklist_first',
        '--module-context-mode', 'task_relevant', '--module-input-mode', 'all',
        '--module-provided-relation-mode', 'initial_snapshot', '--provided-completion-mode', 'all_missing',
        '--scorer-timeout-seconds', '360', '--gold-self-match-timeout-seconds', '900', '--watchdog-seconds', '1800']


def validate_proof(proof, task, inputs):
    if (not trial_proof_ready(proof, 'all_missing') or proof.get('task_id') != task
            or proof.get('profile') != 'enhanced' or proof.get('model_calls') != 0
            or proof.get('public_input_hashes') != inputs
            or proof.get('transport_failure_policy') != STOP_POLICY
            or proof.get('project_request_timeout_seconds') != 600
            or proof.get('scorer_timeout_seconds') != 360
            or proof.get('gold_self_match_timeout_seconds') != 900
            or proof.get('scorer_policy') != {'duckdb_connection_threads': 1, 'official_comparison': 'unmodified'}
            or any(proof.get('module_generation_policy', {}).get(key) != value for key, value in POLICY.items())):
        raise ValueError('Wrong or incomplete offline worklist proof: ' + task)


def frozen_inputs():
    original = ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'
    rows = [row for row in read(original)['rows'] if row['profile'] == 'enhanced']
    tasks = [row['task_id'] for row in rows]
    if len(tasks) != 62 or len(set(tasks)) != 62:
        raise ValueError('Retain exactly the original fixed62, without score-based exclusions.')
    inputs = {}
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples'
    for row in rows:
        archived = Path(row['trial_directory']).resolve()
        if not archived.is_relative_to(ROOT / 'runs'):
            raise ValueError('Archived trial escapes its owner.')
        hashes = read(archived / 'trial_config.json')['public_input_hashes']
        for name, expected in hashes.items():
            file = (public / row['task_id'] / name).resolve()
            if (not file.is_relative_to((public / row['task_id']).resolve())
                    or not file.is_file() or digest(file) != expected):
                raise ValueError('Public input changed: ' + row['task_id'] + '/' + name)
        inputs[row['task_id']] = hashes
    return original, sorted(tasks), inputs


def validate_preparation(output):
    jobs = read(output / 'jobs.json')
    gates = read(output / 'offline/progress.json')
    expected = {(job['task_id'], 'enhanced') for job in jobs}
    if (len(jobs) != 62 or len(expected) != 62 or gates.get('state') != 'completed'
            or gates.get('workers_active') != 0 or len(gates['jobs']) != 62
            or {(job['task_id'], job['profile']) for job in gates['jobs']} != expected
            or any(job['state'] != 'preflight_ready' for job in gates['jobs'])
            or gates['usage'].get('requests_started', 0) != 0
            or gates['usage'].get('requests_completed', 0) != 0):
        raise ValueError('All fixed62 offline gates must close with zero model calls.')
    locks = read(output / 'runtime_lock.json')
    inputs = read(output / 'public_input_lock.json')
    for name, expected_hash in locks.items():
        file = (ROOT / name).resolve()
        if not file.is_relative_to(ROOT) or not file.is_file() or digest(file) != expected_hash:
            raise ValueError('Frozen runtime changed: ' + name)
    for job in gates['jobs']:
        proof = read(output / 'offline' / job['id'] / 'preflight/preflight.json')
        validate_proof(proof, job['task_id'], inputs[job['task_id']])
        for name, value in proof['harness_sources'].items():
            if locks.get(name.replace('\\', '/')) != value:
                raise ValueError('Preflight harness is not archived: ' + name)
    return gates


def prepare(output):
    output = output.resolve()
    if not output.is_relative_to(ROOT / 'runs') or output.exists():
        raise ValueError('A new owned runs directory is required; never overwrite a preparation.')
    original, tasks, inputs = frozen_inputs()
    source = output / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    write(output / 'jobs.json', [{'task_id': task, 'profile': 'enhanced'} for task in tasks])
    write(output / 'public_input_lock.json', inputs)
    runtime = set(source.rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update(SCRIPTS / name for name in (
        'run_extraction_baseline.py', 'run_spider2_module_trial.py', 'run_spider2_module_paired.py'))
    runtime.update(EXPERIMENTS / name for name in (
        'public_model_worklist.py', 'worklist_first_generator.py', 'test_worklist_first_generator.py',
        'test_worklist_probe.py', 'run_greenhouse_worklist_probe.py', 'run_contract_pair.py'))
    runtime.update({Path(__file__), original,
        ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py'})
    locks = {file.relative_to(ROOT).as_posix(): digest(file) for file in sorted(runtime)}
    write(output / 'runtime_lock.json', locks)
    with zipfile.ZipFile(output / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in locks:
            archive.write(ROOT / name, name)
    for name in locks:
        destination = output / 'runtime_snapshot' / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    manifest = {'state': 'preparing', 'created_utc': datetime.now(timezone.utc).isoformat(),
        'fixed_denominator': 62, 'target_correct': 21, 'policy': POLICY, 'model': 'claude-sonnet-5',
        'workers': 4, 'shared_requests_per_task': 20, 'grace': 0, 'automatic_retries': False,
        'offline_gold_self_test_seconds': 900, 'candidate_scorer_seconds': 360, 'task_infra_seconds': 1800,
        'maximum_planned_requests': 1240, 'historical_answers_merged': False,
        'paid_authorization_received': False, 'paid_dispatch_supported_here': False,
        'proposed_observed_spend_stop_usd': 20, 'proposed_account_reserve_usd': 50,
        'guard_scope': 'Observed stop-dispatch, not a provider hard cap; in-flight calls may exceed it.',
        'separate_provided_input_baseline': True, 'offline_command': command(output)}
    write(output / 'preparation.json', manifest)
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'PYTHONPATH': os.pathsep.join([str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src'), str(EXPERIMENTS)]),
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false'}
    with (output / 'actual_task_loop_smoke.log').open('w', encoding='utf-8') as log:
        result = subprocess.run([sys.executable, '-m', 'pytest',
            str(EXPERIMENTS / 'test_worklist_first_generator.py'), str(EXPERIMENTS / 'test_worklist_probe.py'),
            '-q', '--tb=short'], cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=120)
    if result.returncode:
        raise ValueError('Actual task-loop smoke failed; no offline queue or paid work.')
    with (output / 'offline.stdout.log').open('w', encoding='utf-8') as log:
        result = subprocess.run(command(output), cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        raise ValueError('Offline queue failed; preserve diagnostics without paid work.')
    validate_preparation(output)
    manifest.update(state='offline_ready_awaiting_authorization', model_calls=0, quota_queries=0,
                    finished_utc=datetime.now(timezone.utc).isoformat(), runtime_files=len(locks))
    write(output / 'preparation.json', manifest)
    print(json.dumps({key: manifest[key] for key in ('state', 'fixed_denominator', 'model_calls', 'quota_queries', 'runtime_files')}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    prepare(parser.parse_args().output)
