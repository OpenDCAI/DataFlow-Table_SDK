from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
from start_independent_spider_r3 import ready


def state():
    return {'state': 'completed', 'jobs': [{'state': 'completed'} for _ in range(7)]}


def test_live_owner_blocks_new_replicate():
    assert not ready(state(), True)


def test_finished_sweep_can_advance_without_docker():
    assert ready(state(), False)


@pytest.mark.parametrize('job_state', ['queued', 'running', 'worker_error'])
def test_unfinished_or_unexplained_exit_cannot_advance(job_state):
    value = state()
    value['jobs'][0]['state'] = job_state
    assert not ready(value, False)


def test_disclosed_terminal_resource_failure_is_not_retried_as_same_run():
    value = state()
    value['jobs'][0]['state'] = 'resource_blocked'
    assert ready(value, False)
