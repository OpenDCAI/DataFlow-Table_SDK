"""Fail closed on a confounded or billable offline comparison."""

import copy

import pytest

import prepare_feedback_pair as preparation


def proof():
    return {'ready_for_model': True, 'model_calls': 0, 'profile': 'enhanced', 'task_id': 'tickit002',
        'module_generation_policy': {'enhanced_input_mode': 'logical_catalog', 'effective_max_output_tokens': 8192},
        'scorer_policy': {'official_comparison': 'unmodified'}, 'scorer_timeout_seconds': 600,
        'project_request_timeout_seconds': 180, 'public_input_hashes': {'public.sql': 'same'},
        'harness_sources': {'module_adapter.py': 'same'},
        'public_context_probe': {'effective_mode': 'input_aware'}, 'project_state': 'task_missing_models'}


def test_exact_product_delta_only():
    before = {'tableflow/extraction/core/result_checks.py': 'old', 'stable.py': 'same'}
    after = {**before, 'tableflow/extraction/core/result_checks.py': 'new'}
    assert preparation.source_delta(before, after) == ['tableflow/extraction/core/result_checks.py']
    with pytest.raises(ValueError, match='Unexpected product'):
        preparation.source_delta(before, {**after, 'stable.py': 'changed'})
    with pytest.raises(ValueError, match='inventory'):
        preparation.source_delta(before, {**after, 'another.py': 'new'})


@pytest.mark.parametrize('key', ['module_generation_policy', 'public_input_hashes', 'harness_sources',
                                'public_context_probe', 'profile'])
def test_context_policy_or_harness_drift_rejects_pair(key):
    before, after = proof(), proof()
    after[key] = 'different'
    with pytest.raises(ValueError, match='differs'):
        preparation.compare_preflight(before, after)


def test_incomplete_or_billable_gate_rejected():
    before = proof()
    for changes in ({'ready_for_model': False}, {'model_calls': 1}):
        with pytest.raises(ValueError, match='zero model calls'):
            preparation.compare_preflight(before, {**copy.deepcopy(before), **changes})
    assert 'public_context_probe' in preparation.compare_preflight(before, copy.deepcopy(before))


def test_future_commands_have_same_generation_policy_and_separate_paths(tmp_path):
    before = preparation.command(tmp_path, 'without_partial_feedback')
    after = preparation.command(tmp_path, 'with_partial_feedback')
    for flag in ('--source-root', '--output'):
        index = before.index(flag) + 1
        assert before[index] != after[index]
        before[index] = after[index] = '<isolated>'
    assert before == after
    assert before[before.index('--profile') + 1] == 'enhanced'
    assert before[before.index('--max-model-steps') + 1] == '20'
    assert '--preflight-proof' not in before


def test_scope_pair_allows_only_one_new_helper_and_repair_binding_change():
    before = {'tableflow/extraction/tools/repair_tools.py': 'old', 'stable.py': 'same'}
    after = {**before, 'tableflow/extraction/tools/repair_tools.py': 'new',
             'tableflow/extraction/core/sql_binding.py': 'new-helper'}
    assert preparation.source_delta(before, after, 'scope_binding') == [
        'tableflow/extraction/core/sql_binding.py', 'tableflow/extraction/tools/repair_tools.py']
    with pytest.raises(ValueError, match='Unexpected product'):
        preparation.source_delta(before, {**after, 'stable.py': 'changed'}, 'scope_binding')
    with pytest.raises(ValueError, match='inventory'):
        preparation.source_delta(before, {**after, 'extra.py': 'new'}, 'scope_binding')
    with pytest.raises(ValueError, match='inventory'):
        preparation.source_delta(before, {'tableflow/extraction/tools/repair_tools.py': 'new'}, 'scope_binding')


def test_scope_pair_uses_authorized_task_and_equal_flags(tmp_path):
    config = preparation.comparison_config('scope_binding')
    assert config['task_id'] == 'greenhouse001'
    commands = [preparation.command(tmp_path, arm, config['task_id']) for arm in config['arms']]
    for command in commands:
        for flag in ('--source-root', '--output'):
            command[command.index(flag) + 1] = '<isolated>'
    assert commands[0] == commands[1]
    assert commands[0][commands[0].index('--task-id') + 1] == 'greenhouse001'
