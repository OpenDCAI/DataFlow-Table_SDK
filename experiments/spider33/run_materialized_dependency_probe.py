"""One full task, up to20 actual calls/USD1 observed stop, never a cohort rerun."""

import argparse
from pathlib import Path
import re

import run_contract_pair as pair


def configure(task_id):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', task_id):
        raise ValueError('Literal public task identity required.')
    directory = Path(__file__).resolve().parent
    pair.TASK, pair.ARMS = task_id, ('contract_first',)
    pair.CONTEXT_PAIR, pair.CONTEXT_MODE = False, 'task_relevant'
    pair.PROJECT_STRATEGY = 'public_worklist_first'
    pair.PROJECT_HTTP_TIMEOUT = pair.MODULE_HTTP_TIMEOUT = 600
    pair.SMOKE_FILE = directory / 'test_worklist_materialized_dependencies.py'
    pair.SMOKE_NODE = str(pair.SMOKE_FILE) + '::test_full_real_entry_loop_consumes_computed_inputs_without_outer_drafts'
    pair.EXTRA_RUNTIME_FILES = tuple(directory / name for name in (
        'run_materialized_dependency_probe.py', 'run_materialized_dependency_trial.py',
        'worklist_materialized_dependencies.py', 'worklist_declared_dependencies.py',
        'declared_dependency_hints.py', 'build_declared_public_ancestors.py',
        'public_model_worklist.py', 'worklist_first_generator.py', 'prepare_worklist_validation.py',
        'small_diagnostic_permission.json', 'test_worklist_materialized_dependencies.py',
        'test_worklist_declared_dependencies.py', 'test_worklist_first_generator.py'))
    original = pair.command

    def command(output, arm, *, preflight=False):
        args = original(output, arm, preflight=preflight)
        args[1] = str(directory / 'run_materialized_dependency_trial.py')
        args[args.index('--module-input-mode') + 1] = 'logical'
        return args
    pair.command = command
    return pair.ROOT / ('runs/spider33_20261026/' + task_id + '_materialized_workflow_r3')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task-id', required=True)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    output = configure(args.task_id)
    if args.run_models:
        pair.run(output, arms=pair.ARMS, spend_stop_usd=1)
    else:
        pair.prepare(output, arms=pair.ARMS, spend_stop_usd=1)
