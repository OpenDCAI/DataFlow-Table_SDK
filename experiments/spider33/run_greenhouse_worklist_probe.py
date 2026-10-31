"""One missing-output diagnostic, shared20 with no retry or cohort expansion."""

import argparse
from pathlib import Path

import run_contract_pair as pair


def configure():
    directory = Path(__file__).resolve().parent
    pair.TASK = 'greenhouse001'
    pair.ARMS = ('contract_first',)
    pair.CONTEXT_PAIR = False
    pair.CONTEXT_MODE = 'task_relevant'
    pair.PROJECT_STRATEGY = 'public_worklist_first'
    pair.PROJECT_HTTP_TIMEOUT = 600
    pair.MODULE_HTTP_TIMEOUT = 600
    pair.EXTRA_RUNTIME_FILES = (Path(__file__).resolve(), directory / 'public_model_worklist.py',
                                directory / 'worklist_first_generator.py')
    pair.SMOKE_FILE = directory / 'test_worklist_first_generator.py'
    pair.SMOKE_NODE = str(pair.SMOKE_FILE)
    return pair.ROOT / 'runs/spider33_20261025/greenhouse_worklist_first_one_r1'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    output = configure()
    action = pair.run if args.run_models else pair.prepare
    action(output, arms=pair.ARMS, spend_stop_usd=1)
