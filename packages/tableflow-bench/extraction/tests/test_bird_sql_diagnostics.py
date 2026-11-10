import importlib.util
from pathlib import Path
import sqlite3

import pytest


ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location('bird_sql_diagnose', ROOT / 'experiments/bird_sql/diagnose_pair.py')
diagnose = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(diagnose)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'source.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE places (id INTEGER, region TEXT, code TEXT COLLATE NOCASE)')
        db.executemany('INSERT INTO places VALUES (?, ?, ?)', [(1, 'east Bohemia', 'ABC'), (2, 'Prague', 'X')])
        db.execute('CREATE TABLE other (id INTEGER, region TEXT)')
    return path


def test_literal_case_observation_without_rewrite(database):
    result = diagnose.unmatched_literals(database, "SELECT COUNT(*) FROM places p WHERE p.region='East Bohemia'")
    assert result['observations'][0]['ascii_case_variant_candidates'] == ['east Bohemia']
    assert result['probes'] == 1


def test_native_collation_is_respected(database):
    result = diagnose.unmatched_literals(database, "SELECT id FROM places WHERE code='abc'")
    assert result['observations'] == []


@pytest.mark.parametrize('sql', [
    "SELECT id FROM places WHERE NOT region='Missing'",
    "SELECT id FROM places WHERE region='Missing' OR id=1",
    "SELECT id FROM places WHERE id IN (SELECT id FROM places WHERE region='Missing')",
    "SELECT p.id FROM places p JOIN other o ON p.id=o.id WHERE region='Missing'",
])
def test_ambiguous_or_negative_scopes_are_not_guessed(database, sql):
    assert diagnose.unmatched_literals(database, sql)['observations'] == []


def test_existing_value_and_safe_conjunction(database):
    assert diagnose.unmatched_literals(database, "SELECT id FROM places WHERE region='Prague'")['observations'] == []
    result = diagnose.unmatched_literals(database, "SELECT id FROM places WHERE region='Missing' AND id=1")
    assert result['observations'][0]['literal'] == 'Missing'


def test_query_does_not_write(database):
    diagnose.unmatched_literals(database, "DELETE FROM places WHERE region='Prague'")
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT COUNT(*) FROM places').fetchone()[0] == 2
