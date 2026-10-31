"""Offline public-context comparison on the fixed cohort; not an accuracy score."""

import hashlib
import argparse
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.module_adapter import public_project_context
from extraction.spider2_dbt.preflight import load_tasks


def audit():
    public = ROOT / 'external/spider2-upstream/spider2-dbt'
    original = json.loads((ROOT / 'runs/spider33_20261024/provided_validation_r2/fresh_report.json').read_text(encoding='utf-8'))
    instructions = {task.instance_id: task.instruction for task in load_tasks(public / 'examples/spider2-dbt.jsonl')}
    rows = []
    for row in original['rows']:
        task_id = row['task_id']
        project = public / 'examples' / task_id
        packets = {mode: public_project_context(project, {}, objective=instructions[task_id], context_mode=mode)
                   for mode in ('prefix', 'task_relevant')}
        trial = Path(row['trial_directory'])
        if not trial.resolve().is_relative_to((ROOT / 'runs/spider33_20261024/provided_validation_r2').resolve()):
            raise ValueError('Unexpected frozen trial source.')
        locked = json.loads((trial / 'trial_config.json').read_text(encoding='utf-8'))['public_input_hashes']
        for relative in packets['prefix']['public_file_inventory']:
            if locked.get(relative) != hashlib.sha256((project / relative).read_bytes()).hexdigest():
                raise ValueError('Public context differs from the original input lock: ' + task_id + '/' + relative)
        if packets['prefix']['public_file_inventory'] != packets['task_relevant']['public_file_inventory']:
            raise ValueError('Public inventory changed between arms.')
        if packets['task_relevant']['context_budget_used'] > 12000:
            raise ValueError('Context exceeds the unchanged content budget.')
        previews = '\n'.join(item['content'] for item in packets['prefix']['public_file_previews'])
        documents = packets['task_relevant']['relevant_public_descriptions']['documents']
        for document in documents:
            source = project / document['path']
            if hashlib.sha256(source.read_bytes()).hexdigest() != document['source_sha256']:
                raise ValueError('Public description provenance failed.')
        rows.append({'task_id': task_id,
            'retrieved': [{'name': document['name'], 'path': document['path'],
                'source_sha256': document['source_sha256'],
                'declared_columns': document.get('declared_columns'),
                'declared_column_count': document.get('declared_column_count'),
                'declared_columns_omitted': document.get('declared_columns_omitted'),
                'public_implementation_present': document['has_implementation_in_starting_project'],
                'name_in_prefix_content': document['name'] in previews}
                for document in documents],
            'prefix_content_characters': sum(len(item['content']) for item in packets['prefix']['public_file_previews']),
            'retrieval_content_characters': packets['task_relevant']['context_budget_used'],
            'interpretation': 'Lexical public evidence, not mandatory outputs or correctness.'})
    if len(rows) != 62 or len({row['task_id'] for row in rows}) != 62:
        raise ValueError('The unchanged fixed62 cohort is required.')
    return {'kind': 'fixed62_public_context_audit_not_quality_validation', 'rows': rows,
        'model_requests': 0, 'api_cost_usd': 0, 'cohort_size': 62,
        'tasks_with_missing_implementation_evidence_not_in_prefix': sum(any(
            not item['public_implementation_present'] and not item['name_in_prefix_content']
            for item in row['retrieved']) for row in rows),
        'changed_public_inputs': False, 'historical_scores_changed': False,
        'public_context_matches_original_input_locks': True,
        'reference_data_used': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--with-interfaces', action='store_true',
                        help='Separate offline evidence after public interface handoff; never overwrite R1.')
    args = parser.parse_args()
    destination = ROOT / 'runs/spider33_20261025' / (
        'public_completion_context_with_interfaces_r1.json' if args.with_interfaces else 'public_completion_context_audit_r1.json')
    if destination.exists():
        raise ValueError('Audit evidence already exists; do not overwrite.')
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline only')):
        report = audit()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
