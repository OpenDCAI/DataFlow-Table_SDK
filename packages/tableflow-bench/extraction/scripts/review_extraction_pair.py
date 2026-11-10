"""Attach reviewed cases and run reference-guided local diagnostic probes only."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
from unittest.mock import patch

from audit_extraction_cases import rows
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.native_engine import execute_native_sql
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow_bench.extraction.hdrbench import build_datasource_specs, compare_result, load_case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-dir', type=Path, required=True)
    parser.add_argument('--bench-root', type=Path, required=True)
    args = parser.parse_args()
    reviews = json.loads((args.audit_dir / 'reviews.json').read_text(encoding='utf-8'))
    summaries = {}
    failed_tasks = set()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline diagnosis forbids HTTP')):
        for name in ('control', 'routed'):
            audit = json.loads((args.audit_dir / f'{name}_audit.json').read_text(encoding='utf-8'))
            if not audit['stored_score_reproduced']:
                raise ValueError('Saved score mismatch; audit must be reconciled before interpretation')
            annotated = []
            for row in audit['cases']:
                review = (reviews.get(name) or {}).get(row['task'], reviews['common'].get(row['task']))
                if not row['recorded_correct']:
                    failed_tasks.add(row['task'])
                    if not review:
                        raise ValueError(f"Unreviewed failure: {name} {row['task']}")
                if review:
                    row['review'] = review
                    case_id, level = row['task'].split('/')
                    case = load_case(args.bench_root / case_id / 'variants/A', level)
                    specs = build_datasource_specs(case)
                    row['diagnostic_probes'] = []
                    for probe in review.get('probes') or []:
                        item = {**probe, 'kind': probe.get('kind', 'reference_guided_counterfactual')}
                        try:
                            frame = execute_native_sql(specs, probe['sql'])
                            actual = rows(frame)
                            item.update({'rows': actual, 'row_count': len(actual)})
                            if item['kind'] != 'measurement':
                                item['score'] = compare_result(actual, case['gold_csv'], case['deliverable_spec'])
                        except Exception as exc:
                            item['error'] = f'{type(exc).__name__}: {exc}'
                        row['diagnostic_probes'].append(item)
                    if review.get('inspect_planning'):
                        ctx = CoreToolContext(question=case['question'], datasource_specs=specs,
                            required_columns=case['deliverable_spec'].get('required_columns') or [])
                        mode = 'adaptive' if name == 'control' else 'routed'
                        row['planning_reconstruction'] = OpenAISQLAgent(ExtractionConfig(fast_context_mode=mode))._planning_evidence(ctx)
                        full = ctx.prepare_query_context(['datasources'])
                        row['full_join_evidence'] = (((full.get('evidence') or {}).get('datasources') or {})
                            .get('datasource_set_evidence') or {}).get('join_candidates') or []
                        row['planning_note'] = 'Reconstructed shared public evidence, not a captured historical HTTP prompt.'
                annotated.append(row)
            failed = [row for row in annotated if not row['recorded_correct']]
            summary = {
                'tasks': len(annotated), 'correct': audit['recorded_correct'], 'failures': len(failed),
                'execution_failures': sum(not row['execution_success'] for row in failed),
                'executable_nonempty_failures': sum(row['execution_success'] and bool(row['actual_rows']) for row in failed),
                'primary_categories': dict(Counter(row['review']['category'] for row in failed)),
                'all_failures_reviewed': all(row.get('review') for row in failed),
                'matching_counterfactuals_for_failed_tasks': sum(bool((probe.get('score') or {}).get('match'))
                    for row in failed for probe in row.get('diagnostic_probes') or []),
                'failed_tasks_with_matching_counterfactual': [row['task'] for row in failed
                    if any((probe.get('score') or {}).get('match') for probe in row.get('diagnostic_probes') or [])],
                'probe_errors': [{'task': row['task'], 'label': probe['label'], 'error': probe['error']}
                    for row in annotated for probe in row.get('diagnostic_probes') or [] if probe.get('error')],
            }
            (args.audit_dir / f'{name}_reviewed.json').write_text(json.dumps({
                'summary': summary, 'model_calls': 0,
                'note': 'Probes are reference-guided diagnostic localization, not generated model successes or runtime rules.',
                'cases': annotated}, indent=2, ensure_ascii=False, default=str), encoding='utf-8')
            summaries[name] = summary
    result = {'model_calls': 0, 'unique_failed_tasks': len(failed_tasks), 'runs': summaries}
    (args.audit_dir / 'summary.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
