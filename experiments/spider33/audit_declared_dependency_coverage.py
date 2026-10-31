"""Zero-model coverage/input-size audit; no scorer outcomes select the worklist."""

import argparse
from collections import Counter
import json
from pathlib import Path
from unittest.mock import patch

from extraction.spider2_dbt.module_context import logical_dependency_context
from declared_dependency_hints import declared_dependency_hints
from public_model_worklist import worklist
import prepare_worklist_validation as prep

ROOT = prep.ROOT
ADMISSION = ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3'


def audit():
    jobs = prep.read(ADMISSION / 'jobs.json')
    tasks = [job['task_id'] for job in jobs]
    if len(tasks) != 62 or len(set(tasks)) != 62:
        raise ValueError('The complete original fixed62 manifest is required.')
    locks = prep.read(ADMISSION / 'public_input_lock.json')
    rows = []
    for task in tasks:
        root = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task
        planned = worklist(root)
        for name, expected in planned.get('source_hashes', {}).items():
            if locks[task].get(name) != expected:
                raise ValueError('Public worklist input differs from frozen cohort: ' + task + '/' + name)
        record = {'task_id': task, 'worklist_status': planned['status'], 'models': []}
        for model in planned.get('models', []):
            try:
                hints = declared_dependency_hints(root, model['schema_path'], model['name'])
            except ValueError as error:
                record['models'].append({'name': model['name'], 'status': 'unsupported', 'reason': str(error)})
                continue
            for candidate in hints['candidates']:
                if locks[task].get(candidate['path']) != candidate['sha256']:
                    raise ValueError('Dependency definition is not from frozen public inputs.')
            seed = ' '.join('{{ ref(' + json.dumps(name) + ') }}' for name in hints['dependency_refs'])
            # Empty bindings are conservative: this character audit includes
            # definitions that a real materialized-source binding might skip.
            context = logical_dependency_context(root, seed, {}, cli_vars={}) if seed else {}
            record['models'].append({'name': model['name'], 'status': 'inspected',
                'dependency_refs': hints['dependency_refs'], 'unavailable': hints['unavailable'],
                'definition_paths': [item['path'] for item in hints['candidates']],
                'public_graph_definition_count': len(context.get('definitions', [])),
                'public_graph_macro_count': len(context.get('public_macros', [])),
                'public_graph_characters_conservative': len(json.dumps(context)) if context else 0,
                'public_graph_truncated': bool(context.get('truncated'))})
        rows.append(record)
    models = [model for row in rows for model in row['models']]
    supported = [model for model in models if model.get('dependency_refs')]
    return {'model_calls': 0, 'fixed_tasks': len(rows), 'score_labels_used_for_selection': False,
        'public_input_hashes_verified': True, 'live_generation_modified': False,
        'worklist_status_counts': dict(Counter(row['worklist_status'] for row in rows)),
        'models_inspected': len(models), 'models_with_existing_declared_refs': len(supported),
        'tasks_with_existing_declared_refs': sum(any(model.get('dependency_refs') for model in row['models']) for row in rows),
        'max_added_public_graph_characters_conservative': max((model['public_graph_characters_conservative'] for model in supported), default=0),
        'scope': 'Coverage and context-size feasibility, not candidate quality or a new score. No SQL executed.',
        'rows': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline coverage audit forbids HTTP')):
        report = audit()
    prep.write(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
