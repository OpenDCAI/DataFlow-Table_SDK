import importlib.util
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
spec = importlib.util.spec_from_file_location('recovered_rollover',
    ROOT / 'experiments/finish_recovered_claude_repeats.py')
rollover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollover)


def decide(**changes):
    data = {'original': {'state': 'controllers_closed'},
            'continuation': {'state': 'controllers_closed'},
            'spider': {'state': 'completed', 'jobs': [
                {'state': 'preflight_blocked' if i < 4 else 'completed'} for i in range(67)]},
            'bird_valid': 300, 'live': [False, False]}
    data.update(changes)
    return rollover.rollover_decision(**data)


def test_ready_joins_bird_and_spider_with_disclosed_reference_blocks():
    assert decide() == 'ready'


@pytest.mark.parametrize('live', [[True, False], [False, True], [True, True]])
def test_any_live_controller_prevents_rollover_even_if_state_looks_closed(live):
    assert decide(live=live) == 'waiting_for_live_r2'


def test_missing_bird_task_is_not_completion():
    assert decide(bird_valid=299) == 'needs_bird_recovery'


@pytest.mark.parametrize('issue', ['duplicates', 'malformed'])
def test_ambiguous_accounting_blocks_new_paid_round(issue):
    assert decide(**{issue: True}) == 'needs_accounting_review'


def test_dead_process_with_nonterminal_journal_requires_recovery():
    assert decide(original={'state': 'running'}) == 'needs_process_recovery'


def test_spider_infra_failures_must_be_resolved_before_rollover():
    spider = {'state': 'completed', 'jobs': [{'state': 'completed'} for _ in range(67)]}
    spider['jobs'][0]['error_class'] = 'infra_failure'
    assert decide(spider=spider) == 'needs_spider_infra_recovery'


def test_unvisited_spider_tasks_are_not_a_complete_sweep():
    assert decide(spider={'state': 'completed', 'jobs': []}) == 'needs_spider_recovery'


@pytest.mark.parametrize('name', ['../replicate-02', 'replicate-03', 'replicate-02/inner'])
def test_registry_cannot_union_outside_campaign_or_another_repeat(tmp_path, name):
    with pytest.raises(ValueError):
        rollover.safe_segment(tmp_path, name)
