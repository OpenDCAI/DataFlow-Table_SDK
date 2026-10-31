"""The next cohort must not silently revive the failed adaptive policy."""

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('cohort_policy_test', ROOT / 'experiments/spider33/run_cohort.py')
cohort = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cohort)


def test_explicit_catalog_policy_keeps_candidate_generation_off():
    assert cohort.policy_options('input_catalog') == {
        'candidate': 'off', 'context': 'input_aware', 'inputs': 'logical_catalog'}
    assert cohort.policy_options('legacy_adaptive')['candidate'] == 'adaptive'
    with pytest.raises(ValueError):
        cohort.policy_options('unknown')


@pytest.mark.parametrize('extra', [
    ['--run-models'], ['--run-models', '--authorized-model-requests', '40'],
    ['--run-models', '--prepare-only'], ['--maximum-spend-usd', 'nan'],
])
def test_unsafe_paid_or_conflicting_arguments_reject_before_files_or_credentials(tmp_path, extra):
    output = tmp_path / 'must-not-exist'
    with patch('sys.argv', ['run_cohort.py', '--output', str(output), *extra]), \
            patch.object(cohort.runpy, 'run_path', side_effect=AssertionError('No credentials')), \
            pytest.raises(SystemExit) as failure:
        cohort.main()
    assert failure.value.code == 2
    assert not output.exists()


def test_prepare_only_freezes_complete_cohort_without_worker_or_quota_calls(tmp_path, monkeypatch):
    scripts = tmp_path / 'packages/tableflow-bench/extraction/scripts'
    script = tmp_path / 'experiments/spider33/run_cohort.py'
    public = tmp_path / 'external/spider2-upstream/spider2-dbt'
    prior = tmp_path / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'
    tasks = ['task' + str(index) for index in range(62)]
    files = [script, scripts / 'run_spider2_module_paired.py', scripts / 'run_spider2_module_trial.py',
        scripts / 'run_extraction_baseline.py', public / 'evaluation_suite/eval_utils.py',
        tmp_path / 'src/tableflow/extraction/extraction_entry.py']
    for file in files:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('# fixture only\n')
    prior.parent.mkdir(parents=True)
    prior.write_text(json.dumps({'rows': [{'task_id': task, 'profile': 'enhanced'} for task in tasks]}))
    manifest = public / 'examples/spider2-dbt.jsonl'
    manifest.parent.mkdir(parents=True)
    manifest.write_text('\n'.join(json.dumps({'instance_id': task}) for task in tasks))
    monkeypatch.setattr(cohort, 'ROOT', tmp_path)
    monkeypatch.setattr(cohort, 'SCRIPTS', scripts)
    monkeypatch.setattr(cohort, '__file__', str(script))
    output = tmp_path / 'prepared'
    with patch('sys.argv', ['run_cohort.py', '--output', str(output), '--prepare-only',
                           '--module-policy', 'input_catalog', '--maximum-spend-usd', '20']), \
            patch.object(cohort.subprocess, 'run', side_effect=AssertionError('No workers')), \
            patch.object(cohort.runpy, 'run_path', side_effect=AssertionError('No credentials')):
        assert cohort.main() == 0
    frozen = json.loads((output / 'experiment_manifest.json').read_text())
    report = json.loads((output / 'preparation_report.json').read_text())
    plan = json.loads((output / 'dispatch_plan.json').read_text())
    assert frozen['task_ids'] == tasks and frozen['maximum_planned_model_requests'] == 1240
    assert frozen['module_mode']['candidate'] == 'off'
    assert frozen['maximum_observed_spend_quota'] == 10000000
    assert frozen['authorized_model_requests'] is None
    assert report['model_calls'] == report['quota_queries'] == report['workers_launched'] == 0
    assert not report['full_cohort_preflight_complete'] and not report['quality_gain_verified']
    command = plan['argv_without_paid_flag']
    assert command[command.index('--module-input-mode') + 1] == 'logical_catalog'
    assert command[command.index('--module-context-mode') + 1] == 'input_aware'
    assert '--run-models' not in command
