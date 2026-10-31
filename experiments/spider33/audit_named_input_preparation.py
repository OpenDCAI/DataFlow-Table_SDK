"""Prepare declared public inputs on the fixed cohort, without model calls or scores."""

from collections import Counter
import json
from pathlib import Path
from unittest.mock import patch

from declared_dependency_hints import declared_dependency_hints
from public_model_worklist import worklist
import prepare_worklist_validation as prep
from extraction.spider2_dbt.module_adapter import export_sources
from extraction.spider2_dbt.module_context import logical_dependency_context
from extraction.spider2_dbt.public_inputs import build_public_input_plan
from tableflow.extraction.core.logical_inputs import prepare_logical_inputs


def run():
    output = prep.ROOT / 'runs/spider33_20261026/named_public_input_feasibility_r1'
    if output.exists():
        raise ValueError('Fresh output required.')
    output.mkdir()
    locks = prep.read(prep.ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3/public_input_lock.json')
    rows = []
    for task_id, lock in sorted(locks.items()):
        workspace = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task_id
        if any(prep.digest(workspace / name) != sha for name, sha in lock.items()):
            raise ValueError('Original public inputs changed.')
        planned = worklist(workspace)
        models = []
        for model in planned.get('models', []):
            hints = declared_dependency_hints(workspace, model['schema_path'], model['name'])
            if hints['dependency_refs'] and not hints['unavailable']:
                models.append((model, hints))
        if not models:
            rows.append({'task_id': task_id, 'status': 'no_complete_existing_declared_inputs'})
            continue
        directory = output / task_id
        specs, bindings, _ = export_sources(workspace, directory / 'raw')
        for model, hints in models:
            refs = hints['dependency_refs']
            seed = ' '.join('{{ ref(' + json.dumps(name) + ') }}' for name in refs)
            context = logical_dependency_context(workspace, seed, bindings, cli_vars={})
            plan = build_public_input_plan(None, bindings, context, requested_inputs=refs)
            row = {'task_id': task_id, 'model': model['name'], 'requested_inputs': refs,
                   'plan_status': plan['status'], 'reason': plan['reason']}
            if plan['status'] == 'ready':
                prepared = prepare_logical_inputs(specs, plan['definitions'], plan['requested_inputs'],
                    cache_directory=directory / model['name'], timeout_seconds=20)
                row.update(status=prepared['status'], reason=prepared['reason'], evidence=prepared['evidence'])
            else:
                row['status'] = 'unsupported'
            rows.append(row)
        if any(prep.digest(workspace / name) != sha for name, sha in lock.items()):
            raise ValueError('Original public inputs changed during preparation.')
        print(json.dumps({'task_id': task_id, 'models': [row for row in rows if row['task_id'] == task_id]}), flush=True)
    report = {'model_calls': 0, 'scorer_calls': 0, 'scorer_inputs_used_for_selection': False,
              'public_inputs_unchanged': True, 'counts': dict(Counter(row['status'] for row in rows)),
              'prepared_task_ids': sorted({row['task_id'] for row in rows if row['status'] == 'prepared'}),
              'scope': 'Input feasibility only, not full-task readiness or benchmark accuracy.', 'rows': rows}
    prep.write(output / 'report.json', report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))


if __name__ == '__main__':
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP in offline audit')):
        run()
