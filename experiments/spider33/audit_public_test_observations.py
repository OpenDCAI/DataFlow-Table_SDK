"""Observe captured public DBT tests on saved outputs; never alter an answer.

No model/scorer/gold calls. Conditional/custom tests are explicitly skipped.
These observations do not resolve inherited DBT config or certify correctness.
"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
import duckdb


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding='utf-8')


def declared_checks(contract):
    checks, skipped = [], []

    def parse(owner, column=None):
        if 'tests' in owner and 'data_tests' in owner:
            skipped.append({'reason': 'conflicting_test_keys', 'column': column})
            return
        tests = owner.get('data_tests', owner.get('tests', []))
        if not isinstance(tests, list):
            skipped.append({'reason': 'malformed_test_list', 'column': column})
            return
        for test in tests:
            if isinstance(test, str):
                name, options = test, {}
            elif isinstance(test, dict) and len(test) == 1:
                name, options = next(iter(test.items()))
                options = options or {}
            else:
                skipped.append({'reason': 'malformed_test', 'column': column})
                continue
            if not isinstance(options, dict):
                skipped.append({'name': name, 'reason': 'malformed_options'})
                continue
            config = options.get('config') or {}
            if config or set(options) - {'arguments', 'combination_of_columns', 'quote_columns', 'config'}:
                skipped.append({'name': name, 'reason': 'conditional_or_custom_configuration'})
                continue
            args = options.get('arguments', options)
            if not isinstance(args, dict):
                skipped.append({'name': name, 'reason': 'malformed_arguments'})
                continue
            if column and name in {'unique', 'not_null'} and not set(args) - {'config'}:
                checks.append({'kind': name, 'columns': [column], 'null_semantics': 'exclude_null' if name == 'unique' else 'count_null'})
            elif name == 'dbt_utils.unique_combination_of_columns' and not column:
                columns = args.get('combination_of_columns')
                if (isinstance(columns, list) and columns and all(isinstance(c, str) and c for c in columns)
                        and len(set(columns)) == len(columns)
                        and not set(args) - {'combination_of_columns', 'quote_columns', 'config'}):
                    checks.append({'kind': 'unique_combination', 'columns': columns, 'null_semantics': 'group_null'})
                else:
                    skipped.append({'name': name, 'reason': 'unsupported_key_arguments'})
            else:
                skipped.append({'name': name, 'reason': 'unsupported_test'})

    if not isinstance(contract, dict):
        return [], [{'reason': 'missing_contract'}]
    parse(contract)
    for column in contract.get('columns') or []:
        if isinstance(column, dict) and isinstance(column.get('name'), str) and column['name']:
            parse(column, column['name'])
    # Repeated public declarations are one observed property, not multiple votes.
    unique = {json.dumps(check, sort_keys=True): check for check in checks}
    return list(unique.values()), skipped


def observe(db, schema, table, checks, *, maximum_checks=8, timeout_seconds=2):
    if not 1 <= maximum_checks <= 16 or not 0 < timeout_seconds <= 5:
        raise ValueError('Small explicit observation budgets are required.')
    quote = lambda name: '"' + name.replace('"', '""') + '"'
    source = quote(schema) + '.' + quote(table)
    columns = [row[0] for row in db.execute('SELECT column_name FROM information_schema.columns '
        'WHERE table_catalog=current_database() AND table_schema=? AND table_name=?', [schema, table]).fetchall()]
    names = {}
    for column in columns:
        names.setdefault(column.casefold(), []).append(column)
    observations = []
    for check in checks[:maximum_checks]:
        if any(len(names.get(name.casefold(), [])) != 1 for name in check['columns']):
            observations.append({**check, 'status': 'missing_or_ambiguous_columns'})
            continue
        selected = [quote(names[name.casefold()][0]) for name in check['columns']]
        if check['kind'] == 'not_null':
            query = 'SELECT COUNT(*) FROM ' + source + ' WHERE ' + selected[0] + ' IS NULL'
        else:
            where = ' WHERE ' + selected[0] + ' IS NOT NULL' if check['kind'] == 'unique' else ''
            query = ('SELECT COALESCE(SUM(n),0) FROM (SELECT COUNT(*) AS n FROM ' + source + where
                     + ' GROUP BY ' + ','.join(selected) + ' HAVING COUNT(*)>1) duplicates')
        timer = threading.Timer(timeout_seconds, db.interrupt)
        timer.daemon = True
        timer.start()
        try:
            count = int(db.execute(query).fetchone()[0])
            observations.append({**check, 'status': 'violated' if count else 'passed', 'violating_rows': count})
        except duckdb.Error as exc:
            observations.append({**check, 'status': 'unverified', 'error_type': type(exc).__name__})
        finally:
            timer.cancel()
            timer.join()
    return {'checks': observations, 'unobserved_checks': max(0, len(checks) - maximum_checks)}


def inspect_trial(trial):
    summary = read(trial / 'summary.json')
    calls = summary['record']['metadata'].get('extraction_module_calls') or []
    by_model = {call['model_path'].replace('\\', '/'): call for call in calls}
    metadata = trial / 'submission/results_metadata.jsonl'
    if not metadata.is_file():
        return {'task_id': summary['task_id'], 'status': 'unsubmitted'}
    rows = [json.loads(line) for line in metadata.read_text(encoding='utf-8').splitlines() if line.strip()]
    if len(rows) != 1:
        return {'task_id': summary['task_id'], 'status': 'ambiguous_submission'}
    folder = trial / 'submission' / summary['task_id']
    database = (folder / rows[0]['answer_or_path']).resolve()
    if not database.is_relative_to(folder.resolve()) or not database.is_file():
        raise ValueError('Invalid saved candidate path.')
    modeled = []
    with duckdb.connect(str(database), read_only=True, config={'threads': '1', 'enable_external_access': 'false',
                                                             'memory_limit': '256MB'}) as db:
        tables = db.execute('SELECT DISTINCT table_schema, table_name FROM information_schema.columns '
                            'WHERE table_catalog=current_database()').fetchall()
        for path, call in by_model.items():
            capture = call.get('module_request') or {}
            if not capture.get('snapshot_path'):
                modeled.append({'model_path': path, 'status': 'missing_captured_contract'})
                continue
            root = trial / 'module-artifacts'
            packet = (root / capture['snapshot_path']).resolve()
            if not packet.is_relative_to(root.resolve()) or digest(packet) != capture['sha256']:
                raise ValueError('Captured contract packet changed.')
            contract = json.loads(read(packet)['semantic_context']).get('public_model_contract')
            checks, skipped = declared_checks(contract)
            matches = [(schema, name) for schema, name in tables if name.casefold() == Path(path).stem.casefold()]
            if len(matches) != 1:
                modeled.append({'model_path': path, 'status': 'missing_or_ambiguous_output', 'declared_checks': len(checks)})
                continue
            result = observe(db, *matches[0], checks)
            modeled.append({'model_path': path, 'status': 'observed', 'contract_packet_sha256': capture['sha256'],
                'contract_sha256': hashlib.sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest(),
                'skipped_declarations': skipped, **result})
    # Outcome labels are joined only after deriving all observations above.
    score_rows = summary['score'].get('rows') or []
    return {'task_id': summary['task_id'], 'status': 'observed', 'models': modeled,
            'official_correct': score_rows[0]['score'] if len(score_rows) == 1 else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cohort, output = args.cohort.resolve(), args.output.resolve()
    if not cohort.is_relative_to(ROOT / 'runs') or not output.is_relative_to(ROOT / 'runs') or output.exists():
        raise SystemExit('Existing owned cohort and fresh owned output required.')
    trials = sorted((cohort / 'cohort').glob('*/trial/summary.json'))
    output.mkdir(parents=True)
    write(output / 'manifest.json', {'model_calls': 0, 'api_cost_usd': 0, 'formal_scores_modified': False,
        'trial_inputs': {str(file.relative_to(ROOT)): digest(file) for file in trials}, 'script_sha256': digest(Path(__file__)),
        'scope': 'Captured public declarations only; no expected answers or automatic enforcement.'})
    rows = []
    started = time.perf_counter()
    for file in trials:
        try:
            row = inspect_trial(file.parent)
        except Exception as exc:
            row = {'task_id': file.parent.parent.name, 'status': 'unverified', 'error_type': type(exc).__name__}
        rows.append(row)
        write(output / (row['task_id'] + '.json'), row)
        print(json.dumps({'task': row['task_id'], 'status': row['status']}), flush=True)
    counts = Counter()
    for row in rows:
        checks = [check for model in row.get('models', []) for check in model.get('checks', [])]
        if any(check['status'] == 'violated' for check in checks):
            counts['correct_with_violations' if row.get('official_correct') else 'incorrect_with_violations'] += 1
        if checks:
            counts['correct_with_checks' if row.get('official_correct') else 'incorrect_with_checks'] += 1
    write(output / 'report.json', {'model_calls': 0, 'api_cost_usd': 0, 'elapsed_seconds': time.perf_counter()-started,
        'formal_scores_modified': False, 'checks_auto_enforced': False, 'counts': dict(counts), 'rows': rows})
    print(json.dumps({'counts': dict(counts), 'model_calls': 0}), flush=True)


if __name__ == '__main__':
    main()
