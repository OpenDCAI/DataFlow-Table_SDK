"""Zero-model replay of saved SQL against public inputs; scores are audit labels only."""

import json
from pathlib import Path

from tableflow_bench.extraction.hdrbench import load_case, build_datasource_specs
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.extraction.core.semantic_observations import activity_review_reasons


ROOT = Path(__file__).resolve().parents[1]


def main():
    rows = []
    for root in (ROOT / 'runs/upgrade_crossbench_20261029_r2', ROOT / 'runs/upgrade_crossbench_20261029_r6'):
        for outcome in json.loads((root / 'finished.json').read_text(encoding='utf-8')):
            if outcome['kind'] != 'light' or outcome['arm'] != 'adaptive_evidence' or not outcome.get('valid'):
                continue
            record = json.loads((root / 'jobs' / outcome['id'] / 'product_result.json').read_text(encoding='utf-8'))
            identity, level = outcome['task'].split('/')
            case = load_case(ROOT / 'packages/tableflow-bench/extraction/data/hdrbench_baseline15' / identity / 'variants/A', level)
            sql = record.get('last_sql') or ''
            if not sql:
                rows.append({'task': outcome['task'], 'previous_correct': outcome['correct'],
                             'previous_escalated': outcome['escalated'], 'status': 'no_saved_sql'})
                continue
            # The original gold CSV/SQL are deliberately not passed to the runtime.
            core = CoreToolContext(question=case['question'], datasource_specs=build_datasource_specs(case),
                required_columns=case['deliverable_spec'].get('required_columns') or [], semantic_observation_mode='review')
            core.execute_sql(sql)
            current = {'last_sql': sql, 'sql_history': core.sql_history}
            observations = (core.sql_history[-1].get('result_quality') or {}).get('semantic_observations') or {}
            rows.append({'task': outcome['task'], 'previous_correct': outcome['correct'],
                'previous_escalated': outcome['escalated'], 'new_review': bool(activity_review_reasons(current)),
                'observations': observations, 'status': 'replayed', 'actual_model_calls': 0})
    missed = [row for row in rows if not row['previous_correct'] and not row['previous_escalated']]
    result = {'actual_model_calls': 0, 'replay_is_not_new_accuracy': True,
        'valid_saved_tasks': len(rows), 'wrong_previously_unrepaired': len(missed),
        'newly_reviewable_wrong': [row['task'] for row in missed if row.get('new_review')],
        'newly_reviewable_previously_correct': [row['task'] for row in rows if row['previous_correct'] and row.get('new_review')],
        'rows': rows}
    output = ROOT / 'runs/repair_gap_iteration_20261029_r1'
    output.mkdir(parents=True, exist_ok=True)
    (output / 'public_only_replay.json').write_text(json.dumps(result, indent=2, default=str), encoding='utf-8')
    print(json.dumps({key: value for key, value in result.items() if key != 'rows'}))


if __name__ == '__main__':
    main()
