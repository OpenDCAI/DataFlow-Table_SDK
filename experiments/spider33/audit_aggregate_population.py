"""Bounded zero-model contribution-loss audit; no gold answers or SQL edits."""

import argparse
import json
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from tableflow.extraction.core.aggregate_population import cross_metric_filter_plan, inspect_aggregate_population
from extraction.spider2_dbt.module_adapter import physical_sql
from run_portfolio_selection import read, write, digest
import duckdb


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cohort, output = args.cohort.resolve(), args.output.resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs') or not cohort.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Fresh owned output required.')
    rows, files = [], {}
    for file in sorted((cohort / 'cohort').glob('*/trial/summary.json')):
        summary = read(file)
        files[str(file)] = digest(file)
        for index, call in enumerate(summary['record']['metadata'].get('extraction_module_calls') or []):
            sql = call.get('last_sql') or ''
            plan = cross_metric_filter_plan(sql)
            if plan:
                rows.append({'task_id': summary['task_id'], 'model_path': call['model_path'],
                             'call_index': index, 'plan': plan, 'trial': str(file.parent), 'sql': sql,
                             'bridge': call['source_bridge']})
    checked = 0
    for row in rows:
        if checked >= 4:
            row['observation'] = {'probe_status': 'budget_exhausted'}
            continue
        trial = Path(row['trial'])
        metadata = trial / 'submission/results_metadata.jsonl'
        candidates = [json.loads(line) for line in metadata.read_text().splitlines() if line.strip()] if metadata.exists() else []
        if len(candidates) != 1 or any('schema' not in source for source in row['bridge']):
            row['observation'] = {'probe_status': 'saved_database_or_binding_unavailable'}
            continue
        folder = trial / 'submission' / row['task_id']
        database = (folder / candidates[0]['answer_or_path']).resolve()
        if not database.is_relative_to(folder.resolve()) or not database.is_file():
            raise ValueError('Invalid candidate database ownership.')
        bindings = {source['alias']: (source['schema'], source['table']) for source in row['bridge']}
        with duckdb.connect(str(database), read_only=True, config={'threads': '1', 'enable_external_access': 'false',
                                                                  'memory_limit': '256MB'}) as db:
            def execute(query):
                timer = threading.Timer(2, db.interrupt)
                timer.daemon = True
                timer.start()
                try:
                    cursor = db.execute(physical_sql(query, bindings))
                    names = [column[0] for column in cursor.description]
                    return {'data': [dict(zip(names, values)) for values in cursor.fetchall()]}
                finally:
                    timer.cancel()
                    timer.join()
            row['observation'] = inspect_aggregate_population(row['sql'], execute_probe=execute, cache={})
            checked += 1
        row['observation']['input_scope'] = 'Final saved database, not certified invocation-time input.'
    write(output, {'model_calls': 0, 'api_cost_usd': 0, 'formal_scores_modified': False,
        'static_candidates': len(rows), 'probes_attempted': checked, 'maximum_probes': 4,
        'source_hashes': files, 'runtime_sha256': digest(Path(__file__)), 'rows': rows})
    print(json.dumps({'static_candidates': len(rows), 'probes_attempted': checked,
        'observations': [{'task': row['task_id'], 'model': row['model_path'], 'report': row.get('observation')} for row in rows]}))


if __name__ == '__main__':
    main()
