import pytest

from restore_bird_public_questions import public_question


def test_whitelist_drops_all_simulator_and_scorer_material_not_just_known_keys():
    raw = {'instance_id': 'x', 'selected_database': 'db', 'amb_user_query': 'List customers',
           'query': 'unambiguous examiner query', 'sol_sql': 'reference', 'test_cases': ['secret'],
           'user_query_ambiguity': {'answer': 'hidden'}, 'new_unknown_control_field': 'private',
           'follow_up': {'query': 'future phase not legally observed yet'}}
    assert public_question(raw) == {'instance_id': 'x', 'selected_database': 'db', 'amb_user_query': 'List customers'}


@pytest.mark.parametrize('field', ['instance_id', 'selected_database', 'amb_user_query'])
def test_missing_public_field_cannot_be_backfilled_from_hidden_query(field):
    raw = {'instance_id': 'x', 'selected_database': 'db', 'amb_user_query': 'List customers', 'query': 'hidden'}
    del raw[field]
    with pytest.raises(ValueError):
        public_question(raw)
