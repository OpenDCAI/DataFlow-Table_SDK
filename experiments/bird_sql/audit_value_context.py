"""Measure public sample-value context coverage without executing an agent."""

import argparse
import json
from pathlib import Path
import sqlite3
import time

import pandas as pd

from extraction.bird_sql.data import database_paths, datasource_specs, load_cases, public_question
from value_context import build_value_context


def audit(root):
    plan = json.loads((root / 'plan.json').read_text())
    cases = {row['question_id']: row for row in load_cases(plan['data_root'])}
    paths = database_paths(plan['data_root'])
    samples = {}
    for name, path in paths.items():
        with sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True) as db:
            samples[name] = {spec['name']: pd.read_sql_query('SELECT * FROM "'
                + spec['name'].replace('"', '""') + '" LIMIT 128', db) for spec in datasource_specs(path)}
    rows = []
    for identity in plan['question_ids']:
        case = cases[identity]
        started = time.perf_counter()
        context = build_value_context(public_question(case), samples[case['db_id']])
        seconds = time.perf_counter() - started
        rows.append({'question_id': identity, 'db_id': case['db_id'], 'context': context,
                     'characters': len(json.dumps(context, ensure_ascii=False)), 'seconds': seconds})
    return {'model_calls': 0, 'tasks': len(rows), 'tasks_with_matches': sum(bool(row['context']['values']) for row in rows),
            'maximum_characters_observed': max(row['characters'] for row in rows),
            'total_ranking_seconds': sum(row['seconds'] for row in rows), 'rows': rows,
            'scope': 'First 128 original source rows only; no reference answers or generated candidates used. Coverage is not accuracy.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = audit(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: result[key] for key in ('model_calls', 'tasks', 'tasks_with_matches',
                    'maximum_characters_observed', 'total_ranking_seconds')}))
