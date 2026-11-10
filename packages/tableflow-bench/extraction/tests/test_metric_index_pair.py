from pathlib import Path

import pytest


@pytest.fixture
def experiment(monkeypatch):
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root / 'experiments/spider33'))
    import run_metric_index_pair as experiment
    keys = ('TASK', 'ARMS', 'CONTEXT_PAIR', 'CONTEXT_MODE', 'PROJECT_STRATEGY',
            'PROJECT_HTTP_TIMEOUT', 'MODULE_HTTP_TIMEOUT', 'SMOKE_FILE', 'SMOKE_NODE',
            'EXTRA_RUNTIME_FILES', 'command', 'check_proofs', 'write')
    for key in keys:
        monkeypatch.setattr(experiment.pair, key, getattr(experiment.pair, key))
    experiment.configure()
    return experiment


def test_paid_pair_commands_keep_same_real_generation_and_shared_budget(experiment, tmp_path):
    for arm in ('off', 'on'):
        args = experiment.pair.command(tmp_path, arm)
        assert Path(args[1]).name == 'run_metric_index_trial.py'
        for flag, value in (('--max-model-steps', '20'), ('--module-max-output-tokens', '8192'),
                            ('--module-input-mode', 'logical'), ('--module-generation-mode', 'contract_first'),
                            ('--module-project-strategy', 'public_worklist_first'), ('--metric-index-arm', arm),
                            ('--module-request-timeout-seconds', '600')):
            assert args[args.index(flag) + 1] == value
        assert '--preflight' not in args
        assert '--preflight' in experiment.pair.command(tmp_path, arm, preflight=True)


def test_runtime_includes_index_code_and_real_entry_test(experiment):
    names = {path.name for path in experiment.pair.EXTRA_RUNTIME_FILES}
    assert {'supplied_metric_slices.py', 'worklist_metric_index_context.py',
            'run_metric_index_trial.py', 'run_metric_index_pair.py'} <= names
    assert 'test_metric_index_context.py' in experiment.pair.SMOKE_NODE
