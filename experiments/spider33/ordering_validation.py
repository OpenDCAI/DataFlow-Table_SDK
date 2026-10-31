"""One independent fixed62 validation after the positive ordering mechanism pair."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import prepare_worklist_validation as prep
import launch_worklist_validation as launch

ROOT = prep.ROOT
OUTPUT = ROOT / 'runs/spider33_20261026/ordering_fixed62_r3'
PREVIOUS = ROOT / 'runs/spider33_20261026/ordering_fixed62_r1'
REFERENCE = 'active_goal_20261026_ordering_fixed62_pre_dispatch_recovery02'
PAIR = ROOT / 'runs/spider33_20261026/f1001_ordering_context_pair_r1'
BASELINE = ROOT / 'runs/spider33_20261026/worklist_closed_audited_r1.json'


def command(output, *, paid):
    argv = prep.command(output)
    argv[1] = str(Path(__file__).with_name('run_ordering_queue.py'))
    argv[argv.index('--module-input-mode') + 1] = 'logical'
    if paid:
        argv[argv.index('--output') + 1] = str(output / 'paid_controller')
        argv += ['--minimum-remaining-quota', '25000000', '--maximum-spend-quota', '10000000',
                 '--quota-check-interval-seconds', '120', '--run-models']
    return argv


def check_mechanism_pair():
    report = prep.read(PAIR / 'paid_execution/report.json')
    audit = prep.read(PAIR / 'terminal_accounting_audit.json')
    jobs = {row['arm']: row for row in report['jobs']}
    if (report['state'] != 'completed' or report.get('runtime_unchanged') is not True
            or set(jobs) != {'off', 'on'} or jobs['off']['score']['correct'] != 0
            or jobs['on']['score']['correct'] != 1
            or not audit['all_started_have_terminal_receipts']
            or any(row['http_errors'] or row['unknown_usage'] or row['step_limit_exceeded'] for row in audit['arms'])):
        raise ValueError('The closed positive mechanism pair and complete accounting are required.')


def prepare():
    if OUTPUT.exists():
        raise ValueError('One fresh fixed-cohort preparation; never overwrite results.')
    check_mechanism_pair()
    # The first attempt failed in CLI validation before quota/model dispatch.
    # Reuse only its locked manifest here; validate() still rehashes every public
    # input before the new paid queue can run.
    previous_exit = prep.read(PREVIOUS / 'paid_exit.json')
    previous_launch = prep.read(PREVIOUS / 'paid_launch.json')
    if (previous_exit['returncode'] != 2 or (PREVIOUS / 'paid_controller/progress.json').exists()
            or any(PREVIOUS.rglob('attempt-starts/*.jsonl'))
            or prep.digest(PREVIOUS / 'jobs.json') != previous_launch['jobs_sha256']
            or prep.digest(PREVIOUS / 'public_input_lock.json') != previous_launch['public_input_lock_sha256']):
        raise ValueError('Only an audited pre-dispatch configuration failure can use this recovery.')
    old_jobs = prep.read(PREVIOUS / 'jobs.json')
    tasks = [row['task_id'] for row in old_jobs]
    if len(tasks) != 62 or len(set(tasks)) != 62 or any(row['profile'] != 'enhanced' for row in old_jobs):
        raise ValueError('The original fixed62 must remain unchanged.')
    inputs = prep.read(PREVIOUS / 'public_input_lock.json')
    source = OUTPUT / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    prep.write(OUTPUT / 'jobs.json', [{'task_id': task, 'profile': 'enhanced'} for task in tasks])
    prep.write(OUTPUT / 'public_input_lock.json', inputs)
    runtime = set(source.rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update(prep.SCRIPTS / name for name in (
        'run_extraction_baseline.py', 'run_spider2_module_trial.py', 'run_spider2_module_paired.py'))
    runtime.update(Path(__file__).parent / name for name in (
        'ordering_validation.py', 'run_ordering_queue.py', 'run_calculation_context_trial.py',
        'worklist_calculation_context.py', 'worklist_materialized_dependencies.py', 'worklist_declared_dependencies.py',
        'declared_dependency_hints.py', 'build_declared_public_ancestors.py', 'public_model_worklist.py',
        'worklist_first_generator.py', 'prepare_worklist_validation.py', 'launch_worklist_validation.py',
        'report_provided_validation.py', 'small_diagnostic_permission.json'))
    smoke = [ROOT / 'packages/tableflow-bench/extraction/tests' / name for name in (
        'test_ordering_context.py', 'test_calculation_context.py', 'test_extraction_generalization.py',
        'test_source_isolated_preflight.py')]
    runtime.update(smoke)
    runtime.update([PAIR / 'paid_execution/report.json', PAIR / 'terminal_accounting_audit.json', BASELINE,
                    ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py'])
    hashes = {str(path.relative_to(ROOT)): prep.digest(path) for path in sorted(runtime)}
    prep.write(OUTPUT / 'runtime_lock.json', hashes)
    with zipfile.ZipFile(OUTPUT / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(ROOT / name, name)
    with (OUTPUT / 'offline_smoke.log').open('w', encoding='utf-8') as log:
        result = subprocess.run([sys.executable, '-m', 'pytest', *map(str, smoke), '-q', '--tb=short'],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=180)
    if result.returncode:
        raise ValueError('Offline actual-Entry tests failed; paid dispatch remains disabled.')
    prep.write(OUTPUT / 'queue_smoke_jobs.json', [{'task_id': 'f1001', 'profile': 'enhanced'}])
    smoke_command = command(OUTPUT, paid=False)
    smoke_command[smoke_command.index('--output') + 1] = str(OUTPUT / 'queue_smoke')
    smoke_command[smoke_command.index('--job-selection-json') + 1] = str(OUTPUT / 'queue_smoke_jobs.json')
    smoke_command[smoke_command.index('--workers') + 1] = '1'
    with (OUTPUT / 'offline_queue_smoke.log').open('w', encoding='utf-8') as log:
        process = subprocess.Popen(smoke_command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        try:
            returncode = process.wait(timeout=360)
        except subprocess.TimeoutExpired:
            queue = launch.load('ordering_smoke_cleanup', prep.SCRIPTS / 'run_spider2_module_paired.py')
            queue.terminate_tree(process)
            raise ValueError('Offline queue smoke timed out; no model dispatch.')
    progress = prep.read(OUTPUT / 'queue_smoke/progress.json')
    if (returncode or progress['state'] != 'completed' or progress['usage']['requests_started']
            or len(progress['jobs']) != 1 or progress['jobs'][0]['state'] != 'preflight_ready'):
        raise ValueError('Actual CLI queue preflight failed; do not run models.')
    prep.write(OUTPUT / 'preparation.json', {
        'state': 'ready_for_individual_offline_preflight', 'created_utc': datetime.now(timezone.utc).isoformat(),
        'fixed_denominator': 62, 'workers': 4, 'model': 'claude-sonnet-5',
        'module_input_mode': 'logical', 'module_generation_mode': 'contract_first',
        'project_strategy': 'public_worklist_first', 'provided_ancestor_materialization': True,
        'calculation_context_enabled': True, 'ordering_context_enabled': True,
        'max_model_requests_per_task': 20, 'maximum_requests_total': 1240, 'grace': 0,
        'automatic_retries': False, 'historical_answers_merged': False, 'model_calls': 0,
        'individual_preflight_required_before_model_call': True,
        'actual_cli_queue_preflight_passed': True, 'previous_attempt_real_requests': 0,
        'preflight_blocked_tasks_remain_in_fixed_denominator': True,
        'observed_stop_usd': 20, 'reserve_usd': 50, 'quota_interval_seconds': 120,
        'positive_pair_sha256': prep.digest(PAIR / 'paid_execution/report.json'),
        'prior_baseline_sha256': prep.digest(BASELINE), 'runtime_lock_sha256': prep.digest(OUTPUT / 'runtime_lock.json'),
        'paid_command': command(OUTPUT, paid=True), 'runtime_files': len(hashes)})
    print({'prepared_tasks': len(tasks), 'model_calls': 0, 'offline_preflight_before_each_model_trial': True})


def validate(output, reference, requests):
    if output.resolve() != OUTPUT.resolve() or reference != REFERENCE or requests != 1240:
        raise ValueError('Exact independently frozen fixed62 validation required.')
    if launch.authorization_marker().exists() or (OUTPUT / 'paid_launch.json').exists() or (OUTPUT / 'paid_controller').exists():
        raise ValueError('Already launched; no automatic restart or retries.')
    manifest = prep.read(OUTPUT / 'preparation.json')
    if (manifest['state'] != 'ready_for_individual_offline_preflight' or manifest['model_calls'] != 0
            or manifest['fixed_denominator'] != 62 or manifest['maximum_requests_total'] != requests
            or manifest.get('actual_cli_queue_preflight_passed') is not True
            or manifest['runtime_lock_sha256'] != prep.digest(OUTPUT / 'runtime_lock.json')
            or manifest['paid_command'] != command(OUTPUT, paid=True)
            or manifest['prior_baseline_sha256'] != prep.digest(BASELINE)):
        raise ValueError('Prepared protocol or baseline changed.')
    queue = launch.load('ordering_fixed62_lock_check', prep.SCRIPTS / 'run_spider2_module_paired.py')
    if queue.runtime_lock_errors(ROOT, prep.read(OUTPUT / 'runtime_lock.json')):
        raise ValueError('Frozen runtime changed.')
    _, tasks, inputs = prep.frozen_inputs()
    if (prep.read(OUTPUT / 'jobs.json') != [{'task_id': task, 'profile': 'enhanced'} for task in tasks]
            or prep.read(OUTPUT / 'public_input_lock.json') != inputs):
        raise ValueError('Fixed tasks or public inputs changed.')
    check_mechanism_pair()


def run():
    launch.CONSENT_ID = REFERENCE
    return launch.run(OUTPUT, REFERENCE, 1240, validator=validate,
        command_builder=lambda output: command(output, paid=True), authorization_context={
            'authorization_source': 'active_user_goal_and_standing_no_prompt_spending_instruction',
            'authorization_ref': REFERENCE,
            'spending_guard_source': 'Agent-selected USD20 observation stop and USD50 reserve, not a new user grant.',
            'original_closed_usd20_grant_reset': False})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    raise SystemExit(run() if args.run_models else prepare())
