"""Offline before/after scores for logged local edits, not another model run."""

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from tableflow.extraction.core.native_engine import execute_native_sql
from tableflow_bench.extraction.hdrbench import build_datasource_specs, compare_result, load_case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    records = {row['task']: row for line in (args.run / 'records.jsonl').read_text(encoding='utf-8').splitlines()
               if line.strip() for row in [json.loads(line)]}
    results = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids requests')):
        for record in records.values():
            local = [row for row in record.get('semantic_review_history') or []
                     if row.get('accepted') and row.get('model_calls') == 0 and row.get('original_sql')]
            if not local:
                continue
            case = load_case(args.bench_root / record['case_id'] / 'variants/A', record['level'])
            original = local[0]['original_sql']
            before, error = False, None
            try:
                frame = execute_native_sql(build_datasource_specs(case), original)
                before = compare_result(frame.to_dict(orient='records'), case['gold_csv'], case['deliverable_spec'])['match']
            except Exception as exc:
                error = f'{type(exc).__name__}: {exc}'
            final = compare_result(record.get('result_rows') or [], case['gold_csv'], case['deliverable_spec'])['match']
            results.append({'task': record['task'], 'before_correct': before, 'after_correct': final,
                'before_execution_error': error, 'outcomes': [row.get('outcome') for row in local],
                'original_sql': original, 'final_sql': record.get('generated_sql'),
                'scope': 'Conditional on the same model-generated SQL; no attribution of prompt/routing changes.'})
    report = {'model_calls': 0, 'tasks_with_local_edits': len(results),
        'rescued': [row['task'] for row in results if row['after_correct'] and not row['before_correct']],
        'regressed': [row['task'] for row in results if row['before_correct'] and not row['after_correct']],
        'scope': 'Diagnostic before/after comparison of saved local edits, not a new evaluation score.',
        'cases': results}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'cases'}, indent=2))


if __name__ == '__main__':
    main()
