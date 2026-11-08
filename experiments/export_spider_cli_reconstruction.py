"""Publish closed reconstruction rows, without pretending they are recovered original R1."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import run_spider_cli_reconstruction as reconstruction
from eval_model_windows import public_accounting

formal = reconstruction.formal


def history(root):
    seen, superseded, manifests = set(), {}, []
    while root:
        root = root.resolve()
        if root in seen or len(seen) >= 16 or not root.is_relative_to(formal.ROOT / 'runs'):
            raise ValueError('Continuation history must be bounded, acyclic and inside the run workspace.')
        seen.add(root)
        path = root / 'manifest.json'
        plan = formal.read(path)
        manifests.append({'manifest_sha256': formal.digest(path), 'kind': plan['kind']})
        for row in plan.get('superseded_harness_attempts', []):
            superseded[(row['job_id'], row['original_summary_sha256'])] = row
        root = Path(plan['continuation_from']) if plan.get('continuation_from') else None
    return {'manifests': manifests, 'superseded_attempts': list(superseded.values())}


def export(root, output):
    if output.exists():
        raise ValueError('Use an immutable new checkpoint path.')
    plan = formal.read(root / 'manifest.json')
    if plan['kind'] != 'independent_missing_baseline_reconstruction_not_original_r1':
        raise ValueError('Only explicitly named independent reconstruction is supported.')
    path = root / 'finished.json'
    rows = formal.read(path) if path.exists() else plan.get('retained_valid_results', [])
    public, seen = [], set()
    for row in rows:
        identity = row['job_id']
        if identity in seen:
            raise ValueError('Duplicate tasks cannot be counted as independent outcomes.')
        seen.add(identity)
        if row.get('retained_from'):
            source = Path(row['retained_from'])
            expected = row['retained_source_sha256']
        else:
            source = root / 'jobs' / identity / 'summary.json'
            expected = row['summary_sha256']
        if not source.exists():
            if expected is not None:
                raise ValueError('A claimed closed summary is missing.')
            backend, task = identity.split('__', 1)
            public.append({'backend': backend, 'task_id': task, 'state': row['state'],
                           'quality_valid': False, 'score': None, 'summary_sha256': None})
            continue
        if formal.digest(source) != expected:
            raise ValueError('A closed result changed after admission.')
        data = formal.read(source)
        accounting = data.get('accounting')
        if accounting and (accounting['unclosed'] or accounting['starts'] != accounting['receipts']):
            raise ValueError('Unclosed inference cannot be published as a settled outcome.')
        score, record = data.get('score') or {}, data.get('record') or {}
        public.append({'backend': data['backend'], 'task_id': data['task_id'], 'state': data['state'],
            'quality_valid': data['quality_valid'], 'score': score,
            'model_calls': data.get('model_calls', 0), 'accounting': accounting,
            'reason': data.get('reason'), 'error_class': record.get('error_class'),
            'elapsed_seconds': record.get('elapsed_seconds'), 'changed_files': record.get('changed_files'),
            'retained_previous_valid_result': bool(row.get('retained_from')),
            'summary_sha256': expected,
            'candidate_sha256': {p.name: formal.digest(p) for p in
                (source.parent / 'submission' / data['task_id']).glob('*.duckdb')},
            'retained_edit_sha256': formal.read(source.parent / 'retained_edits.json')
                                   if (source.parent / 'retained_edits.json').exists() else None})
    by_backend = []
    for backend in plan['backends']:
        part = [row for row in public if row['backend'] == backend]
        correct = sum((row.get('score') or {}).get('correct', 0) for row in part if row['quality_valid'])
        by_backend.append({'backend': backend, 'fixed_tasks': 67, 'closed_attempts': len(part),
            'valid_outcomes': sum(row['quality_valid'] for row in part),
            'unscored_closed': sum(not row['quality_valid'] for row in part),
            'not_yet_closed': 67 - len(part),
            'submitted': sum((row.get('score') or {}).get('submitted', 0) for row in part),
            'correct': correct, 'fixed_cohort_accuracy': correct / 67})
    snapshot = formal.read(root / 'shared_quota.json')
    accounting_source = 'last_verified_broker_snapshot'
    state = formal.read(root / 'progress.json')
    closing_path = root / 'closing.json'
    if state.get('state') == 'closed' and closing_path.is_file():
        closing = formal.read(closing_path)
        if closing.get('closing_quota') is not None:
            snapshot = {'quota': closing['closing_quota'], 'checked_utc': closing['closed_utc']}
            accounting_source = 'controller_closing_quota'
    result = {'kind': plan['kind'], 'created_utc': datetime.now(timezone.utc).isoformat(),
        'model': plan['model'], 'source_manifest_sha256': formal.digest(root / 'manifest.json'),
        'original_r1_restored': False, 'original_scores_changed': False, 'model_calls_by_exporter': 0,
        'controller_state_snapshot': formal.read(root / 'progress.json'), 'by_backend': by_backend,
        'cli': {key: {k: v for k, v in item.items() if k != 'path'} for key, item in plan['cli'].items()},
        'runtime_sha256': plan['runtime_sha256'], 'maximum_actual_model_calls_per_task': 20,
        'automatic_paid_retry': False, 'attempt_history': history(root),
        'quota_guard_recovery_counts': plan.get('quota_guard_recovery_counts', {}),
        'quota_policy': {'poll_seconds': reconstruction.QUOTA_POLL_SECONDS,
                         'maximum_verified_cache_age_seconds': reconstruction.QUOTA_MAX_AGE_SECONDS,
                         'stale_admission_wait_seconds': 600, 'known_budget_or_auth_stop_is_immediate': True},
        'accounting': public_accounting(plan, snapshot['quota']), 'accounting_checked_utc': snapshot['checked_utc'],
        'accounting_snapshot_source': accounting_source,
        'comparison_limits': plan['comparison_limits'], 'outcomes': public,
        'interpretation': 'Partial fixed-cohort rates are not final scores. Superseded tool-less harness attempts '
                          'and separate probes stay in cumulative cost, not in this quality cohort.'}
    formal.write(output, result)
    print(json.dumps({'output': str(output), 'by_backend': by_backend, 'model_calls_by_exporter': 0}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    export(args.root.resolve(), args.output.resolve())
