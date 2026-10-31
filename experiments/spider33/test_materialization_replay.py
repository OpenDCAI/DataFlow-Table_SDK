import json

import pytest

import replay_materialization_revisions as replay


def test_replay_uses_actual_module_sql_not_outer_proposal(tmp_path):
    event = {'action': 'write_file', 'arguments': {'path': 'models/a.sql', 'content': 'select wrong_proposal'},
             'response': {'success': True, 'written_sql': 'select actual_generated_sql'}}
    replay.apply_successful_write(tmp_path, {}, event)
    assert (tmp_path / 'models/a.sql').read_text() == 'select actual_generated_sql'


def test_failed_write_is_not_replayed(tmp_path):
    event = {'action': 'write_file', 'arguments': {'path': 'models/a.sql', 'content': 'select 1'},
             'response': {'success': False}}
    replay.apply_successful_write(tmp_path, {}, event)
    assert not list(tmp_path.rglob('*.sql'))


def test_reconstruction_cannot_escape_project(tmp_path):
    event = {'action': 'write_file', 'arguments': {'path': '../outside.sql', 'content': 'select 1'},
             'response': {'success': True}}
    with pytest.raises(ValueError, match='relative workspace'):
        replay.apply_successful_write(tmp_path, {}, event)


def test_conflicting_captured_outcomes_are_not_silently_chosen(tmp_path):
    snapshots = tmp_path / 'request-snapshots'
    snapshots.mkdir()
    for index, success in enumerate((True, False)):
        event = {'step': 1, 'action': 'run_dbt', 'response': {'success': success}}
        packet = {'messages': [{'role': 'user', 'content': 'Tool result: ' + json.dumps(event)}]}
        (snapshots / f'{index}.json').write_text(json.dumps(packet))
    with pytest.raises(ValueError, match='Conflicting'):
        replay.captured_events(tmp_path)
