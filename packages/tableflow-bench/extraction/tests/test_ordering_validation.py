from pathlib import Path

import pytest


@pytest.fixture
def validation(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
    import ordering_validation
    return ordering_validation


def test_fixed_queue_command_keeps_budget_and_geometry(validation, tmp_path):
    command = validation.command(tmp_path, paid=True)
    assert Path(command[1]).name == 'run_ordering_queue.py'
    for flag, value in [('--workers', '4'), ('--max-model-steps', '20'), ('--module-input-mode', 'logical'),
                        ('--module-generation-mode', 'contract_first'), ('--maximum-spend-quota', '10000000'),
                        ('--quota-check-interval-seconds', '120')]:
        assert command[command.index(flag) + 1] == value
    assert '--run-models' in command
    assert '--run-models' not in validation.command(tmp_path, paid=False)


def test_queue_routes_all_trials_to_same_enabled_profile(validation, monkeypatch):
    import run_ordering_queue
    monkeypatch.setattr(run_ordering_queue.queue, 'trial_command', lambda *args: ['python', 'old.py'])
    run_ordering_queue.configure()
    result = run_ordering_queue.queue.trial_command(None, None, None, None)
    assert Path(result[1]).name == 'run_calculation_context_trial.py'
    assert result[-3:] == ['--calculation-context-arm', 'on', '--ordering-context-pair']


def test_mechanism_gate_requires_real_positive_result(validation, monkeypatch):
    report = {'state': 'completed', 'runtime_unchanged': True,
              'jobs': [{'arm': 'off', 'score': {'correct': 0}}, {'arm': 'on', 'score': {'correct': 1}}]}
    audit = {'all_started_have_terminal_receipts': True,
             'arms': [{'http_errors': 0, 'unknown_usage': 0, 'step_limit_exceeded': False}]}
    monkeypatch.setattr(validation.prep, 'read', lambda path: audit if path.name == 'terminal_accounting_audit.json' else report)
    validation.check_mechanism_pair()
    report['jobs'][1]['score']['correct'] = 0
    with pytest.raises(ValueError, match='positive mechanism'):
        validation.check_mechanism_pair()
