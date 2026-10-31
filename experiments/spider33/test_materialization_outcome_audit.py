from audit_materialization_revisions import events_from_messages, inspect_events


def write(step, content, success=True):
    return {'step': step, 'action': 'write_file', 'arguments': {'path': 'models/a.sql', 'content': 'caller proposal'},
            'response': {'success': success, 'written_sql': content}}


def build(step, valid=True):
    return {'step': step, 'action': 'run_dbt', 'arguments': {'command': 'run'},
            'response': {'success': True, 'validation_success': valid}}


def test_only_successful_changed_final_sql_after_build_is_flagged():
    events = [write(1, 'select 1'), build(2), write(3, 'select 2')]
    result = inspect_events(events + events)
    assert result['captured_events'] == 3
    assert result['observed_source_changes_after_build'] == ['models/a.sql']


def test_same_sql_or_failed_write_does_not_invent_late_edit():
    result = inspect_events([write(1, 'select 1'), build(2), write(3, 'select 1'), write(4, 'select 2', False)])
    assert not result['observed_source_changes_after_build']


def test_nothing_to_do_or_failed_build_does_not_clear_pending_edit():
    result = inspect_events([write(1, 'select 1'), build(2), write(3, 'select 2'), build(4, False)])
    assert result['last_successful_build_step'] == 2
    assert result['observed_source_changes_after_build'] == ['models/a.sql']


def test_malformed_messages_and_plans_are_not_outcome_evidence():
    messages = [{'role': 'assistant', 'content': '{"action":"write_file"}'},
                {'role': 'user', 'content': 'Tool result: not valid JSON'},
                {'role': 'user', 'content': 'Tool result: {"step":1,"action":"read_file","response":{"success":true}}'}]
    assert len(list(events_from_messages(messages))) == 1
