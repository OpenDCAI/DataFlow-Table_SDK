"""Audit deterministically compiled caller plans from hash-verified API packets.

No model, source-data execution, scorer, labels or final-answer selection.
Structural differences are observations, NOT automatically errors or fixes.
"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.public_inputs import build_public_input_plan, compile_public_select, _root_variable_values
from tableflow.extraction.core.logical_inputs import _query, inline_logical_inputs
from sqlglot import exp


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def shape(sql):
    tree, sources = _query(sql)
    return {'sources': sorted(sources), 'output_names': tree.named_selects,
            'where': [node.this.sql(dialect='duckdb') for node in tree.find_all(exp.Where)],
            'having': [node.this.sql(dialect='duckdb') for node in tree.find_all(exp.Having)],
            'joins': [node.args.get('side', '') + ' ' + node.args.get('kind', '') for node in tree.find_all(exp.Join)],
            'distinct_nodes': len(list(tree.find_all(exp.Distinct))),
            'group_by': [node.sql(dialect='duckdb') for node in tree.find_all(exp.Group)],
            'windows': [node.sql(dialect='duckdb') for node in tree.find_all(exp.Window)],
            'aggregates': sorted(node.sql(dialect='duckdb') for node in tree.find_all(exp.AggFunc))}


def inspect_call(trial, call):
    capture = call.get('module_request') or {}
    if not capture.get('snapshot_path'):
        return {'status': 'missing_actual_api_packet'}
    path = (trial / 'module-artifacts' / capture['snapshot_path']).resolve()
    if not path.is_relative_to((trial / 'module-artifacts').resolve()):
        raise ValueError('API packet escapes its artifact directory.')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != capture['sha256']:
        raise ValueError('Actual API packet changed.')
    packet = json.loads(raw)
    context = json.loads(packet['semantic_context'])
    proposal = context.get('untrusted_sql_proposal')
    if not isinstance(proposal, str) or not proposal.strip():
        return {'status': 'missing_actual_caller_plan'}
    dependencies = context.get('public_logical_model_context') or {}
    bindings = context.get('source_bindings') or {}
    plan = build_public_input_plan(proposal, bindings, dependencies)
    result = {'model_path': packet['model_path'], 'packet_sha256': capture['sha256'],
              'packet_path': str(path.relative_to(ROOT)), 'status': plan['status'], 'reason': plan['reason'],
              'provided_input_count': len(packet['input_aliases']), 'input_scope': packet['input_scope']}
    if plan['status'] != 'ready':
        return result
    compiled = compile_public_select(proposal, bindings, dependencies.get('public_sources') or [],
                                     relation_variables=_root_variable_values(dependencies))
    expanded = inline_logical_inputs(compiled, plan['definitions'])
    _, sources = _query(expanded)
    unknown = set(sources) - {str(name).casefold() for name in packet['input_aliases']}
    if unknown:
        return {**result, 'status': 'unknown_exposed_inputs', 'unknown_inputs': sorted(unknown)}
    before = shape(compiled)
    after = shape(call['last_sql']) if call.get('last_sql') else None
    result.update(status='compiled', compiled_sql=expanded, compiled_sql_sha256=hashlib.sha256(expanded.encode()).hexdigest(),
                  before=before, after=after,
                  changed_components=[key for key in before if after is not None and before[key] != after[key]],
                  output_contract=packet.get('required_columns') or [],
                  output_contract_has_star='*' in before['output_names'])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output, cohort = args.output.resolve(), args.cohort.resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs') or not cohort.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Fresh owned output and an existing owned cohort required.')
    rows, elapsed = [], []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids network')):
        for file in sorted((cohort / 'cohort').glob('*/trial/summary.json')):
            summary = read(file)
            # Only module boundary observations; no score label is read.
            for index, call in enumerate(summary['record']['metadata'].get('extraction_module_calls') or []):
                started = time.perf_counter()
                try:
                    row = inspect_call(file.parent, call)
                except (ValueError, KeyError, TypeError) as exc:
                    row = {'status': 'unsupported', 'reason': str(exc)[:300]}
                elapsed.append((time.perf_counter()-started)*1000)
                rows.append({'task_id': summary['task_id'], 'call_index': index, **row})
    compiled = [row for row in rows if row['status'] == 'compiled']
    report = {'model_calls': 0, 'api_cost_usd': 0, 'source_data_queries': 0,
        'gold_or_score_labels_used': False, 'official_scores_modified': False,
        'quality_improvement_verified': False,
        'statuses': dict(Counter(row['status'] for row in rows)),
        'compiled_calls': len(compiled), 'compiled_tasks': len({row['task_id'] for row in compiled}),
        'changed_components': dict(Counter(key for row in compiled for key in row['changed_components'])),
        'mean_audit_ms': statistics.mean(elapsed) if elapsed else None,
        'max_audit_ms': max(elapsed, default=None), 'rows': rows,
        'scope': 'Exact recorded caller-plan compilation only. Different filters/joins can be legitimate repairs; '
                 'compilation is not proof of business correctness or a new benchmark score.'}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))


if __name__ == '__main__':
    main()
