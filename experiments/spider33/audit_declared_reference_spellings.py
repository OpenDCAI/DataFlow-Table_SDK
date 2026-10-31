"""Replay only public declarations through archived/current dependency parsers."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
from unittest.mock import patch
import zipfile

from extraction.spider2_dbt.module_context import load_public_yaml
from declared_dependency_hints import declared_dependency_hints
from public_model_worklist import worklist
import prepare_worklist_validation as prep

ARCHIVE = prep.ROOT / 'runs/spider33_20261025/app_reporting_declared_dependencies_one_r1/runtime.zip'
MEMBER = 'experiments/spider33/declared_dependency_hints.py'


def audit():
    with zipfile.ZipFile(ARCHIVE) as archive:
        source = archive.read(MEMBER)
    old = {'__name__': 'archived_dependency_parser', '__file__': str(ARCHIVE) + ':' + MEMBER}
    exec(compile(source, old['__file__'], 'exec'), old)
    # Identities only; official outcomes are never read or used for selection.
    tasks = [row['task_id'] for row in prep.read(
        prep.ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3/jobs.json')]
    if len(tasks) != 62 or len(set(tasks)) != 62:
        raise ValueError('The fixed public task identities are required.')
    rows, skipped = [], []
    for task in tasks:
        public = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task
        try:
            planned = worklist(public)
        except Exception as error:
            skipped.append({'task_id': task, 'reason': type(error).__name__})
            continue
        for model in planned.get('models', []):
            schema = model['schema_path']
            declarations = load_public_yaml(public / schema).get('models', [])
            declaration = next(item for item in declarations if item.get('name') == model['name'])
            observation = {'task_id': task, 'model': model['name'], 'schema_path': schema,
                           'schema_sha256': prep.digest(public / schema),
                           'declaration_fields': [field for field in ('refs', 'ref') if field in declaration]}
            for label, function in [('previous', old['declared_dependency_hints']), ('current', declared_dependency_hints)]:
                try:
                    hints = function(public, schema, model['name'])
                    observation[label] = {'dependency_refs': hints['dependency_refs'],
                        'candidates': hints['candidates'], 'unavailable': hints['unavailable']}
                except (ValueError, OSError) as error:
                    observation[label] = {'unverified': type(error).__name__, 'dependency_refs': []}
            observation['changed'] = observation['previous']['dependency_refs'] != observation['current']['dependency_refs']
            rows.append(observation)
    changed = [row for row in rows if row['changed']]
    return {'model_calls': 0, 'scoring_metadata_read': False, 'product_or_formal_results_modified': False,
        'task_count': len(tasks), 'models_inspected': len(rows), 'changed_models': len(changed),
        'changed_tasks': sorted({row['task_id'] for row in changed}),
        'declaration_field_counts': dict(Counter(field for row in rows for field in row['declaration_fields'])),
        'archived_parser_sha256': hashlib.sha256(source).hexdigest(),
        'current_parser_sha256': prep.digest(Path(__file__).with_name('declared_dependency_hints.py')),
        'changed': changed, 'rows': rows, 'skipped_tasks': skipped,
        'scope': 'Explicit upstream hints in an opt-in prototype, not verified dependency execution or new task passes. '
            'The completed formal WorklistFirst run did not enable the dependency-hint prototype.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline parser replay forbids HTTP')):
        report = audit()
    prep.write(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key not in {'rows', 'changed'}}))
    print(json.dumps([{key: row[key] for key in ('task_id', 'model', 'declaration_fields', 'previous', 'current')}
                     for row in report['changed']]))
