"""First-call join observations on hash-verified original inputs, no model/gold."""

import argparse
import json
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]

import duckdb
from tableflow.extraction.core.join_fanout import join_fanout_plan, inspect_join_fanout
from extraction.spider2_dbt.module_adapter import physical_sql
from run_portfolio_selection import read, write, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cohort, output = args.cohort.resolve(), args.output.resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs') or not cohort.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Fresh owned output required.')
    jobs, skipped = [], []
    for file in sorted((cohort / 'cohort').glob('*/trial/summary.json')):
        summary = read(file)
        metadata = summary['record']['metadata']
        calls = metadata.get('extraction_module_calls') or []
        if not calls:
            continue
        call = calls[0]
        sql = call.get('last_sql') or ''
        plan = join_fanout_plan(sql)
        if plan['status'] != 'planned':
            skipped.append({'task_id': summary['task_id'], 'reason': plan['reason']})
            continue
        for action in metadata.get('actions') or []:
            if action.get('action') == 'write_file' and str(action['arguments'].get('path', '')).endswith('.sql'):
                break
            if action.get('action') == 'run_dbt':
                skipped.append({'task_id': summary['task_id'], 'reason': 'pre_module_dbt_not_reconstructed'})
                plan = None
                break
        if plan is None or any('schema' not in row for row in call['source_bridge']):
            continue
        public = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / summary['task_id']
        databases = list(public.glob('*.duckdb'))
        if len(databases) != 1:
            continue
        database = databases[0]
        expected = read(file.parent / 'trial_config.json')['public_input_hashes'][database.name]
        if digest(database) != expected:
            raise ValueError('Initial source changed.')
        jobs.append({'task_id': summary['task_id'], 'model_path': call['model_path'],
            'sql': sql, 'plan': plan, 'bindings': {row['alias']: (row['schema'], row['table']) for row in call['source_bridge']},
            'source': str(database), 'source_sha256': expected, 'trial': str(file.parent),
            'summary_sha256': digest(file)})
    write(output / 'manifest.json', {'tasks': jobs, 'skipped': skipped, 'model_calls': 0, 'api_cost_usd': 0,
        'selection': 'All supported first captured SQL calls; no labels used.', 'maximum_queries_per_task': 1,
        'timeout_seconds_per_task': 2, 'runtime_sha256': digest(Path(__file__))})
    rows = []
    for job in jobs:
        with duckdb.connect(job['source'], read_only=True,
                config={'threads': '1', 'enable_external_access': 'false', 'memory_limit': '256MB'}) as db:
            def execute(query):
                timer = threading.Timer(2, db.interrupt)
                timer.start()
                try:
                    cursor = db.execute(physical_sql(query, job['bindings']))
                    return {'data': [dict(zip([column[0] for column in cursor.description], row)) for row in cursor.fetchall()]}
                finally:
                    timer.cancel()
                    timer.join()
            observed = inspect_join_fanout(job['sql'], execute_probe=execute, cache={})
        if digest(Path(job['source'])) != job['source_sha256']:
            raise ValueError('Read-only source changed during probe.')
        row = {'task_id': job['task_id'], 'model_path': job['model_path'], 'observation': observed}
        rows.append(row)
        write(output / (job['task_id'] + '.json'), row)
        print(json.dumps({'task': job['task_id'], 'status': observed['status'],
            'multiplying_edges': [edge for edge in observed['edges'] if edge['counts']['multiplied_left_rows']]}), flush=True)
    write(output / 'report.json', {'rows': rows, 'model_calls': 0, 'api_cost_usd': 0, 'skipped': skipped,
        'observed_tasks': sum(row['observation']['status'] == 'observed' for row in rows),
        'tasks_with_multiplication': sum(bool(row['observation']['warnings']) for row in rows),
        'scope': 'Relationship-risk observations, not task error labels or SQL rewrites.', 'formal_results_modified': False})


if __name__ == '__main__':
    main()
