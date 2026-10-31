"""Freeze a single-task off/on public-constraint experiment; no paid mode."""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

import prepare_worklist_validation as prep

ROOT = prep.ROOT
DIRECTORY = Path(__file__).resolve().parent
TASK = 'pendo001'
ARMS = ('off', 'on')


def validate_task(task_id):
    if (not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', task_id)
            or not (ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task_id).is_dir()):
        raise ValueError('An existing literal public task identity is required.')
    return task_id


def command(output, arm, *, preflight=True, task_id=TASK):
    if arm not in ARMS:
        raise ValueError('Only the fixed off/on diagnostic arms are supported.')
    validate_task(task_id)
    destination = output / ('preflight' if preflight else 'trials') / arm
    args = [sys.executable, str(DIRECTORY / 'run_public_contract_trial.py'),
        '--public-contract-arm', arm,
        '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'),
        '--source-root', str(output / 'frozen_source'), '--output', str(destination),
        '--profile', 'enhanced', '--task-id', task_id, '--model', 'claude-sonnet-5',
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'),
        '--max-model-steps', '20', '--module-max-output-tokens', '8192',
        '--module-request-timeout-seconds', '600', '--project-request-timeout-seconds', '600',
        '--scorer-timeout-seconds', '360', '--gold-self-match-timeout-seconds', '900',
        '--module-candidate-mode', 'off', '--module-quality-preset', 'profile',
        '--module-plan-mode', 'model', '--module-context-mode', 'task_relevant',
        '--module-input-mode', 'all', '--module-generation-mode', 'contract_first',
        '--module-project-strategy', 'public_worklist_first',
        '--module-provided-relation-mode', 'initial_snapshot', '--provided-completion-mode', 'all_missing']
    return args + (['--preflight'] if preflight else [
        '--preflight-proof', str(output / 'preflight' / arm / 'preflight.json')])


def validate_proofs(output, *, task_id=TASK):
    validate_task(task_id)
    proofs = [prep.read(output / 'preflight' / arm / 'preflight.json') for arm in ARMS]
    for proof in proofs:
        if (not proof.get('ready_for_model') or not proof.get('official_gold_self_match')
                or proof.get('model_calls') != 0 or proof.get('task_id') != task_id):
            raise ValueError('Both complete zero-model gates must pass.')
    for field in ('profile', 'sources', 'harness_sources', 'public_input_hashes', 'scorer_policy',
                  'module_generation_policy', 'project_request_timeout_seconds', 'scorer_timeout_seconds',
                  'gold_self_match_timeout_seconds', 'transport_failure_policy', 'project_state'):
        if proofs[0].get(field) != proofs[1].get(field):
            raise ValueError('Paired settings differ beyond the explicit contract adapter: ' + field)
    return proofs


def prepare(output, *, task_id=TASK):
    validate_task(task_id)
    output = output.resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('A fresh owned output is required; never overwrite an experiment.')
    shutil.copytree(ROOT / 'src/tableflow/extraction', output / 'frozen_source/tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    files = set((output / 'frozen_source').rglob('*.py'))
    files.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    files.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    files.update(prep.SCRIPTS / name for name in (
        'run_extraction_baseline.py', 'run_spider2_module_trial.py', 'run_spider2_module_paired.py'))
    files.update(DIRECTORY / name for name in (
        'public_model_worklist.py', 'worklist_first_generator.py', 'public_output_test_contract.py',
        'worklist_public_output_contracts.py', 'run_public_contract_trial.py',
        'test_worklist_public_output_contracts.py', 'test_worklist_first_generator.py',
        'test_public_contract_pair_preparation.py'))
    files.update({Path(__file__), ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py'})
    hashes = {path.relative_to(ROOT).as_posix(): prep.digest(path) for path in sorted(files)}
    prep.write(output / 'runtime_lock.json', hashes)
    with zipfile.ZipFile(output / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(ROOT / name, name)
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
        'PYTHONPATH': os.pathsep.join([str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src'), str(DIRECTORY)])}
    with (output / 'offline_task_loop_smoke.log').open('w', encoding='utf-8') as log:
        result = subprocess.run([sys.executable, '-m', 'pytest',
            str(DIRECTORY / 'test_worklist_public_output_contracts.py'),
            str(DIRECTORY / 'test_public_contract_pair_preparation.py'), '-q'],
            cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=120)
    if result.returncode:
        raise ValueError('Offline actual Entry/task-loop smoke failed.')
    for arm in ARMS:
        folder = output / 'preflight' / arm
        folder.mkdir(parents=True)
        with (folder / 'stdout.log').open('w', encoding='utf-8') as log:
            result = subprocess.run(command(output, arm, task_id=task_id), cwd=ROOT, env=environment,
                                    stdout=log, stderr=subprocess.STDOUT, timeout=1100)
        if result.returncode:
            raise ValueError('Offline preflight failed for ' + arm)
    validate_proofs(output, task_id=task_id)
    if any(prep.digest(ROOT / name) != expected for name, expected in hashes.items()):
        raise ValueError('Frozen runtime changed during preparation.')
    prep.write(output / 'manifest.json', {
        'state': 'offline_ready_awaiting_separate_authorization', 'task_id': task_id, 'arms': list(ARMS),
        'model_calls': 0, 'quota_queries': 0, 'paid_execution_supported_here': False,
        'paid_authorization_received': False,
        'comparison_axis': 'Public declared constraints and their bounded rejected-candidate feedback only; same product and base harness.',
        'max_requests_per_arm': 20, 'maximum_requests_total': 40,
        'proposed_observed_spend_stop_usd': 3, 'new_budget_not_yet_authorized': True,
        'automatic_retry': False, 'automatic_expansion': False, 'grace': 0,
        'task_watchdog_seconds': 1800, 'scorer_seconds': 360,
        'selection': 'Known public-constraint failure diagnostic; not a random generalization sample or cohort accuracy claim.',
        'runtime_lock_sha256': prep.digest(output / 'runtime_lock.json'),
        'proof_sha256': {arm: prep.digest(output / 'preflight' / arm / 'preflight.json') for arm in ARMS},
        'paid_commands_without_credentials': {arm: command(output, arm, preflight=False, task_id=task_id) for arm in ARMS},
        'finished_utc': datetime.now(timezone.utc).isoformat()})
    print('Offline pair ready: zero model calls, no paid launch or quota queries.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--task-id', default=TASK)
    args = parser.parse_args()
    prepare(args.output, task_id=args.task_id)
