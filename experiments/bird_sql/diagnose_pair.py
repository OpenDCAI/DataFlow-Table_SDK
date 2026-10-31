"""Offline failure observations. Reference results never enter generation."""

import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import time

import sqlglot
from sqlglot import exp

from extraction.bird_sql.data import database_paths, load_cases
from extraction.bird_sql.score import execute


def quote(value):
    return '"' + value.replace('"', '""') + '"'


def unmatched_literals(database, sql, *, maximum_probes=6, seconds=5):
    """Inspect only positive equalities in one flat public-source SELECT.

    Missing literals are observations, not proof that a predicate is wrong.
    No SQL is rewritten, and ambiguous/subquery scopes are deliberately skipped.
    """
    try:
        tree = sqlglot.parse_one(sql, read='sqlite')
    except (sqlglot.errors.ParseError, TypeError):
        return {'status': 'unsupported_sql', 'observations': []}
    if not isinstance(tree, exp.Select) or len(list(tree.find_all(exp.Select))) != 1:
        return {'status': 'complex_scope_skipped', 'observations': []}
    where = tree.args.get('where')
    if where is None:
        return {'status': 'no_filter', 'observations': []}
    start = time.monotonic()
    observations, probed = [], 0
    with sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro&immutable=1', uri=True) as db:
        db.execute('PRAGMA query_only=ON')
        db.set_progress_handler(lambda: int(time.monotonic() - start >= seconds), 1000)
        names = {name.casefold(): name for name, in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        aliases = {}
        for table in tree.find_all(exp.Table):
            if table.name.casefold() not in names or table.args.get('db') or table.args.get('catalog'):
                return {'status': 'unknown_source_skipped', 'observations': []}
            alias = table.alias_or_name.casefold()
            if alias in aliases:
                return {'status': 'ambiguous_alias_skipped', 'observations': []}
            aliases[alias] = names[table.name.casefold()]
        columns = {table: {row[1].casefold(): row[1] for row in db.execute('PRAGMA table_info(' + quote(table) + ')')}
                   for table in set(aliases.values())}
        try:
            for node in where.find_all(exp.EQ):
                if probed >= maximum_probes:
                    break
                parent = node.parent
                while parent is not None and not isinstance(parent, exp.Where):
                    if not isinstance(parent, (exp.And, exp.Paren)):
                        break
                    parent = parent.parent
                if not isinstance(parent, exp.Where):
                    continue
                column, literal = node.this, node.expression
                if isinstance(literal, exp.Column):
                    column, literal = literal, column
                if not isinstance(column, exp.Column) or not isinstance(literal, exp.Literal) or not literal.is_string:
                    continue
                if column.table:
                    table = aliases.get(column.table.casefold())
                    matches = [table] if table and column.name.casefold() in columns[table] else []
                else:
                    matches = [table for table in aliases.values() if column.name.casefold() in columns[table]]
                if len(matches) != 1:
                    continue
                table = matches[0]
                name = columns[table][column.name.casefold()]
                value = literal.this
                probed += 1
                # Respect the source column's native equality/collation first.
                exists = db.execute('SELECT 1 FROM ' + quote(table) + ' WHERE ' + quote(name) + ' = ? LIMIT 1',
                                    (value,)).fetchone()
                if exists:
                    continue
                candidates = db.execute('SELECT DISTINCT ' + quote(name) + ' COLLATE BINARY FROM ' + quote(table)
                    + ' WHERE LOWER(' + quote(name) + ') = LOWER(?) LIMIT 3', (value,)).fetchall()
                observations.append({'table': table, 'column': name, 'literal': value,
                    'source_equal_value_exists': False, 'ascii_case_variant_candidates': [row[0] for row in candidates],
                    'certainty': 'source-value observation; not a semantic verdict or repair authorization'})
        except sqlite3.Error as error:
            return {'status': 'probe_interrupted', 'error': str(error), 'observations': observations, 'probes': probed}
    return {'status': 'checked', 'observations': observations, 'probes': probed}


def analyze(root):
    plan = json.loads((root / 'plan.json').read_text())
    cases = {row['question_id']: row for row in load_cases(plan['data_root'])}
    databases = database_paths(plan['data_root'])
    findings = []
    for path in sorted((root / 'trials').glob('*/*/record.json')):
        record = json.loads(path.read_text(encoding='utf-8'))
        if record.get('score', {}).get('ex') != 0:
            continue
        case = cases[record['question_id']]
        database = databases[case['db_id']]
        predicted, reference = execute(database, record['predicted_sql']), execute(database, case['SQL'])
        pred_columns, ref_columns = predicted.get('columns'), reference.get('columns')
        literal = unmatched_literals(database, record['predicted_sql'])
        flags = []
        if pred_columns is not None and ref_columns is not None and len(pred_columns) != len(ref_columns):
            flags.append('output_column_count_mismatch')
        if literal['observations']:
            flags.append('unmatched_source_literal')
        if predicted['status'] != 'executed':
            flags.append('sql_execution_failure')
        if not flags:
            flags.append('other_result_mismatch_needs_semantic_review')
        findings.append({'arm': path.parent.parent.name, 'question_id': record['question_id'],
            'db_id': case['db_id'], 'difficulty': case['difficulty'], 'flags': flags,
            'predicted_columns': pred_columns, 'reference_column_count': len(ref_columns) if ref_columns is not None else None,
            'literal_check': literal, 'record_path': str(path.relative_to(root)),
            'actual_requests': record.get('actual_requests'), 'entry_success': record.get('entry_success')})
    first_requests = []
    for identity in plan['question_ids']:
        hashes = {}
        for arm in ('control52', 'current'):
            folder = root / 'trials' / arm / str(identity)
            starts = [json.loads(line) for path in (folder / 'attempt-starts').glob('*.jsonl')
                      for line in path.read_text().splitlines() if line.strip()]
            if not starts:
                continue
            first = min(starts, key=lambda row: datetime.fromisoformat(row['time_utc']))
            snapshot = first.get('request_snapshot') or {}
            path = folder / snapshot.get('path', 'missing')
            if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == snapshot.get('sha256'):
                hashes[arm] = snapshot['sha256']
        if len(hashes) == 2:
            first_requests.append({'question_id': identity, 'sha256': hashes,
                                   'identical': hashes['control52'] == hashes['current']})
    return {'model_calls': 0, 'benchmark': plan['benchmark'], 'findings': findings,
        'first_request_comparison': {'paired': len(first_requests),
            'identical': sum(row['identical'] for row in first_requests), 'rows': first_requests},
        'overlapping_flag_counts': dict(Counter(flag for row in findings for flag in row['flags'])),
        'scope': 'Observed completed failures only. Categories overlap; no SQL changes or score recovery performed.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = analyze(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'failed_records': len(result['findings']), 'flags': result['overlapping_flag_counts'], 'model_calls': 0}))
