import duckdb

from audit_regex_escape_semantics import stats


def test_duckdb_pattern_probe_uses_regex_not_python_string_assumptions():
    with duckdb.connect(':memory:') as connection:
        connection.execute('create table movies(title varchar)')
        connection.executemany('insert into movies values (?)', [('Example (2024)',), ('Another (1999)',), (None,)])
        wrong = stats(connection, 'movies', 'title', r' \\([0-9]{4}\\)$', '')
        correct = stats(connection, 'movies', 'title', r' \([0-9]{4}\)$', '')
        assert wrong == {'rows': 3, 'non_null_rows': 2, 'pattern_matches': 0, 'values_changed': 0}
        assert correct == {'rows': 3, 'non_null_rows': 2, 'pattern_matches': 2, 'values_changed': 2}
        assert connection.execute('select title from movies order by title').fetchall() == [
            ('Another (1999)',), ('Example (2024)',), (None,)]
