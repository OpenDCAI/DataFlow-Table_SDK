"""Inspect saved error/repair evidence without any model or network calls."""

import argparse
import json
from pathlib import Path

import sqlglot
from sqlglot import exp

from eval_file_io import write_json_atomic as write


def read(path, default=None):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def build(root):
    finished = read(root / 'finished.json', [])
    valid = {name: {r['task']: r for r in finished if r['kind'] == 'light' and r['valid']
                   and r['variant'] == name} for name in ('control', 'candidate')}
    common = set(valid['control']) & set(valid['candidate'])
    rows = []
    for variant, outcomes in valid.items():
        for task, row in sorted(outcomes.items()):
            if task not in common:
                continue
            job = Path(row.get('result_root') or root / (variant + '_r1')) / 'jobs' / row['id']
            product = read(job / 'product_result.json', {})
            metrics = product.get('hybrid_metrics') or {}
            if row['correct'] and not metrics.get('escalated'):
                continue
            evidence = product.get('repair_evidence_history') or []
            selected = [r['payload']['source_roles'] for r in evidence
                        if isinstance(r.get('payload'), dict) and r['payload'].get('source_roles')]
            null_outputs = []
            try:
                tree = sqlglot.parse_one(product.get('last_sql') or '', read='duckdb')
                if isinstance(tree, exp.Select):
                    for projection in tree.selects:
                        value = projection.this if isinstance(projection, exp.Alias) else projection
                        while isinstance(value, (exp.Cast, exp.TryCast, exp.Paren)):
                            value = value.this
                        if isinstance(value, exp.Null):
                            null_outputs.append(projection.alias_or_name)
            except sqlglot.errors.SqlglotError:
                pass
            rows.append({'variant': variant, 'task': task, 'correct': row['correct'],
                'score_detail': row.get('score'), 'escalated': metrics.get('escalated'),
                'failure_class': product.get('repair_failure_class'),
                'triggers': metrics.get('escalation_reasons'),
                'evidence_calls': product.get('repair_evidence_calls', 0),
                'submissions': product.get('repair_submission_count', 0),
                'proposals': product.get('repair_proposal_count', 0),
                'selected_source': product.get('repair_selected_source'),
                'final_error': product.get('error'),
                'final_row_count': (product.get('query_result_data') or {}).get('row_count'),
                'literal_null_outputs_require_source_review': null_outputs,
                'selected_role_packets': selected, 'artifact_root': str(job)})
    result = {'actual_model_calls': 0, 'common_valid': len(common), 'rows': rows,
              'interpretation': 'Observed routes and checks, not automatic proof of semantic error causes.'}
    write(root / 'case_evidence_readout.json', result)
    for variant in ('control', 'candidate'):
        selected = [r for r in rows if r['variant'] == variant]
        print(json.dumps({'variant': variant,
            'wrong_without_repair': [r['task'] for r in selected if not r['correct'] and not r['escalated']],
            'wrong_after_repair': [r['task'] for r in selected if not r['correct'] and r['escalated']],
            'correct_after_repair': [r['task'] for r in selected if r['correct'] and r['escalated']]}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    build(parser.parse_args().output.resolve())
