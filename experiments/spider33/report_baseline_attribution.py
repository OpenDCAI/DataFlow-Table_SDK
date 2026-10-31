"""Attribute archived model outcomes against a separately measured input baseline.

Does not create a candidate union or replace formal model scores. The only
additional score is a formerly timed-out original-input scorer run, without AI.
"""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def report():
    baseline_path = ROOT / 'runs/spider33_20261022/no_model_fixed62_r1/report.json'
    formal_path = ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'
    diagnostic = ROOT / 'runs/spider33_20261024/divvy_provided_original_r1'
    output = ROOT / 'runs/spider33_20261024/baseline_attribution_r1'
    if output.exists():
        raise ValueError('Fresh output required.')
    baseline, formal = read(baseline_path), read(formal_path)
    proof = read(diagnostic / 'report.json')
    events = [json.loads(line) for line in (diagnostic / 'events.jsonl').read_text(encoding='utf-8').splitlines()]
    if not (proof['state'] == 'completed' and proof['candidate'] == 'provided'
            and proof['memoized'] is False and proof['matching_rules_modified'] is False
            and proof['official_source_unchanged'] and proof['runtime_unchanged']
            and proof['model_calls'] == 0):
        raise ValueError('Unmodified official scorer completion required.')
    endings = [event for event in events if event['event'] == 'matcher_end']
    integrity = [event for event in events if event['event'] == 'input_integrity']
    fingerprints = [event for event in events if event['event'] == 'input_fingerprints']
    if len(endings) != 1 or not integrity or integrity[-1]['unchanged'] is not True or len(fingerprints) != 1:
        raise ValueError('Complete scorer and input-integrity receipts required.')
    baseline_rows = {row['task_id']: dict(row) for row in baseline['rows']}
    if len(baseline_rows) != len(baseline['rows']) or len(baseline_rows) != 62:
        raise ValueError('Exactly 62 unique baseline tasks required.')
    row = baseline_rows['divvy001']
    if row['score'] is not None:
        raise ValueError('Only the originally unknown baseline may be resolved.')
    source = Path(row['database'])
    relative = str(source.relative_to(ROOT / 'external/spider2-upstream/spider2-dbt'))
    if fingerprints[0]['sha256'][relative] != row['source_sha256']:
        raise ValueError('The provided input differs from the original baseline.')
    row['score'] = endings[0]['score']
    correct = {task for task, item in baseline_rows.items() if item['score'] == 1}
    unknown = {task for task, item in baseline_rows.items() if item['score'] is None}
    if unknown:
        raise ValueError('Unresolved baseline scores must not be silently filled.')
    profiles = {}
    for name in ['control', 'enhanced']:
        rows = [item for item in formal['rows'] if item['profile'] == name]
        if len(rows) != 62 or {item['task_id'] for item in rows} != set(baseline_rows):
            raise ValueError('Identical complete model/baseline cohorts required.')
        model_correct = {item['task_id'] for item in rows if item['success'] == 1}
        profiles[name] = {'correct': len(model_correct), 'accuracy': len(model_correct) / 62,
            'also_passed_without_models': sorted(model_correct & correct),
            'failed_without_models_passed_after_model_workflow': sorted(model_correct - correct),
            'passed_without_models_failed_after_model_workflow': sorted(correct - model_correct)}
    result = {'denominator': 62, 'no_model_baseline_correct': len(correct),
        'no_model_baseline_accuracy': len(correct) / 62, 'no_model_baseline_unknown': 0,
        'no_model_baseline_correct_ids': sorted(correct), 'archived_profiles': profiles,
        'diagnostic_model_calls': 0, 'diagnostic_api_cost_usd': 0,
        'fresh_improved_cohort_run': False, 'historical_scores_modified': False,
        'interpretation': 'Attribution of existing results only; not a new model score or proof of SQL reasoning.',
        'sources': {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in [baseline_path, formal_path, diagnostic / 'report.json', diagnostic / 'events.jsonl']}}
    output.mkdir(parents=True)
    (output / 'report.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'baseline': f'{len(correct)}/62', 'archived_model_scores_unchanged': True,
                      'model_calls': 0}))


if __name__ == '__main__':
    report()
