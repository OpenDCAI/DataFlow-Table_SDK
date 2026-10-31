"""Audit public planning evidence on the fixed cohort, with network forbidden.

This checks evidence availability, budgets and provenance, NOT answer accuracy.
Only task instructions and original public project text are read.
"""

import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def fingerprints(workspace, inventory):
    return {name: hashlib.sha256((workspace / name).read_bytes()).hexdigest() for name in inventory}


def audit(cohort, benchmark):
    from extraction.spider2_dbt.module_adapter import public_project_context

    tasks = json.loads((cohort / 'experiment_manifest.json').read_text(encoding='utf-8'))['task_ids']
    questions = {row['instance_id']: row['instruction'] for row in map(json.loads,
        (benchmark / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines())}
    rows = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        for task in tasks:
            workspace = benchmark / 'examples' / task
            before = public_project_context(workspace, {}, objective=questions[task])
            hashes = fingerprints(workspace, before['public_file_inventory'])
            started = time.monotonic()
            context = public_project_context(workspace, {}, objective=questions[task], context_mode='input_aware')
            elapsed = time.monotonic() - started
            packet = context.get('relevant_input_definitions') or {'documents': []}
            same_files = (before['public_file_inventory'] == context['public_file_inventory']
                          and hashes == fingerprints(workspace, before['public_file_inventory']))
            rows.append({'task_id': task, 'seconds': elapsed, 'public_files_unchanged': same_files,
                'source_schema_unchanged': before['source_schema'] == context['source_schema'],
                'preview_budget_used': context['context_budget_used'],
                'prefix_serialized_characters': len(json.dumps(before, ensure_ascii=False)),
                'input_aware_serialized_characters': len(json.dumps(context, ensure_ascii=False)),
                'descriptions': context['relevant_public_descriptions'], 'input_definitions': packet,
                'unparsed_context_metadata': context['unparsed_context_metadata'],
                'public_source_hashes': hashes})
    return {'model_requests': 0, 'model_api_cost_usd': 0, 'gold_or_scoring_metadata_read': False,
        'official_accuracy_measured': False, 'target_33_percent_verified': False,
        'scope': 'Offline public-context availability only, not model source-selection or execution success.',
        'tasks': len(rows), 'tasks_with_input_definitions': sum(bool(row['input_definitions']['documents']) for row in rows),
        'all_public_files_unchanged': all(row['public_files_unchanged'] for row in rows),
        'all_context_budgets_pass': all(row['preview_budget_used'] <= 12000 for row in rows),
        'maximum_preview_budget_used': max((row['preview_budget_used'] for row in rows), default=0),
        'mean_context_seconds': statistics.mean(row['seconds'] for row in rows) if rows else None,
        'total_context_seconds': sum(row['seconds'] for row in rows), 'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, default=ROOT / 'runs/spider33_20261022/frozen_cohort_r1')
    parser.add_argument('--benchmark', type=Path, default=ROOT / 'external/spider2-upstream/spider2-dbt')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    target = args.output.resolve()
    if not target.is_relative_to(ROOT) or target.exists():
        raise SystemExit('Use a fresh output inside the project; do not overwrite historical evidence.')
    result = audit(args.cohort, args.benchmark)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in result.items() if key != 'rows'}))


if __name__ == '__main__':
    main()
