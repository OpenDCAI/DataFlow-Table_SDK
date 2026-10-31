"""Posthoc public-identity audit, without choosing targets or consulting gold."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath

from public_contract_fragments import public_fragments


def audit(cohort, public_root):
    rows = []
    for job in cohort['jobs']:
        if not job.get('valid_outcome'):
            continue
        workspace = public_root / 'examples' / job['task_id']
        fragments, errors = public_fragments(workspace)
        implementations = {path.stem for path in (workspace / 'models').rglob('*.sql')}
        trial = Path(job['segment']) / 'paid_controller' / job['id'] / 'trial'
        for path in sorted((trial / 'module-artifacts/module-requests').glob('*.json')):
            packet = json.loads(path.read_text(encoding='utf-8'))
            model_path = packet['model_path'].replace('\\', '/')
            name = PurePosixPath(model_path).stem
            context = json.loads(packet['semantic_context'])
            declared = name in fragments
            existing = name in implementations
            classification = ('declared_public_model' if declared else 'existing_public_sql_without_contract'
                              if existing else 'new_model_identity')
            rows.append({'task_id': job['task_id'], 'model_path': model_path,
                'classification': classification, 'has_original_public_declaration': declared,
                'has_original_public_sql': existing,
                'public_declared_model_count': len(fragments),
                'public_metadata_parse_errors': errors,
                'received_public_contract': bool(context.get('public_model_contract')),
                'received_required_columns': packet.get('required_columns'),
                'snapshot_sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    new = [r for r in rows if r['classification'] == 'new_model_identity']
    return {'kind': 'posthoc_public_identity_observation_not_quality_verdict',
        'fixed_denominator': cohort['fixed_denominator'], 'valid_jobs_at_snapshot': cohort['valid_outcomes'],
        'module_requests_observed': len(rows), 'counts': dict(Counter(r['classification'] for r in rows)),
        'tasks_with_new_identities': sorted({r['task_id'] for r in new}),
        'new_identity_with_existing_public_contract_tasks': sorted({r['task_id'] for r in new if r['public_declared_model_count']}),
        'model_calls': 0, 'gold_used': False, 'predictions_modified': False,
        'interpretation': 'New helpers can be legitimate. These counts alone do not establish incorrect target selection.',
        'rows': rows}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--public-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError('A fresh diagnostic output is required')
    cohort = json.loads(args.cohort.read_text(encoding='utf-8'))
    result = audit(cohort, args.public_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k != 'rows'}))


if __name__ == '__main__':
    main()
