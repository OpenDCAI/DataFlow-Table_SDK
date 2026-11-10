"""Offline readiness must not be promoted into benchmark scores or hide failures."""

import json

import pytest

import export_spider_offline_recovery as exporter


@pytest.fixture
def evidence(tmp_path):
    directory = tmp_path / 'trial'
    directory.mkdir()
    config = {'preflight_only': True, 'task_id': 'sample', 'sources': {}, 'harness_sources': {},
              'module_generation_policy': {'bridge_execution_policy': {'memory_mib': 1024}}}
    report = {'model_calls': 0, 'ready_for_model': True, 'real_entry_offline_execution_success': True,
              'sources': {}, 'harness_sources': {}, 'data_bridge': [{'rows': 3, 'roundtrip_mismatches': 0}],
              'task_id': 'sample', 'official_gold_self_match': True, 'dbt_parse_returncode': 0,
              'input_scope_probe': {}, 'provided_relation_probe': {},
              'module_generation_policy': config['module_generation_policy']}
    guard = {'status': 'exited', 'child_exit_code': 0, 'assigned_before_execution': True,
             'memory_limit_notification_received': False}
    for path, value in [(directory / 'preflight.json', report), (directory / 'trial_config.json', config),
                        (directory / 'preflight_phase.json', {'phase': 'closed', 'model_calls': 0}),
                        (directory.with_name('trial_guard.json'), guard)]:
        path.write_text(json.dumps(value))
    return directory


def change(path, **fields):
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def test_closed_readiness_is_not_a_benchmark_score(evidence):
    row = exporter.trial_evidence(evidence)
    assert row['ready_for_model'] and row['model_calls'] == 0 and row['benchmark_score'] is None
    assert row['sum_relation_rows_not_distinct_entities'] == 3


@pytest.mark.parametrize('fields', [{'status': 'running'}, {'child_exit_code': 1},
    {'assigned_before_execution': False}, {'memory_limit_notification_received': True}])
def test_unverified_guard_never_exports_as_readiness(evidence, fields):
    change(evidence.with_name('trial_guard.json'), **fields)
    with pytest.raises(ValueError):
        exporter.trial_evidence(evidence)


def test_nonzero_model_use_is_not_offline_evidence(evidence):
    change(evidence / 'preflight.json', model_calls=1)
    with pytest.raises(ValueError):
        exporter.trial_evidence(evidence)


def test_data_mismatch_is_not_hidden_by_readiness_flag(evidence):
    change(evidence / 'preflight.json', data_bridge=[{'rows': 3, 'roundtrip_mismatches': 1}])
    with pytest.raises(ValueError):
        exporter.trial_evidence(evidence)


def test_closed_failure_remains_failure_without_invented_diagnosis(evidence):
    change(evidence.with_name('trial_guard.json'), child_exit_code=1)
    change(evidence / 'preflight_phase.json', phase='full_source_bridge_export_and_exact_verification')
    row = exporter.failed_trial_evidence(evidence)
    assert row['guard']['child_exit_code'] == 1 and row['benchmark_score'] is None
    assert row['console_log_sha256'] is None
