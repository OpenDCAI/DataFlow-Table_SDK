"""Offline restoration receipt and feasibility checks; never calls a model."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import xml.etree.ElementTree as ET

from tableflow.extraction.core.native_engine import load_native_tables, _common_join_key
from tableflow.extraction.core.planning import analyze_question
from tableflow_bench.extraction.hdrbench import build_datasource_specs, compare_result, load_case


ROOT = Path(__file__).resolve().parents[4]


def failures(path):
    return sorted(f"{node.attrib.get('classname')}::{node.attrib['name']}"
                  for node in ET.parse(path).iter('testcase') if node.find('failure') is not None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hash-seed-probe', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.hash_seed_probe:
        # A harmless synthetic example: category equality and identity equality
        # are both offered to the existing unordered fallback.
        print(json.dumps(_common_join_key('left', ['id', 'status', 'name'],
                                         'right', ['id', 'status', 'name'])))
        return
    if args.output is None:
        parser.error('--output is required')
    baseline = ROOT / 'runs/extraction_routing_compare_20261017/control'
    bench = ROOT / 'packages/tableflow-bench/extraction/data/hdrbench_baseline15'
    config = json.loads((baseline / 'run_config.json').read_text(encoding='utf-8'))
    records = [json.loads(line) for line in (baseline / 'records.jsonl').read_text(encoding='utf-8').splitlines()]
    matched = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest
               for name, digest in config['sources'].items()}
    expected = {name.replace('\\', '/') for name in config['sources']}
    extra = [p.relative_to(ROOT).as_posix() for p in (ROOT / 'src/tableflow/extraction').rglob('*.py')
             if p.relative_to(ROOT).as_posix() not in expected]
    old_failures = failures(ROOT / 'runs/extraction_trusted_contract_20261018/regression.xml')
    new_failures = failures(ROOT / 'runs/extraction_baseline_restore_20261018/regression.xml')
    rescored = []
    opportunities = []
    instances = 0
    varied_columns = 0
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network in offline audit')):
        for record in records:
            case = load_case(bench / record['case_id'] / 'variants/A', record['level'])
            score = compare_result(record.get('result_rows') or [], case['gold_csv'], case['deliverable_spec'])
            rescored.append(score['match'] == record['correct'])
            for table, frame in load_native_tables(build_datasource_specs(case)).items():
                for column in frame.columns:
                    instances += 1
                    sample = frame[column].iloc[:128].dropna().astype(str)
                    distinct = sample.drop_duplicates()
                    if len(distinct) >= 2:
                        varied_columns += 1
                    if len(sample) >= 2 and sample.iloc[0] == sample.iloc[1] and len(distinct) > 1:
                        opportunities.append({'task': record['task'], 'table': table, 'column': str(column),
                                              'old_samples': sample.head(2).tolist(),
                                              'distinct_samples': distinct.head(2).tolist()})
    # Run the same native helper under independent interpreter hash seeds.
    seeds = []
    for seed in range(8):
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--hash-seed-probe'],
                                env={**os.environ, 'PYTHONHASHSEED': str(seed)},
                                check=True, capture_output=True, text=True, timeout=30)
        seeds.append({'seed': seed, 'join': json.loads(result.stdout)})
    report = {
        'model_calls': 0,
        'runtime_files': len(matched), 'matching_runtime_files': sum(matched.values()),
        'mismatched_files': [name for name, ok in matched.items() if not ok],
        'unexpected_runtime_python_files': extra,
        'baseline_tasks': len(records), 'historical_correct': sum(r['correct'] for r in records),
        'saved_labels_reproduced': sum(rescored),
        'by_level': {level: sum(r['correct'] for r in records if r['level'] == level)
                     for level in ['l0', 'l1', 'l2', 'l3']},
        'existing_test_failures_unchanged': old_failures == new_failures,
        'test_failures': new_failures,
        'sample_feasibility': {'column_instances': instances, 'varied_column_instances': varied_columns,
                               'duplicate_prefix_opportunities': len(opportunities),
                               'tasks_with_opportunity': len({r['task'] for r in opportunities}),
                               'examples': opportunities,
                               'scope': 'Correlated task-table-column instances, bounded to 128 rows; not accuracy gains.'},
        'unordered_join_probe': seeds,
        'unordered_join_distinct_outputs': len({tuple(row['join']) for row in seeds}),
        'intent_probe': [{
            'question': question,
            'plan': analyze_question({'question': question, 'datasource_specs': [
                {'name': 'customers'}, {'name': 'unrelated_log'}]}),
        } for question in ['List country names.', 'List customer names.',
                           'List the minimum price.', 'Count the customers.']],
        'note': 'No product algorithm changed by this audit; no new model accuracy or cost claim.'
    }
    if not all(matched.values()) or extra or not all(rescored):
        raise RuntimeError('Restoration or score verification failed')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({**report, 'sample_feasibility': {
        k: v for k, v in report['sample_feasibility'].items() if k != 'examples'}}, indent=2))


if __name__ == '__main__':
    main()
