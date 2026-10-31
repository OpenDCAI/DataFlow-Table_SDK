"""Count observed saved-output changes without reading expected answers."""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope
from tableflow.extraction.core.aggregate_population import cross_metric_filter_plan
from run_portfolio_selection import read, write


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepared', type=Path, required=True)
    parser.add_argument('--paid', type=Path, required=True)
    parser.add_argument('--rebuild', type=Path, required=True)
    args = parser.parse_args()
    prepared, paid, rebuilt = (value.resolve() for value in (args.prepared, args.paid, args.rebuild))
    if any(not path.is_relative_to(ROOT / 'runs') for path in (prepared, paid, rebuilt)):
        raise SystemExit('Only owned run artifacts are supported.')
    output = paid / 'observed_output_changes.json'
    if output.exists():
        raise SystemExit('No overwrite of existing diagnostic.')
    manifest = read(prepared / 'manifest.json')
    payload = read(prepared / 'frozen/classification_request.json')
    public = __import__('json').loads(payload['messages'][1]['content'])
    plan = cross_metric_filter_plan(public['original_sql'])
    scope = list(traverse_scope(sqlglot.parse_one(public['original_sql'], read='duckdb')))[plan['aggregate_scope_index']]
    metrics = [projection.alias for projection in scope.expression.selects if projection.find(exp.Avg) and projection.alias]
    if len(set(metrics)) != len(metrics) or len(metrics) < 2:
        raise ValueError('Observed aggregate aliases are not unambiguous.')
    name = Path(manifest['model_path']).stem
    quote = lambda text: '"' + text.replace('"', '""') + '"'
    with duckdb.connect(config={'threads': '1', 'memory_limit': '256MB'}) as db:
        locations = {}
        for route in ('baseline', 'candidate'):
            source, = (rebuilt / route).glob('*.duckdb')
            if not source.resolve().is_relative_to(rebuilt):
                raise ValueError('Database source escaped owner.')
            db.execute("ATTACH '" + str(source).replace("'", "''") + "' AS " + route + ' (READ_ONLY)')
            tables = db.execute('SELECT table_schema, table_name FROM information_schema.tables '
                                'WHERE table_catalog=? AND table_name=?', [route, name]).fetchall()
            if len(tables) != 1:
                raise ValueError('Ambiguous target output identity.')
            locations[route] = route + '.' + '.'.join(map(quote, tables[0]))
        columns = [row[0] for row in db.execute('SELECT * FROM ' + locations['baseline'] + ' LIMIT 0').description]
        if any(metric not in columns for metric in metrics):
            raise ValueError('Output metric alias missing.')
        keys = [column for column in columns if column not in metrics]
        if not keys:
            raise ValueError('No observed group identity.')
        rows = {}
        for route, relation in locations.items():
            duplicates = db.execute('SELECT COUNT(*) FROM (SELECT 1 FROM ' + relation + ' GROUP BY '
                                    + ','.join(map(quote, keys)) + ' HAVING COUNT(*)>1) groups').fetchone()[0]
            if duplicates:
                raise ValueError('Nonunique output identities; do not inflate a comparison join.')
            rows[route] = db.execute('SELECT COUNT(*) FROM ' + relation).fetchone()[0]
        predicate = ' AND '.join('b.' + quote(key) + ' IS NOT DISTINCT FROM c.' + quote(key) for key in keys)
        changed = {}
        for metric in metrics:
            changed[metric] = db.execute('SELECT COUNT(*) FROM ' + locations['baseline'] + ' b JOIN '
                + locations['candidate'] + ' c ON ' + predicate + ' WHERE b.' + quote(metric)
                + ' IS DISTINCT FROM c.' + quote(metric)).fetchone()[0]
        nulls = {route: {metric: db.execute('SELECT COUNT(*) FROM ' + relation + ' WHERE ' + quote(metric)
                    + ' IS NULL').fetchone()[0] for metric in metrics} for route, relation in locations.items()}
    write(output, {'model_calls_for_summary': 0, 'official_scores_modified': False,
        'groups': rows, 'changed_common_group_values': changed, 'observed_null_groups': nulls,
        'whole_task_rescued': False, 'scope': 'Observed output changes only. No expected answer read. '
            'Candidate DBT not_null tests failed; this is NOT a successful formal task or a new cohort score.'})
    print(output.read_text(encoding='utf-8'))


if __name__ == '__main__':
    main()
