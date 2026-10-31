"""One scheduling-only continuation after a verified progress-publication crash."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import time
import zipfile

import launch_worklist_validation as launch
import prepare_worklist_validation as prep
import resume_ordering_unstarted as recovery
from resume_worklist_unstarted import active_original_processes, select_unstarted

ROOT = prep.ROOT
ORIGINAL, PREVIOUS = recovery.ORIGINAL, recovery.OUTPUT
OUTPUT = ROOT / 'runs/spider33_20261026/ordering_fixed62_r3_unstarted_r2'
QUEUE_FILE = 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py'


def check_quiescent():
    for segment in (ORIGINAL, PREVIOUS, OUTPUT):
        if active_original_processes(segment):
            raise ValueError('Evaluation still live; refuse duplicate dispatch.')


def revised_runtime():
    queue = launch.load('publication_recovery_queue', prep.SCRIPTS / 'run_spider2_module_paired.py')
    original = prep.read(ORIGINAL / 'runtime_lock.json')
    changed = queue.runtime_lock_errors(ROOT, original)
    if [Path(row['file']).as_posix() for row in changed] != [QUEUE_FILE]:
        raise ValueError('Only the progress-publication coordinator revision is permitted.')
    revised = dict(original)
    revised[changed[0]['file']] = prep.digest(ROOT / QUEUE_FILE)
    return queue, revised


def command(output, initial):
    argv = recovery.continuation_command(prep.read(ORIGINAL / 'paid_launch.json')['argv_without_credentials'], output, initial)
    argv[argv.index('--runtime-lock-json') + 1] = str(output / 'runtime_lock.json')
    return argv


def prepare():
    if OUTPUT.exists():
        raise ValueError('Fresh continuation required.')
    check_quiescent()
    previous_exit = prep.read(PREVIOUS / 'exit.json')
    log = (PREVIOUS / 'controller.stdout.log').read_text(encoding='utf-8')
    if previous_exit['returncode'] != 1 or 'PermissionError' not in log or 'progress.json.tmp' not in log:
        raise ValueError('Expected observed publication failure not found.')
    queue, runtime = revised_runtime()
    previous_path = PREVIOUS / 'paid_controller/progress.json'
    selected = select_unstarted(prep.read(previous_path), PREVIOUS / 'paid_controller')
    initial = prep.read(ORIGINAL / 'paid_controller/progress.json')['initial_gateway_quota']
    prep.write(OUTPUT / 'jobs.json', selected)
    prep.write(OUTPUT / 'runtime_lock.json', runtime)
    with zipfile.ZipFile(OUTPUT / 'coordinator_revision.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        archive.write(ROOT / QUEUE_FILE, QUEUE_FILE)
        archive.write(Path(__file__), str(Path(__file__).relative_to(ROOT)))
    prep.write(OUTPUT / 'continuation.json', {
        'created_utc': recovery.now(), 'original': str(ORIGINAL), 'previous': str(PREVIOUS),
        'fixed_denominator': 62, 'selected_never_started': len(selected), 'workers': 2,
        'runtime_changed_files': [QUEUE_FILE], 'revision': 'Bounded retry of PermissionError during atomic progress publication only',
        'model_logic_changed': False, 'automatic_paid_retries': False,
        'previous_progress_sha256': prep.digest(previous_path),
        'jobs_sha256': prep.digest(OUTPUT / 'jobs.json'),
        'runtime_lock_sha256': prep.digest(OUTPUT / 'runtime_lock.json'),
        'script_sha256': prep.digest(Path(__file__)),
        'original_initial_quota': initial, 'absolute_dispatch_floor': max(25000000, initial['total_available'] - 10000000),
        'authorization_source': 'active_goal_and_standing_autonomous_testing_instruction',
        'original_usd20_window_reset': False, 'historical_answers_merged': False,
        'argv_without_credentials': command(OUTPUT, initial)})
    print(json.dumps({'prepared_never_started': len(selected), 'model_calls': 0, 'workers': 2}), flush=True)


def run():
    check_quiescent()
    receipt = prep.read(OUTPUT / 'continuation.json')
    for file, key in (('jobs.json', 'jobs_sha256'), ('runtime_lock.json', 'runtime_lock_sha256')):
        if prep.digest(OUTPUT / file) != receipt[key]:
            raise ValueError('Prepared recovery changed: ' + file)
    if receipt['script_sha256'] != prep.digest(Path(__file__)):
        raise ValueError('Recovery script changed.')
    if receipt['previous_progress_sha256'] != prep.digest(PREVIOUS / 'paid_controller/progress.json'):
        raise ValueError('Previous progress changed after selection.')
    if select_unstarted(prep.read(PREVIOUS / 'paid_controller/progress.json'), PREVIOUS / 'paid_controller') != prep.read(OUTPUT / 'jobs.json'):
        raise ValueError('Never-started selection changed.')
    queue, runtime = revised_runtime()
    if runtime != prep.read(OUTPUT / 'runtime_lock.json'):
        raise ValueError('Coordinator/runtime revision changed.')
    memory = recovery.memory_status()
    if memory['free_physical'] < 4 * 1024 ** 3 or memory['free_commit'] < 8 * 1024 ** 3:
        raise ValueError('Insufficient local memory headroom.')
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    quota = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
    if quota['total_granted'] != receipt['original_initial_quota']['total_granted'] or quota['total_available'] <= receipt['absolute_dispatch_floor']:
        raise ValueError('Original observed spending allowance unavailable or accounting grant changed.')
    with (OUTPUT / 'launch.json').open('x', encoding='utf-8') as handle:
        json.dump({'pid': os.getpid(), 'started_utc': recovery.now(), 'quota': quota, 'memory': memory}, handle)
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'}
    with (OUTPUT / 'controller.stdout.log').open('w', encoding='utf-8') as log:
        child = subprocess.Popen(receipt['argv_without_credentials'], cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
        prep.write(OUTPUT / 'processes.json', {'supervisor_pid': os.getpid(), 'controller_pid': child.pid})
        checked = 0
        try:
            while child.poll() is None:
                launch.stop_dispatch_on_observed_budget(OUTPUT)
                if time.monotonic() >= checked:
                    memory = recovery.memory_status()
                    prep.write(OUTPUT / 'memory_status.json', {'checked_utc': recovery.now(), **memory})
                    if memory['free_physical'] < 1024 ** 3 or memory['free_commit'] < 2 * 1024 ** 3:
                        prep.write(OUTPUT / 'resource_stop.json', {'checked_utc': recovery.now(), **memory})
                        queue.terminate_tree(child)
                        break
                    checked = time.monotonic() + 30
                time.sleep(1)
        finally:
            if child.poll() is None:
                queue.terminate_tree(child)
            prep.write(OUTPUT / 'exit.json', {'finished_utc': recovery.now(), 'returncode': child.poll(), 'automatic_restart': False})
    launch.close_accounting(OUTPUT)
    import report_ordering_progress_audited as audit
    result = audit.collect()
    print(json.dumps({k: v for k, v in result.items() if k != 'jobs'}), flush=True)
    return child.returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    raise SystemExit(run() if args.run_models else prepare())
