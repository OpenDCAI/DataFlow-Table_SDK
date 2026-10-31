"""Measure public calculation retrieval coverage on the fixed input cohort, not scores."""

from collections import Counter
import json
from unittest.mock import patch

import prepare_worklist_validation as prep
from public_model_worklist import worklist
from worklist_calculation_context import snapshot_supplied_calculations
from tableflow.extraction import rank_calculation_definitions


def run():
    output = prep.ROOT / 'runs/spider33_20261026/calculation_context_coverage_r1.json'
    if output.exists():
        raise ValueError('Do not overwrite a prior audit.')
    locks = prep.read(prep.ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3/public_input_lock.json')
    rows = []
    for task_id, lock in sorted(locks.items()):
        workspace = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task_id
        planned = worklist(workspace)
        definitions, reason = snapshot_supplied_calculations(workspace)
        if any(lock.get(row['path']) != row['source_sha256'] for row in definitions):
            raise ValueError('Retrieved definition is not an unchanged original public input.')
        for model in planned.get('models', []):
            if lock.get(model['schema_path']) != model['schema_sha256']:
                raise ValueError('Original public contract changed.')
            packet = rank_calculation_definitions(model['description'], model['column_names'], definitions,
                excluded_names=[row['name'] for row in planned['models']])
            rows.append({'task_id': task_id, 'model': model['name'], 'snapshot_reason': reason,
                'selected_characters': packet['encoded_characters'], 'matching_candidates': packet['matching_document_count'],
                'sources': [{key: value for key, value in row.items() if key != 'sql'} for row in packet['documents']]})
    report = {'model_calls': 0, 'scorer_calls': 0, 'labels_used_to_select_definitions': False,
        'input_cohort_tasks': len(locks), 'models': len(rows),
        'models_with_reference': sum(bool(row['sources']) for row in rows),
        'tasks_with_reference': sorted({row['task_id'] for row in rows if row['sources']}),
        'maximum_selected_characters': max((row['selected_characters'] for row in rows), default=0),
        'snapshot_abstentions': dict(Counter(row['snapshot_reason'] for row in rows if row['snapshot_reason'])),
        'ranking_source_sha256': prep.digest(prep.ROOT / 'src/tableflow/extraction/core/context_retrieval.py'),
        'scope': 'Explicit-interface coverage only, not execution success, correctness or new benchmark accuracy.', 'rows': rows}
    prep.write(output, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))


if __name__ == '__main__':
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')):
        run()
