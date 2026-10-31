"""Bounded read-only SQLite EX; no string normalization or empty-result penalty."""

from pathlib import Path
import sqlite3
import time


def execute(database, sql, *, timeout_seconds=30, maximum_rows=200000):
    if not isinstance(sql, str) or not sql.strip():
        return {'status': 'invalid_sql', 'rows': None}
    path = Path(database).resolve()
    if not path.is_file():
        raise ValueError('Existing database required; do not create an empty database.')
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    start = time.monotonic()
    with sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True) as db:
        db.execute('PRAGMA query_only=ON')
        db.set_authorizer(lambda operation, *_: sqlite3.SQLITE_OK if operation in allowed else sqlite3.SQLITE_DENY)
        db.set_progress_handler(lambda: int(time.monotonic() - start >= timeout_seconds), 1000)
        try:
            cursor = db.execute(sql)
            rows = []
            while batch := cursor.fetchmany(2000):
                rows.extend(batch)
                if len(rows) > maximum_rows:
                    return {'status': 'row_guard', 'rows': None}
            return {'status': 'executed', 'rows': rows, 'columns': [column[0] for column in cursor.description or []]}
        except sqlite3.Error as error:
            return {'status': 'timeout' if time.monotonic() - start >= timeout_seconds else 'sqlite_error',
                    'rows': None, 'error': str(error)}


def compare(database, predicted_sql, gold_sql):
    predicted, gold = execute(database, predicted_sql), execute(database, gold_sql)
    valid_gold = gold['status'] == 'executed'
    comparable = valid_gold
    equal = predicted['status'] == 'executed' and valid_gold and set(predicted['rows']) == set(gold['rows'])
    def legacy(rows):
        return {tuple(value.strip().lower() if isinstance(value, str) else value for value in row) for row in rows or []}
    old = predicted['status'] == 'executed' and valid_gold and bool(legacy(predicted['rows'])) and legacy(predicted['rows']) == legacy(gold['rows'])
    return {'ex': int(equal) if comparable else None, 'legacy_ex': int(old) if comparable else None,
            'pred_status': predicted['status'], 'gold_status': gold['status'],
            'pred_error': predicted.get('error'), 'gold_error': gold.get('error'),
            'pred_rows': len(predicted['rows']) if predicted['rows'] is not None else None,
            'gold_rows': len(gold['rows']) if gold['rows'] is not None else None,
            'rule': 'Exact SQLite row sets; ordering and multiplicity ignored, values and column positions unchanged.'}
