from audit_generated_input_feedback import inspect_calls, references


def test_cte_shadow_is_not_an_external_target_read():
    assert references('WITH report AS (SELECT 1 AS id) SELECT * FROM report') == set()


def test_generated_target_is_distinguished_from_preserved_original_relation():
    bridge = [{'alias': 'report', 'schema': 'main', 'table': 'report'}]
    call = {'model_path': 'models/report.sql', 'status': 'completed',
            'last_sql': 'SELECT * FROM report', 'source_bridge': bridge}
    fresh = inspect_calls([call], [])[0]
    assert fresh['matches'][0]['kind'] == 'generated_target_self_reference'
    original = inspect_calls([call], bridge)[0]
    assert original['matches'][0]['kind'] == 'preexisting_target_reference'


def test_incomplete_call_and_other_table_are_not_declared_self_reads():
    bridge = [{'alias': 'other', 'schema': 'main', 'table': 'other'}]
    rows = inspect_calls([{'model_path': 'models/report.sql', 'status': 'completed',
        'last_sql': 'select * from other', 'source_bridge': bridge}, {'status': 'failed'}], [])
    assert not rows[0]['matches'] and rows[1]['status'] == 'uncaptured_or_incomplete_sql'
