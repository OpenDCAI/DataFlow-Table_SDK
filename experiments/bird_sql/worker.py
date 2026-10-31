"""One source-isolated BIRD-SQL task, with all upstream attempts journaled."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import runpy
from types import SimpleNamespace
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(args):
    from extraction.bird_sql.data import load_cases, database_paths, datasource_specs, public_question
    from extraction.bird_sql.score import compare, execute
    row = next(row for row in load_cases(args.data_root) if row['question_id'] == args.question_id)
    database = database_paths(args.data_root)[row['db_id']]
    sources = datasource_specs(database)
    if args.output.exists():
        raise ValueError('One fresh output per task/version; no silent retry.')
    args.output.mkdir(parents=True)
    journal = load('bird_sql_journal', ROOT / 'packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py')
    journal.activate_source_root(str(args.source))
    from tableflow.extraction import ExtractionEntry
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    if Path(inspect.getfile(ExtractionEntry)).resolve() != args.source / 'tableflow/extraction/extraction_entry.py':
        raise ValueError('Source-isolation gate failed.')
    model = 'offline' if args.offline else 'claude-sonnet-5'
    if not args.offline:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            runpy.run_path(str(ROOT / 'config.local.py'))
        if not os.environ.get('BIRD_API_BASE', '').startswith('http://39.96.222.203:3000'):
            raise ValueError('Existing authorized gateway required.')
        os.environ.update(EXTRACTION_DEV_CAPTURE_REQUESTS='1', EXTRACTION_DEV_CAPTURE_COMPLETIONS='1')
        # Source activation already happened before importing Entry. Initialize
        # transport only, rather than attempting to activate an imported package twice.
        journal.initialize(model, str(args.output), 'format_adaptive', None, stop_on_transport_error=True)
        journal._task_key = str(args.question_id)
        trial = load('bird_sql_shared_budget', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_trial.py')
        budget = trial.install_budget(20, SimpleNamespace(runtime_metadata={}), args.output, native_output_limit=8192)
    else:
        budget = {'used': 0, 'limit': 20}
    options = {'model_name': model, 'fast_model_name': model, 'pipeline_mode': 'hybrid',
               'base_savedir': str(args.output / 'artifacts'), 'settings_path': None,
               'fast_context_mode': 'format_adaptive', 'fast_request_timeout_seconds': 600,
               'fast_api_base': 'http://offline.invalid/v1' if args.offline else os.environ['BIRD_API_BASE'],
               'fast_api_key': 'offline' if args.offline else os.environ['BIRD_API_KEY'],
               'fast_column_alignment': True, 'fast_role_bridge': True,
               'fast_singular_grain': True, 'fast_descriptive_binding': True}
    if 'fast_max_output_tokens' in inspect.signature(ExtractionEntry).parameters:
        options['fast_max_output_tokens'] = 8192
    policy = getattr(args, 'repair_policy_mode', None)
    if policy is not None:
        options.update(repair_policy_mode=policy, repair_max_evidence_calls=2,
                       repair_max_submissions=2)
    started = time.monotonic()
    if args.offline:
        table = sources[0]['name'].replace('"', '""')
        with (patch('requests.sessions.Session.request', side_effect=AssertionError('Offline preflight forbids HTTP')),
              patch.object(OpenAISQLAgent, '_chat', return_value={
                  'content': json.dumps({'sql': 'SELECT * FROM "' + table + '" LIMIT 1'}), 'usage': {}}) as chat):
            result = ExtractionEntry(**options).extract(question='Preview one public source row.', datasource_specs=sources)
        record = {'ready': bool(result.get('success')), 'scripted_calls': chat.call_count,
                  'actual_requests': 0, 'tables_available': len(sources), 'entry_file': inspect.getfile(ExtractionEntry)}
    else:
        # Only whitelisted public question/evidence and original sources reach Entry.
        result = ExtractionEntry(**options).extract(question=public_question(row), datasource_specs=sources)
        sql = result.get('last_sql') or ''
        score = compare(database, sql, row['SQL'])
        delivered = result.get('query_result_data') or {}
        data = delivered.get('data')
        gold = execute(database, row['SQL'])
        returned_match = None
        if (result.get('success') and isinstance(data, list) and len(data) == delivered.get('row_count')
                and gold['status'] == 'executed'):
            columns = delivered.get('columns') or []
            returned_match = int({tuple(item.get(name) for name in columns) for item in data} == set(gold['rows']))
        record = {'question_id': row['question_id'], 'db_id': row['db_id'], 'difficulty': row['difficulty'],
                  'entry_success': bool(result.get('success')), 'predicted_sql': sql, 'score': score,
                  'returned_table_match': returned_match, 'error': result.get('error'), 'actual_requests': budget['used'],
                  'entry_file': inspect.getfile(ExtractionEntry), 'hybrid_metrics': result.get('hybrid_metrics'),
                  'input_tokens': result.get('llm_input_tokens'), 'output_tokens': result.get('llm_output_tokens')}
    record['seconds'] = time.monotonic() - started
    record['repair_policy_mode'] = policy
    if policy is not None:
        record['common_repair_limits'] = {'evidence_calls': 2, 'submissions': 2}
    journal.write_json(args.output / 'product_result.json', result)
    journal.write_json(args.output / 'record.json', record)
    print(json.dumps(record, default=str), flush=True)
    if args.offline and not record['ready']:
        raise SystemExit('Actual source-isolated Entry failed its zero-model preflight.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--question-id', type=int, required=True)
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--repair-policy-mode', choices=['legacy', 'adaptive_evidence'])
    parsed = parser.parse_args()
    parsed.source = parsed.source.resolve()
    run(parsed)
