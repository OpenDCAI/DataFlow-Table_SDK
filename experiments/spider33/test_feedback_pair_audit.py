"""Clock normalization cannot conceal a changed task, source value or policy."""

import json

from audit_feedback_pair import normalize_dbt_log_clock


def request(clock, source_time='17:35:10'):
    packet = {'initial_public_project_diagnostic': {'state': 'task_public_metadata_error',
        'dbt_parse_output': '\x1b[0m' + clock + '  Running with dbt=1.9.8\n'},
        'task': 'Return events at ' + source_time}
    return {'model': 'offline', 'messages': [{'role': 'user',
        'content': 'Batched public project inspection:\n' + json.dumps(packet)}]}


def test_only_dbt_log_clock_differences_are_normalized_without_mutation():
    before, after = request('01:05:54'), request('01:06:50')
    original = json.dumps(before)
    assert before != after
    assert normalize_dbt_log_clock(before) == normalize_dbt_log_clock(after)
    assert json.dumps(before) == original


def test_real_public_time_values_are_not_normalized():
    assert normalize_dbt_log_clock(request('01:05:54')) != normalize_dbt_log_clock(
        request('01:06:50', source_time='17:36:10'))


def test_model_and_budget_differences_are_not_normalized():
    before, after = request('01:05:54'), request('01:06:50')
    after['model'] = 'other'
    after['max_tokens'] = 8192
    assert normalize_dbt_log_clock(before) != normalize_dbt_log_clock(after)
