"""Offline binding checks for saved native candidates against public starting data."""

import argparse
import json
from pathlib import Path
import sys

import duckdb


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def main():
    from tableflow.extraction.core.model_output import json_object
    from extraction.spider2_dbt.module_adapter import model_contract, physical_sql
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    args = parser.parse_args()
    rows = []
    for summary_path in args.run.glob('pilot/*/trial/summary.json'):
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        workspace = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / summary['task_id']
        dbfile = next(workspace.glob('*.duckdb'))
        calls = summary['record']['metadata'].get('extraction_module_calls') or []
        generations = []
        for file in summary_path.parent.glob('completion-samples/*.jsonl'):
            for line in file.read_text(encoding='utf-8').splitlines():
                try:
                    body = json_object(json.loads(line)['content'])
                except ValueError:
                    continue
                if body.get('sql') and not body.get('decision'):
                    generations.append(body)
        with duckdb.connect(str(dbfile), read_only=True, config={'threads': '1'}) as db:
            for call, generation in zip(calls, generations):
                bindings = {r['alias']: (r['schema'], r['table']) for r in call['source_bridge'] if 'schema' in r}
                contract = model_contract(workspace, workspace / call['model_path'].replace('\\', '/'))
                required = [r['name'] for r in contract.get('columns') or [] if r.get('name')]
                for candidate in ('sql', 'alternative_sql'):
                    if not generation.get(candidate):
                        continue
                    row = {'task': summary['task_id'], 'profile': summary['profile'],
                           'model_path': call['model_path'], 'candidate': candidate,
                           'scope': 'Starting DB binding only; a later materialized relation may not exist here.'}
                    try:
                        sql = physical_sql(generation[candidate], bindings)
                        columns = [r[0] for r in db.execute('SELECT * FROM (' + sql + ') LIMIT 0').description]
                        row.update(compiles=True, missing_required=[c for c in required if c.lower() not in {s.lower() for s in columns}])
                    except Exception as exc:
                        row.update(compiles=False, error_type=type(exc).__name__, error=str(exc)[:1200])
                    rows.append(row)
    output = args.run / 'compile_diagnosis.json'
    output.write_text(json.dumps({'model_calls': 0, 'rows': rows}, indent=2), encoding='utf-8')
    print(json.dumps({'model_calls': 0, 'candidates_checked': len(rows),
        'binding_failures': sum(not r['compiles'] for r in rows),
        'output_contract_failures': sum(bool(r.get('missing_required')) for r in rows)}))


if __name__ == '__main__':
    main()
