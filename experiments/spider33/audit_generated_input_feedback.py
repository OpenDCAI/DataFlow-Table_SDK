"""Read-only audit of saved SQL reading its own newly materialized target.

Only exact model-stem/table-name matches are classified. Aliased targets and
uncaptured SQL remain unknown; this is not a full DBT dependency graph.
"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


def references(sql):
    tree = sqlglot.parse_one(sql, read='duckdb')
    result = set()
    for scope in traverse_scope(tree):
        for _, source in scope.selected_sources.values():
            if isinstance(source, exp.Table):
                result.add((source.db.casefold(), source.name.casefold()))
    return result


def inspect_calls(calls, initial_bridge):
    initial = {(row['schema'].casefold(), row['table'].casefold())
               for row in initial_bridge if row.get('schema') and row.get('table')}
    rows = []
    for index, call in enumerate(calls):
        sql = call.get('last_sql')
        if not sql or call.get('status') != 'completed':
            rows.append({'call_index': index, 'status': 'uncaptured_or_incomplete_sql'})
            continue
        stem = Path(call['model_path'].replace('\\', '/')).stem.casefold()
        try:
            used = references(sql)
        except (ValueError, sqlglot.errors.SqlglotError) as error:
            rows.append({'call_index': index, 'status': 'unparsed_sql', 'error_type': type(error).__name__})
            continue
        matched = []
        for item in call.get('source_bridge') or []:
            if (item.get('table', '').casefold() != stem or not item.get('schema')
                    or not item.get('alias')):
                continue
            physical = (item['schema'].casefold(), item['table'].casefold())
            alias = item['alias'].casefold()
            # last_sql is normally pre-rebinding, but accept a known physical
            # binding too. CTE shadows are already excluded by scope analysis.
            if ('', alias) not in used and ('main', alias) not in used and physical not in used:
                continue
            matched.append({'relation': list(physical), 'alias': item['alias'],
                'kind': 'preexisting_target_reference' if physical in initial else 'generated_target_self_reference'})
        rows.append({'call_index': index, 'model_path': call['model_path'],
            'status': 'observed', 'matches': matched,
            'sql_sha256': hashlib.sha256(sql.encode('utf-8')).hexdigest()})
    return rows


def build(queue):
    tasks, evidence = [], {}
    for path in sorted(queue.glob('*/trial/summary.json')):
        gate = path.parents[1] / 'preflight/preflight.json'
        summary = json.loads(path.read_text(encoding='utf-8'))
        preflight = json.loads(gate.read_text(encoding='utf-8'))
        evidence[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        evidence[str(gate)] = hashlib.sha256(gate.read_bytes()).hexdigest()
        calls = summary['record'].get('metadata', {}).get('extraction_module_calls') or []
        rows = inspect_calls(calls, preflight.get('data_bridge') or [])
        tasks.append({'task_id': summary['task_id'], 'calls': rows,
            'observed_generated_self_reference': any(match['kind'] == 'generated_target_self_reference'
                for row in rows for match in row.get('matches', []))})
    counts = Counter(match['kind'] for task in tasks for row in task['calls'] for match in row.get('matches', []))
    return {'kind': 'posthoc_readonly_input_feedback_audit', 'model_calls': 0, 'api_cost_usd': 0,
        'tasks': len(tasks), 'relation_observations': dict(counts),
        'tasks_with_generated_self_reference': [task['task_id'] for task in tasks if task['observed_generated_self_reference']],
        'scope': 'Exact model-stem/table identity only. No aliases, custom schemas or full dependency graph inferred. '
                 'Self-read is a risk observation, not proof of wrong output or authority to remove provided inputs.',
        'source_hashes': evidence, 'rows': tasks}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2] / 'runs'
    destination = args.output.resolve()
    if destination.exists() or not destination.is_relative_to(root):
        raise SystemExit('A fresh owned audit output is required.')
    report = build(args.queue)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key not in {'rows', 'source_hashes'}}))
