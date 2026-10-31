import json
import sqlite3
import zipfile

import pytest

from extraction.bird_sql.data import public_question, datasource_specs, select_cases, extract_databases
from extraction.bird_sql.score import compare, execute


@pytest.fixture
def database(tmp_path):
    file = tmp_path / 'db.sqlite'
    with sqlite3.connect(file) as db:
        db.execute('CREATE TABLE people(name TEXT)')
        db.executemany('INSERT INTO people VALUES (?)', [(' Ada ',), ('Ada',), ('Ada',), (None,)])
        db.execute('CREATE TABLE other(id INTEGER)')
    return file


def test_all_tables_are_exposed_instead_of_silently_first_table_only(database):
    assert [row['name'] for row in datasource_specs(database)] == ['other', 'people']


def test_public_question_never_contains_reference_sql_or_answer_fields():
    row = {'question': 'Who?', 'evidence': 'Use the stated source.', 'SQL': 'SECRET_GOLD', 'answer': 'SECRET_ANSWER'}
    assert public_question(row) == 'Who?\n\nPublic evidence:\nUse the stated source.'


def test_official_style_sets_include_empty_results_and_preserve_literal_values(database):
    assert compare(database, 'SELECT name FROM people WHERE 0', 'SELECT name FROM people WHERE 0')['ex'] == 1
    assert compare(database, 'SELECT name FROM people WHERE 0', 'SELECT name FROM people WHERE 0')['legacy_ex'] == 0
    assert compare(database, "SELECT 'ada'", "SELECT 'Ada'")['ex'] == 0
    assert compare(database, "SELECT 'ada'", "SELECT 'Ada'")['legacy_ex'] == 1
    assert compare(database, "SELECT 'Ada' UNION ALL SELECT 'Ada'", "SELECT 'Ada'")['ex'] == 1
    assert compare(database, 'SELECT 1,2', 'SELECT 2,1')['ex'] == 0


@pytest.mark.parametrize('sql', ['DELETE FROM people', 'DROP TABLE people', "ATTACH ':memory:' AS otherdb", 'PRAGMA user_version=7'])
def test_scoring_cannot_mutate_or_attach_other_databases(database, sql):
    assert execute(database, sql)['status'] == 'sqlite_error'
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT count(*) FROM people').fetchone()[0] == 4


def test_read_errors_and_resource_guards_are_not_empty_success(database):
    assert compare(database, 'SELECT missing FROM people', 'SELECT name FROM people')['ex'] == 0
    assert compare(database, 'SELECT 1', 'SELECT missing FROM people')['ex'] is None
    assert execute(database, 'SELECT * FROM people', maximum_rows=1)['status'] == 'row_guard'


def test_stratified_selection_uses_only_database_difficulty_and_fixed_ids():
    rows = [{'question_id': i, 'db_id': db, 'difficulty': level, 'SQL': 'unread'}
            for i, db, level in [(3, 'a', 'simple'), (2, 'a', 'moderate'), (1, 'a', 'simple'), (4, 'b', 'simple')]]
    assert select_cases(rows) == [1, 2, 4]
    assert select_cases(rows[::-1]) == [1, 2, 4]


def test_archive_traversal_is_rejected_before_any_extraction(tmp_path):
    (tmp_path / 'dev.json').write_text(json.dumps([{'question_id': 1, 'db_id': 'db'}]))
    with zipfile.ZipFile(tmp_path / 'dev_databases.zip', 'w') as zipped:
        zipped.writestr('dev_databases/db/../../escape', 'bad')
    with pytest.raises(ValueError):
        extract_databases(tmp_path)
    assert not (tmp_path / 'dev_databases').exists()
