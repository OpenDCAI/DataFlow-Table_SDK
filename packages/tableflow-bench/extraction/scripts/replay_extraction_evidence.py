"""Replay public planning evidence and saved SQL offline, with HTTP forbidden."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import statistics
import time
from unittest.mock import patch

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow_bench.extraction.hdrbench import build_datasource_specs, compare_result, load_case


class Captured(Exception):
    pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--bench-root', type=Path, required=True)
    prior_source = parser.add_mutually_exclusive_group(required=True)
    prior_source.add_argument('--prior-prompts', type=Path)
    prior_source.add_argument('--prior-run', type=Path, help='Read actual first-request message sizes from its ledger.')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    saved = {row['task']: row for row in (
        json.loads(line) for line in (args.run / 'records.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip())}
    if args.prior_run:
        prior = {}
        events = [json.loads(line) for path in (args.prior_run / 'usage-ledger').glob('*.jsonl')
                  for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
        for event in sorted(events, key=lambda row: row['time_utc']):
            prior.setdefault(event['task'], {'v2': {'message_chars': event['message_chars']}})
    else:
        prior = {row['task']: row for row in json.loads(args.prior_prompts.read_text(encoding='utf-8'))['records']}
    result = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids HTTP')):
        for task, record in sorted(saved.items()):
            case = load_case(args.bench_root / record['case_id'] / 'variants/A', record['level'])
            ctx = CoreToolContext(question=case['question'], datasource_specs=build_datasource_specs(case),
                                  required_columns=case['deliverable_spec'].get('required_columns') or [])
            row = {'task': task, 'prior_message_chars': prior[task]['v2']['message_chars'],
                   'historical_correct': record['correct']}
            agent = OpenAISQLAgent(ExtractionConfig(model_name='claude-sonnet-5', max_turns=1))

            def capture(messages):
                row['message_chars'] = sum(len(message['content']) for message in messages)
                planning = messages[1]['content'].split('Deterministic planning evidence JSON:\n', 1)[1]
                row['planning_packet'], _ = json.JSONDecoder().raw_decode(planning)
                raise Captured()

            started = time.perf_counter()
            with patch.object(agent, '_chat', side_effect=capture):
                try:
                    agent.run(question=case['question'], runtime=ctx)
                except Captured:
                    pass
            row['planning_seconds'] = time.perf_counter() - started
            # This plan uses only question/schema/data evidence, never gold or dirty mappings.
            row['source_plan'] = ctx.datasource_set_plan_payload()
            if record.get('generated_sql') and record.get('execution_success'):
                started = time.perf_counter()
                payload = json.loads(ctx.execute_sql(record['generated_sql'])['content'][0]['text'])
                row['replay_seconds'] = time.perf_counter() - started
                row['replay_success'] = payload['success']
                row['result_quality'] = payload.get('result_quality')
                row['warnings'] = payload.get('warnings') or []
                row['replay_error'] = payload.get('error_message')
                if payload['success']:
                    actual = ctx.last_success['data']
                    # Reference scoring is external to the planner and diagnostics.
                    score = compare_result(actual, case['gold_csv'], case['deliverable_spec'])
                    row['score_unchanged'] = score['match'] == record['correct']
                    row['rows_unchanged'] = json.dumps(actual, sort_keys=True, default=str) == json.dumps(
                        record.get('result_rows') or [], sort_keys=True, default=str)
                    row['row_multiset_unchanged'] = Counter(json.dumps(item, sort_keys=True, default=str) for item in actual) == Counter(
                        json.dumps(item, sort_keys=True, default=str) for item in record.get('result_rows') or [])
                    if not row['rows_unchanged']:
                        row['replayed_rows'] = actual
                        row['saved_rows'] = record.get('result_rows') or []
            result.append(row)
    replayed = [row for row in result if 'replay_success' in row]
    summary = {
        'tasks': len(result), 'model_calls': 0, 'replayed_saved_successes': len(replayed),
        'replay_successes': sum(row['replay_success'] for row in replayed),
        'scores_unchanged': sum(row.get('score_unchanged', False) for row in replayed),
        'rows_unchanged': sum(row.get('rows_unchanged', False) for row in replayed),
        'row_multisets_unchanged': sum(row.get('row_multiset_unchanged', False) for row in replayed),
        'prior_mean_message_chars': statistics.mean(row['prior_message_chars'] for row in result),
        'mean_message_chars': statistics.mean(row['message_chars'] for row in result),
        'mean_planning_seconds': statistics.mean(row['planning_seconds'] for row in result),
        'null_origin_counts': dict(Counter(check['origin'] for row in replayed
            for check in (row.get('result_quality') or {}).get('null_origins', []))),
        'observed_null_join_warnings': [row['task'] for row in replayed
            if (row.get('result_quality') or {}).get('warnings')],
        'note': 'Offline evidence check, not a new model accuracy run. Historical scores remain unchanged.',
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({'summary': summary, 'records': result}, indent=2, ensure_ascii=False,
                                    default=str), encoding='utf-8')
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
