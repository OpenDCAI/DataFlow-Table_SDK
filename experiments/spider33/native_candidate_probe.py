"""Two-request maximum feature probe, not a Spider accuracy experiment."""

import csv
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/spider33_20261022/native_candidate_probe'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    if OUTPUT.exists():
        raise SystemExit('Probe exists; no automatic paid retry.')
    source = OUTPUT / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    runpy.run_path(str(ROOT / 'config.local.py'))
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    journal = load('candidate_feature_journal', scripts / 'run_extraction_baseline.py')
    os.environ['EXTRACTION_DEV_CAPTURE_COMPLETIONS'] = '1'
    journal.initialize('claude-sonnet-5', str(OUTPUT), 'format_adaptive', str(source))
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.config import ExtractionConfig
    from tableflow.extraction.core.model_output import json_object
    trial = load('candidate_feature_budget', scripts / 'run_spider2_module_trial.py')
    budget = trial.install_budget(2, SimpleNamespace(runtime_metadata={}), OUTPUT)
    specs = []
    tables = {
        'customers': [['id', 'name'], [1, 'Ada'], [2, 'Bo'], [3, 'Cy']],
        'orders': [['customer_id', 'amount', 'status'], [1, 10, 'paid'], [1, 10, 'paid'],
                   [2, 3, 'paid'], [2, 999, 'cancelled'], [3, 7, 'paid']],
    }
    for name, rows in tables.items():
        path = OUTPUT / (name + '.csv')
        with path.open('w', newline='', encoding='utf-8') as handle:
            csv.writer(handle).writerows(rows)
        specs.append({'name': name, 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': name}})
    agent = OpenAISQLAgent(ExtractionConfig(model_name='claude-sonnet-5', max_turns=1,
        fast_candidate_mode='adaptive', fast_context_mode='format_adaptive', fast_max_output_tokens=2048,
        fast_request_timeout_seconds=180), api_base=os.environ['BIRD_API_BASE'], api_key=os.environ['BIRD_API_KEY'])
    result = agent.run(question="Return each customer's total paid order amount, excluding cancelled orders. "
                       'Only include totals above 5. Return name and total, ordered by name.',
        datasource_specs=specs, required_columns=['name', 'total'],
        semantic_context='Paid orders have status paid. Sum their amount per customer. Never count cancelled '
                         'orders. Customers whose paid total is not above 5 must be excluded.')
    generated = []
    for file in (OUTPUT / 'completion-samples').glob('*.jsonl'):
        for line in file.read_text(encoding='utf-8').splitlines():
            try:
                payload = json_object(json.loads(line)['content'])
            except ValueError:
                continue
            if payload.get('sql'):
                generated.append({'has_alternative': bool(payload.get('alternative_sql')),
                                  'candidate_rationale': payload.get('candidate_rationale')})
    expected = [{'name': 'Ada', 'total': 20.0}, {'name': 'Cy', 'total': 7.0}]
    report = {'diagnostic_only': True, 'official_spider_score': None, 'request_budget': budget,
              'result_success': result.get('success'), 'fixture_correct': (result.get('query_result_data') or {}).get('data') == expected,
              'generation_responses': generated, 'candidate_history': result.get('candidate_selection_history'),
              'input_tokens': result.get('llm_input_tokens'), 'output_tokens': result.get('llm_output_tokens'),
              'source_hashes': {file.relative_to(source).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
                                for file in source.rglob('*.py')}}
    (OUTPUT / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('diagnostic_only', 'request_budget', 'fixture_correct',
                                                  'generation_responses', 'candidate_history')}))


if __name__ == '__main__':
    main()
