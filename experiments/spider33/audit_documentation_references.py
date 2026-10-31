"""Compare saved module documentation against literal public docs, without APIs."""

import hashlib
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'packages/tableflow-bench/extraction/src'), str(ROOT / 'src')]
from extraction.spider2_dbt.module_adapter import semantic_documentation
from extraction.spider2_dbt.public_docs import documentation_references, public_documentation_blocks


def audit(run):
    rows = []
    for file in sorted(run.rglob('module-requests/*.json')):
        configuration = next((parent / 'trial_config.json' for parent in file.parents
                              if (parent / 'trial_config.json').is_file()), None)
        if configuration is None:
            raise ValueError('Saved request has no task identity: ' + str(file))
        configuration = json.loads(configuration.read_text(encoding='utf-8'))
        task = configuration['task_id']
        request = json.loads(file.read_text(encoding='utf-8'))
        context = json.loads(request['semantic_context'])
        contract = context.get('public_model_contract') or {}
        documentation = semantic_documentation(contract)
        workspace = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task
        rebuilt = public_documentation_blocks(workspace, documentation)
        previous = context.get('referenced_documentation') or {}
        previous_keys = {(row['name'], row['path'], row['sha256']) for row in previous.get('blocks', [])}
        rebuilt_keys = {(row['name'], row['path'], row['sha256']) for row in rebuilt.get('blocks', [])}
        added = [row for row in rebuilt.get('blocks', [])
                 if (row['name'], row['path'], row['sha256']) not in previous_keys]
        removed = [row for row in previous.get('blocks', [])
                   if (row['name'], row['path'], row['sha256']) not in rebuilt_keys]
        # A changed public source cannot establish a historical retrieval omission.
        hashes_agree = all(hashlib.sha256((workspace / row['path']).read_bytes()).hexdigest() == row['sha256']
                           for row in previous.get('blocks', []))
        rows.append({'task_id': task, 'model_path': request['model_path'],
                     'request_path': str(file.relative_to(ROOT)),
                     'request_sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
                     'requested_names': documentation_references(documentation),
                     'previous_blocks': len(previous.get('blocks', [])),
                     'rebuilt_blocks': len(rebuilt.get('blocks', [])),
                     'added_names': sorted({row['name'] for row in added}),
                     'removed_names_due_to_bounded_retrieval_order': sorted({row['name'] for row in removed}),
                     'added_characters': sum(len(row['text']) for row in added),
                     'rebuilt_characters': sum(len(row['text']) for row in rebuilt.get('blocks', [])),
                     'truncated': rebuilt.get('truncated', False),
                     'unavailable_names': rebuilt.get('unavailable_names', []),
                     'previous_retrieved_source_hashes_agree': hashes_agree,
                     'all_retrieved_sources_match_original_public_lock': all(
                         configuration.get('public_input_hashes', {}).get(block['path']) == block['sha256']
                         for block in rebuilt.get('blocks', [])),
                     'rebuilt': rebuilt})
    return {'kind': 'saved_request_public_documentation_audit_not_fresh_accuracy',
            'model_calls': 0, 'api_cost_usd': 0, 'requests': len(rows),
            'tasks': len({row['task_id'] for row in rows}),
            'requests_with_additions': sum(bool(row['added_names']) for row in rows),
            'tasks_with_additions': sorted({row['task_id'] for row in rows if row['added_names']}),
            'all_previous_source_hashes_agree': all(row['previous_retrieved_source_hashes_agree'] for row in rows),
            'all_retrieved_sources_match_original_public_locks': all(
                row['all_retrieved_sources_match_original_public_lock'] for row in rows),
            'rows': rows}


def main():
    output = ROOT / 'runs/spider33_20261025/documentation_reference_audit_r3.json'
    if output.exists():
        raise ValueError('Do not overwrite an existing audit.')
    runs = ['provided_validation_r2', 'model_scope_transfer_google_play_r1']
    report = {name: audit(ROOT / 'runs/spider33_20261024' / name) for name in runs}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: {field: value for field, value in item.items() if field != 'rows'}
                      for key, item in report.items()}))


if __name__ == '__main__':
    main()
