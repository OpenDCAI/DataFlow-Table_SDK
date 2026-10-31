"""Post-hoc diagnostics only; never score, select candidates, or call a model."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import duckdb
import yaml


ROOT = Path(__file__).resolve().parents[2]


def identifier(value):
    return '"' + value.replace('"', '""') + '"'


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def public_model_inventory(workspace):
    ignored = {'target', 'logs', '.git', 'dbt_packages', '__pycache__'}
    files = [path for path in workspace.rglob('*') if path.is_file()
             and not ignored.intersection(path.relative_to(workspace).parts)]
    implementations = {path.stem for path in files if path.suffix.lower() in {'.sql', '.py'}
                       and 'models' in path.relative_to(workspace).parts}
    rows, errors = [], []
    for path in sorted(files):
        if path.suffix.lower() not in {'.yaml', '.yml'}:
            continue
        try:
            body = yaml.safe_load(path.read_text(encoding='utf-8'))
        except yaml.YAMLError:
            errors.append(path.relative_to(workspace).as_posix())
            continue
        if not isinstance(body, dict) or not isinstance(body.get('models'), list):
            continue
        source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        for model in body['models']:
            if not isinstance(model, dict) or not isinstance(model.get('name'), str):
                continue
            config = model.get('config') if isinstance(model.get('config'), dict) else {}
            rows.append({'name': model['name'], 'path': path.relative_to(workspace).as_posix(),
                'source_sha256': source_hash,
                'description': str(model.get('description') or '')[:800],
                'has_implementation_in_starting_project': model['name'] in implementations,
                'declared_disabled': config.get('enabled') is False,
                'scope': 'Public declaration only, not an inferred mandatory output.'})
    return {'models': rows, 'unparsed_yaml_files': errors}


def table_diagnostics(connection, table, indices, maximum_rows, candidate_connection=None):
    # Separate original catalogs preserve persisted views with catalog-qualified refs.
    candidate_db = candidate_connection if candidate_connection is not None else connection
    reference = ('main.' if candidate_connection is not None else 'reference.main.') + identifier(table)
    candidate = ('main.' if candidate_connection is not None else 'candidate.main.') + identifier(table)
    reference_columns = [row[0] for row in connection.execute('SELECT * FROM ' + reference + ' LIMIT 0').description]
    expected_rows = connection.execute('SELECT count(*) FROM ' + reference).fetchone()[0]
    result = {'table': table, 'expected_rows': expected_rows, 'columns': []}
    try:
        candidate_columns = [row[0] for row in candidate_db.execute('SELECT * FROM ' + candidate + ' LIMIT 0').description]
    except duckdb.CatalogException:
        return {**result, 'category': 'missing_output_table'}
    actual_rows = candidate_db.execute('SELECT count(*) FROM ' + candidate).fetchone()[0]
    required = [reference_columns[index] for index in indices or range(len(reference_columns))]
    result.update(actual_rows=actual_rows, missing_named_columns=[name for name in required if name not in candidate_columns])
    if actual_rows != expected_rows:
        return {**result, 'category': 'row_count_mismatch'}
    if actual_rows > maximum_rows:
        return {**result, 'category': 'equal_count_deep_check_skipped', 'maximum_rows': maximum_rows}
    for column in required:
        if column not in candidate_columns:
            continue
        expression = 'CAST(' + identifier(column) + ' AS VARCHAR)'
        gold_values = 'SELECT ' + expression + ' AS value FROM ' + reference
        candidate_values = 'SELECT ' + expression + ' AS value FROM ' + candidate
        # Exact string bags localize errors; they are NOT the official tolerance matcher.
        if candidate_connection is None:
            different = connection.execute('SELECT EXISTS(SELECT * FROM ((' + gold_values +
                ') EXCEPT ALL (' + candidate_values + ')) AS differences)').fetchone()[0]
        else:
            different = Counter(connection.execute(gold_values).fetchall()) != Counter(
                candidate_db.execute(candidate_values).fetchall())
        result['columns'].append({'column': column, 'exact_string_bag_equal': not different})
    if result['missing_named_columns']:
        category = 'named_output_schema_difference'
    elif any(not column['exact_string_bag_equal'] for column in result['columns']):
        category = 'equal_count_value_difference'
    else:
        category = 'no_exact_named_column_difference_found'
    return {**result, 'category': category}


def diagnose(output, benchmark, maximum_rows=200000):
    manifest = json.loads((output / 'experiment_manifest.json').read_text(encoding='utf-8'))
    gold = {row['instance_id']: row for row in map(json.loads,
        (benchmark / 'evaluation_suite/gold/spider2_eval.jsonl').read_text(encoding='utf-8').splitlines())}
    pilot = 'task_ids' not in manifest
    allowed = set(manifest['pilot_tasks'] if pilot else manifest['task_ids'])
    queue = output / ('pilot' if pilot else 'cohort')
    rows = []
    for path in sorted(queue.glob('*/trial/summary.json')):
        summary = json.loads(path.read_text(encoding='utf-8'))
        task = summary['task_id']
        if task not in allowed:
            raise ValueError('Undeclared task in fixed measurement: ' + task)
        record, score = summary['record'], summary['score']
        calls = record.get('metadata', {}).get('extraction_module_calls') or []
        row = {'task_id': task, 'profile': summary.get('profile', 'enhanced'),
            'official_correct': score['correct'], 'submitted': score['submitted'],
            'requests': summary['request_budget']['used'], 'module_calls': len(calls),
            'failed_module_calls': sum(call.get('success') is False for call in calls),
            'candidate_outcomes': dict(Counter(event.get('outcome', 'unknown') for call in calls
                for event in call.get('candidate_selection_history') or [])),
            'error_class': record.get('error_class'), 'tables': [], 'summary': str(path)}
        score_errors = [item['error'] for item in score['rows'] if item.get('error')]
        if record.get('error_class') == 'infra_failure' or score_errors:
            row.update(category='unscored_infrastructure_or_scorer', score_errors=score_errors)
        elif score['correct']:
            row['category'] = 'official_correct'
        elif not score['submitted']:
            row['category'] = 'unsubmitted_at_step_limit' if row['requests'] >= 20 else 'unsubmitted_before_step_limit'
        else:
            submission = path.parent / 'submission'
            metadata = [json.loads(line) for line in (submission / 'results_metadata.jsonl').read_text(encoding='utf-8').splitlines()]
            candidates = [item for item in metadata if item['instance_id'] == task]
            if len(candidates) != 1:
                raise ValueError('Ambiguous submitted artifact: ' + task)
            candidate = (submission / task / candidates[0]['answer_or_path']).resolve()
            if not candidate.is_relative_to(submission.resolve()):
                raise ValueError('Submitted artifact escapes submission: ' + task)
            evaluations = gold[task]['evaluation']
            with duckdb.connect(str(candidate), read_only=True,
                                config={'threads': '1', 'memory_limit': '256MB'}) as connection:
                inventory = public_model_inventory(benchmark / 'examples' / task)
                present = {item[0] for item in connection.execute(
                    'SELECT table_name FROM information_schema.tables WHERE table_catalog=current_database()').fetchall()}
                row['missing_publicly_declared_models'] = [item for item in inventory['models']
                    if item['name'] not in present and not item['declared_disabled']]
                row['unparsed_public_yaml_files'] = inventory['unparsed_yaml_files']
                for evaluation in evaluations if isinstance(evaluations, list) else [evaluations]:
                    parameters = evaluation['parameters']
                    reference = (benchmark / 'evaluation_suite/gold' / task / parameters['gold']).resolve()
                    if not reference.is_relative_to((benchmark / 'evaluation_suite/gold').resolve()):
                        raise ValueError('Gold path escapes reference directory: ' + task)
                    with duckdb.connect(str(reference), read_only=True,
                                        config={'threads': '1', 'memory_limit': '256MB'}) as reference_db:
                        tables = parameters.get('condition_tabs') or [item[0] for item in
                            reference_db.execute('SHOW TABLES').fetchall()]
                        columns = parameters.get('condition_cols') or [[] for _ in tables]
                        if len(tables) != len(columns):
                            raise ValueError('Ambiguous official table/column mapping: ' + task)
                        for table, indices in zip(tables, columns):
                            try:
                                detail = table_diagnostics(reference_db, table, indices, maximum_rows, connection)
                            except duckdb.Error as exc:
                                detail = {'table': table, 'category': 'diagnostic_error',
                                          'error_type': type(exc).__name__, 'error': str(exc)[:600]}
                            row['tables'].append(detail)
            row['category'] = 'submitted_official_mismatch'
        rows.append(row)
    if len({(row['task_id'], row['profile']) for row in rows}) != len(rows):
        raise ValueError('Duplicate task summaries; refusing best-of aggregation.')
    return {'checked_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
        'scope': 'Post-hoc only. No feedback to model. Official scores are read, never replaced.',
        'column_comparison': 'Same-name exact string multisets, not tolerance/column-permutation scoring. '
                             'A difference localizes a hypothesis, not a causal diagnosis.',
        'experiment_scope': 'pilot' if pilot else 'fixed_cohort',
        'fixed_denominator_per_profile': len(allowed), 'completed_summaries': len(rows),
        'categories': dict(Counter(row['category'] for row in rows)),
        'table_patterns': dict(Counter(table['category'] for row in rows for table in row['tables'])),
        'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'runs/spider33_20261022/frozen_cohort_r1')
    parser.add_argument('--benchmark', type=Path, default=ROOT / 'external/spider2-upstream/spider2-dbt')
    parser.add_argument('--maximum-rows', type=int, default=200000)
    args = parser.parse_args()
    report = diagnose(args.output.resolve(), args.benchmark.resolve(), args.maximum_rows)
    destination = args.output / 'offline_error_diagnosis.json'
    destination.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('model_calls', 'completed_summaries', 'categories', 'table_patterns')}))


if __name__ == '__main__':
    main()
