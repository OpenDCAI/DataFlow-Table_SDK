"""One fixed task: relax request protection, not step/token budgets or scoring."""

import argparse
from pathlib import Path

import run_contract_pair as pair


def configure():
    pair.TASK = 'asana001'
    pair.ARMS = ('contract_first',)
    pair.CONTEXT_PAIR = False
    pair.CONTEXT_MODE = 'task_relevant'
    pair.PROJECT_HTTP_TIMEOUT = 600
    pair.MODULE_HTTP_TIMEOUT = 600
    pair.EXTRA_RUNTIME_FILES = (Path(__file__).resolve(),)
    pair.SMOKE_FILE = pair.ROOT / 'packages/tableflow-bench/extraction/tests/test_context_retrieval.py'
    pair.SMOKE_NODE = str(pair.SMOKE_FILE) + '::test_actual_loop_hands_public_target_identity_to_planner_and_real_entry'
    return pair.ROOT / 'runs/spider33_20261025/asana_transport600_one_r1'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    destination = configure()
    action = pair.run if args.run_models else pair.prepare
    action(destination, arms=pair.ARMS, spend_stop_usd=1)
