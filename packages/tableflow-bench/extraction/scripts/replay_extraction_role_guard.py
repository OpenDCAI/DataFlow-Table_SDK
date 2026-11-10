"""Offline diagnostic of local role corrections; never a fresh model score."""

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow_bench.extraction.hdrbench import build_datasource_specs, compare_result, load_case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--singular-grain', action='store_true')
    parser.add_argument('--descriptive-binding', action='store_true')
    args = parser.parse_args()
    records = {row['task']: row for line in (args.run / 'records.jsonl').read_text(encoding='utf-8').splitlines()
               if line.strip() for row in [json.loads(line)]}
    output = []
    agent = OpenAISQLAgent(ExtractionConfig(fast_column_alignment=True, fast_role_bridge=True,
                                           fast_context_mode='format_adaptive', fast_singular_grain=args.singular_grain,
                                           fast_descriptive_binding=args.descriptive_binding))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline diagnostic forbids requests')):
        for record in records.values():
            if not record.get('execution_success'):
                continue
            case = load_case(args.bench_root / record['case_id'] / 'variants/A', record['level'])
            rows = record.get('result_rows') or []
            candidate = agent.finalize_record_roles({'success': True, 'last_sql': record['generated_sql'],
                'query_result_data': {'data': rows, 'row_count': len(rows),
                                      'columns': case['deliverable_spec'].get('required_columns') or []}},
                question=case['question'], datasource_specs=build_datasource_specs(case),
                required_columns=case['deliverable_spec'].get('required_columns') or [])
            candidate = agent.finalize_singular_grain(candidate,
                question=case['question'], datasource_specs=build_datasource_specs(case),
                required_columns=case['deliverable_spec'].get('required_columns') or [])
            candidate = agent.finalize_descriptive_binding(candidate,
                question=case['question'], datasource_specs=build_datasource_specs(case),
                required_columns=case['deliverable_spec'].get('required_columns') or [])
            # Scoring stays outside the product call, after its proposal is fixed.
            scored = compare_result(candidate['query_result_data']['data'], case['gold_csv'], case['deliverable_spec'])
            output.append({'task': record['task'], 'recorded_correct': record['correct'],
                'replay_correct': scored['match'], 'sql_changed': candidate['last_sql'] != record['generated_sql'],
                'original_sql': record['generated_sql'], 'replay_sql': candidate['last_sql'],
                'history': candidate.get('semantic_review_history') or []})
    report = {'model_calls': 0, 'scope': 'Offline counterfactual, not a new run or a replacement score.',
              'tasks': len(output), 'changes': [row['task'] for row in output if row['sql_changed']],
              'gains': [row['task'] for row in output if row['replay_correct'] and not row['recorded_correct']],
              'losses': [row['task'] for row in output if row['recorded_correct'] and not row['replay_correct']],
              'cases': output}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'cases'}, indent=2))


if __name__ == '__main__':
    main()
