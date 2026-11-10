"""Aliases of an owned runs directory work without allowing workspace escapes."""

import importlib.util
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location('calculation_trial_ownership',
    ROOT / 'experiments/spider33/run_calculation_context_trial.py')
trial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial)


def alias_directory(link, target):
    if os.name == 'nt':
        subprocess.run(['powershell.exe', '-NoProfile', '-Command',
            'New-Item -ItemType Junction -Path $env:TF_TEST_LINK -Target $env:TF_TEST_TARGET | Out-Null'],
            env={**os.environ, 'TF_TEST_LINK': str(link), 'TF_TEST_TARGET': str(target)},
            check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_regular_owned_trial_is_accepted(tmp_path, monkeypatch):
    (tmp_path / 'runs').mkdir()
    monkeypatch.setattr(trial, 'ROOT', tmp_path)
    assert trial.owned_trial_directory(tmp_path / 'runs' / 'new-trial') == tmp_path / 'runs/new-trial'


def test_junction_runs_accepts_both_alias_and_canonical_output(tmp_path, monkeypatch):
    runtime, physical = tmp_path / 'runtime', tmp_path / 'physical-runs'
    runtime.mkdir()
    physical.mkdir()
    alias_directory(runtime / 'runs', physical)
    monkeypatch.setattr(trial, 'ROOT', runtime)
    for value in (runtime / 'runs' / 'new-trial', physical / 'new-trial'):
        assert trial.owned_trial_directory(value) == physical / 'new-trial'


def test_nested_alias_cannot_escape_owned_runs(tmp_path, monkeypatch):
    runs, outside = tmp_path / 'runs', tmp_path / 'outside'
    runs.mkdir()
    outside.mkdir()
    alias_directory(runs / 'escape', outside)
    monkeypatch.setattr(trial, 'ROOT', tmp_path)
    with pytest.raises(ValueError, match='Owned trial'):
        trial.owned_trial_directory(runs / 'escape' / 'trial')


@pytest.mark.parametrize('relative', ['runs', 'runs/../outside', 'runs-sibling/trial'])
def test_root_traversal_and_prefix_sibling_are_not_trials(tmp_path, monkeypatch, relative):
    (tmp_path / 'runs').mkdir()
    monkeypatch.setattr(trial, 'ROOT', tmp_path)
    with pytest.raises(ValueError, match='Owned trial'):
        trial.owned_trial_directory(tmp_path / relative)
