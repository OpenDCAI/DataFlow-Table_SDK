"""One bounded, cost-journaled review of a saved failure, not a new task run."""

import argparse
import hashlib
import json
from pathlib import Path
import time

import run_extraction_baseline as runner


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--task', required=True)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', default='claude-sonnet-5')
    args = parser.parse_args()
    output, source = args.output.resolve(), args.source_root.resolve()
    if output.exists():
        raise ValueError('Use a new output directory; this probe never retries in place.')
    saved = {row['task']: row for line in (args.run / 'records.jsonl').read_text(encoding='utf-8').splitlines()
             if line.strip() for row in [json.loads(line)]}[args.task]
    runner.write_json(output / 'run_config.json', {'tasks': [args.task], 'model': args.model,
        'entry_point': 'OpenAISQLAgent.finalize_semantic_guard', 'scope': 'Saved-answer review only, not fresh extraction.',
        'workers': 1, 'context_mode': 'format_adaptive',
        'runtime_source_root': str(source), 'precision_review': True, 'max_review_calls': 1,
        'sources': {str(Path('src') / path.relative_to(source)): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in sorted((source / 'tableflow/extraction').rglob('*.py'))}})
    runner.initialize(args.model, str(output), 'format_adaptive', str(source))
    runner._task_key = args.task
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.config import ExtractionConfig
    from tableflow_bench.extraction.hdrbench import build_datasource_specs, compare_result, load_case

    family, level = args.task.rsplit('/', 1)
    case = load_case(args.bench_root / family / 'variants/A', level)
    rows = saved.get('result_rows') or []
    agent = OpenAISQLAgent(ExtractionConfig(model_name=args.model, fast_precision_review=True,
                                           fast_column_alignment=True, fast_context_mode='format_adaptive'))
    started = time.perf_counter()
    result = agent.finalize_semantic_guard({'success': saved['execution_success'],
        'last_sql': saved['generated_sql'], 'query_result_data': {'data': rows, 'row_count': len(rows),
            'columns': case['deliverable_spec'].get('required_columns') or []}},
        question=case['question'], datasource_specs=build_datasource_specs(case),
        required_columns=case['deliverable_spec'].get('required_columns') or [])
    scored = compare_result(result['query_result_data']['data'], case['gold_csv'], case['deliverable_spec'])
    record = {'task': args.task, 'case_id': family, 'level': level,
        'kind': 'saved_answer_review_only', 'initial_correct': saved['correct'], 'correct': scored['match'],
        'execution_success': result['success'], 'generated_sql': result['last_sql'],
        'elapsed_seconds': time.perf_counter() - started,
        'semantic_review_history': result.get('semantic_review_history') or [],
        'llm_usage_history': result.get('llm_usage_history') or [], 'llm_usage_complete': result.get('llm_usage_complete')}
    runner.append_json(output / 'records.jsonl', record)
    runner.write_json(output / 'summary.json', record)
    print(json.dumps({key: record[key] for key in ('task', 'kind', 'initial_correct', 'correct', 'elapsed_seconds')}))


if __name__ == '__main__':
    main()
