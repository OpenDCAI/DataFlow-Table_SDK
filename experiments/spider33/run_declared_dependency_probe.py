"""One declared-reference diagnostic, shared20 and an observed USD1 dispatch stop."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import runpy
import os

import run_contract_pair as pair

ROOT = pair.ROOT
OUTPUT = ROOT / 'runs/spider33_20261025/app_reporting_declared_dependencies_one_r1'
FROZEN = ROOT / 'runs/spider33_20261025/worklist_validation_r2/frozen_source'


def configure():
    directory = Path(__file__).resolve().parent
    pair.TASK, pair.ARMS = 'app_reporting001', ('contract_first',)
    pair.CONTEXT_PAIR, pair.CONTEXT_MODE = False, 'task_relevant'
    pair.PROJECT_STRATEGY = 'public_worklist_first'
    pair.PROJECT_HTTP_TIMEOUT = pair.MODULE_HTTP_TIMEOUT = 600
    pair.SMOKE_FILE = directory / 'test_worklist_declared_dependencies.py'
    pair.SMOKE_NODE = str(pair.SMOKE_FILE)
    pair.EXTRA_RUNTIME_FILES = (Path(__file__), directory / 'run_declared_dependency_trial.py',
        directory / 'declared_dependency_hints.py', directory / 'worklist_declared_dependencies.py',
        directory / 'worklist_first_generator.py', directory / 'public_model_worklist.py',
        directory / 'test_worklist_first_generator.py', *FROZEN.rglob('*.py'))
    original_command = pair.command

    def command(output, arm, *, preflight=False):
        args = original_command(output, arm, preflight=preflight)
        args[1] = str(directory / 'run_declared_dependency_trial.py')
        args[args.index('--source-root') + 1] = str(FROZEN)
        return args

    pair.command = command


def run():
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    quota = pair.load_queue().quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
    initial = pair.read(ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3/paid_controller/progress.json')['initial_gateway_quota']
    if (quota['total_granted'] != initial['total_granted']
            or quota['total_available'] <= initial['total_available'] - 9500000):
        raise ValueError('Reserve the full diagnostic USD1 inside the original observed USD20 window.')
    pair.run(OUTPUT, arms=pair.ARMS, spend_stop_usd=1)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    configure()
    if args.run_models:
        run()
    else:
        pair.prepare(OUTPUT, arms=pair.ARMS, spend_stop_usd=1)
