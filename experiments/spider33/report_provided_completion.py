"""Join archived labels only after the public coverage policy was frozen.

This is a schema-only counterfactual, not execution or measured agent accuracy.
"""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
from run_portfolio_selection import read, write, digest


def score(value):
    if type(value) in {bool, int} and value in {0, 1}:
        return int(value)
    return None


def report(directory):
    directory = directory.resolve()
    frozen = directory / 'eligibility_manifest.json'
    manifest = read(frozen)
    if (manifest['denominator'] != 62 or len(manifest['tasks']) != 62
            or manifest['labels_read_for_eligibility'] is not False
            or digest(directory / 'audit.py') != manifest['audit_sha256']):
        raise ValueError('A valid unchanged public-only freeze is required.')
    frozen_hash = digest(frozen)
    cohort = ROOT / manifest['cohort']
    if digest(cohort) != manifest['cohort_sha256']:
        raise ValueError('Frozen cohort identities changed.')
    baseline_file = ROOT / 'runs/spider33_20261022/no_model_fixed62_r1/report.json'
    baseline = {row['task_id']: row for row in read(baseline_file)['rows']}
    enhanced = {row['task_id']: row for row in read(cohort)['rows'] if row['profile'] == 'enhanced'}
    rows = []
    for task in manifest['tasks']:
        identity = task['task_id']
        raw, previous = baseline[identity], enhanced[identity]
        if (not raw['source_unchanged'] or raw['source_sha256'] != task['source']['sha256']
                or digest(ROOT / task['source']['path']) != task['source']['sha256']):
            raise ValueError('Starting data changed.')
        for name, expected in task['public_file_hashes'].items():
            if digest(ROOT / name) != expected:
                raise ValueError('Public contract changed after freeze.')
        prior = score(previous['success']) if not previous.get('score_errors') else None
        selected = score(raw.get('score')) if task['eligible'] else prior
        rows.append({'task_id': identity, 'schema_eligible': task['eligible'],
            'missing_models': [row['name'] for row in task['missing_models']],
            'archived_enhanced': prior, 'unchanged_source_baseline': score(raw.get('score')),
            'policy_counterfactual': selected,
            'selected_route': 'unchanged_source' if task['eligible'] else 'archived_enhanced'})
    def counts(field):
        values = [row[field] for row in rows]
        return {'correct': values.count(1), 'incorrect': values.count(0), 'unknown': values.count(None),
                'denominator': 62}
    if digest(frozen) != frozen_hash:
        raise ValueError('Eligibility changed while joining labels.')
    result = {'kind': 'schema_only_archived_policy_counterfactual_not_fresh_or_executed',
        'model_calls': 0, 'api_cost_usd': 0, 'dbt_runs': 0, 'eligibility_manifest_sha256': frozen_hash,
        'eligible_tasks': [row['task_id'] for row in rows if row['schema_eligible']],
        'archived_enhanced': counts('archived_enhanced'), 'counterfactual': counts('policy_counterfactual'),
        'fresh_accuracy_verified': False, 'retrieval_execution_verified': False,
        'limitations': 'Only a candidate routing hypothesis: no view safety, typed snapshot, '
            'materialization or fresh generation is verified here. Unknown scorer outcomes are not zero. '
            'No formal score file changed; do not report this as achieved accuracy.', 'rows': rows}
    if (directory / 'report.json').exists():
        raise ValueError('Do not overwrite evidence.')
    write(directory / 'report.json', result)
    return {key: result[key] for key in ('eligible_tasks', 'archived_enhanced', 'counterfactual')}


if __name__ == '__main__':
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(report(args.directory)))
