"""Read-only error decomposition; gold diagnostics never enter agent workspaces."""

import argparse
import ast
from collections import Counter
import json
from pathlib import Path

import duckdb
import pandas as pd


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def audit(root, previous, tasks):
    report = json.loads(previous.read_text(encoding='utf-8'))
    gold = {r['instance_id']: r for r in map(json.loads,
        (root / 'evaluation_suite/gold/spider2_eval.jsonl').read_text(encoding='utf-8').splitlines())}
    rows = []
    for row in report['rows']:
        if row['profile'] != 'enhanced' or row['task_id'] not in tasks:
            continue
        trial, task = Path(row['trial_directory']), row['task_id']
        summary = json.loads((trial / 'summary.json').read_text(encoding='utf-8'))
        item = {'task_id': task, 'official_correct': row['success'],
                'submitted': row['submission_count'], 'model_requests': row['model_requests'],
                'tables': [], 'diagnostic_scope': 'Offline only, not a replacement score or selection oracle.'}
        if not row['submission_count']:
            item['failure'] = summary['record'].get('error')
            rows.append(item)
            continue
        meta = json.loads((trial / 'submission/results_metadata.jsonl').read_text(encoding='utf-8').splitlines()[0])
        candidate = trial / 'submission' / task / meta['answer_or_path']
        evaluations = gold[task]['evaluation']
        for evaluation in evaluations if isinstance(evaluations, list) else [evaluations]:
            parameters = evaluation['parameters']
            reference = root / 'evaluation_suite/gold' / task / parameters['gold']
            with duckdb.connect(str(reference), read_only=True, config={'threads': '1'}) as expected, \
                    duckdb.connect(str(candidate), read_only=True, config={'threads': '1'}) as actual:
                tables = parameters.get('condition_tabs') or [r[0] for r in expected.execute('SHOW TABLES').fetchall()]
                conditions = parameters.get('condition_cols') or [[] for _ in tables]
                for table, indices in zip(tables, conditions):
                    g = expected.execute('SELECT * FROM ' + quoted(table)).fetchdf()
                    detail = {'table': table, 'expected_rows': len(g)}
                    try:
                        p = actual.execute('SELECT * FROM ' + quoted(table)).fetchdf()
                    except duckdb.Error as exc:
                        detail['failure'] = type(exc).__name__
                        item['tables'].append(detail)
                        continue
                    detail.update(actual_rows=len(p), actual_columns=list(p.columns), columns=[])
                    for column in indices or range(len(g.columns)):
                        series = g.iloc[:, column]
                        # Diagnostic, not official comparison: equal string multisets at equal row count.
                        matches = [str(name) for name in p if len(p) == len(g) and
                            Counter(series.map(lambda x: '<null>' if pd.isna(x) else str(x))) ==
                            Counter(p[name].map(lambda x: '<null>' if pd.isna(x) else str(x)))]
                        detail['columns'].append({'expected_column': str(g.columns[column]),
                            'exact_multiset_matches': matches,
                            'actual_nulls_if_named': int(p[g.columns[column]].isna().sum())
                                if g.columns[column] in p else None})
                    item['tables'].append(detail)
        rows.append(item)
    return {'model_calls': 0, 'rows': rows}


def candidate_equivalence(repo):
    from tableflow.extraction.tools import core_tools
    path = repo / 'runs/extraction_goal52_20261019/relational_grain_src/tableflow/extraction/tools/core_tools.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_cross_datasource_join_candidates')
    scope = dict(vars(core_tools))
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), scope)
    old = scope['_cross_datasource_join_candidates']
    frames = {0: ('people', pd.DataFrame({'id': [1, 2, 2, None], 'code': ['E001', 'E002', 'E002', None],
                'other_key': ['US001', 'UK001', 'US002', None], 'label': ['A', 'B', 'C', None]})),
              1: ('visits', pd.DataFrame({'person_id': [1, 1, 2, 4], 'key': ['0001', '0001', '0002', None],
                'name': ['X', 'Y', 'Z', None], 'copied_id': [1, 1, 2, 4]})),
              2: ('empty', pd.DataFrame({'id': [None] * 4, 'constant': ['X'] * 4}))}
    checked = 0
    for limit in (None, 0, 1, 3, 20):
        for counts in (None, {0: 4, 1: 1000, 2: 4}):
            options = {'sample_values': 2, 'candidate_limit': limit, 'source_row_counts': counts}
            assert old(frames, **options) == core_tools._cross_datasource_join_candidates(frames, **options)
            checked += 1
    return {'cases': checked, 'exact_output_equivalence': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--tasks', default='movie_recomm001,provider001,xero001,quickbooks003,asset001,playbook002')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = audit(args.repo / 'external/spider2-upstream/spider2-dbt',
        args.repo / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json', args.tasks.split(','))
    result['join_candidate_optimization'] = candidate_equivalence(args.repo)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps({'tasks_audited': len(result['rows']), 'model_calls': 0,
                     'join_candidate_optimization': result['join_candidate_optimization']}))
