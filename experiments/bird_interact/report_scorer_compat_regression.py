"""Close the full reference regression; never promote a live scorer by itself."""

import argparse
import hashlib
import json
from pathlib import Path

from runtime_common import now, read, write


def summarize(report, task_ids):
    rows = report['records']
    if (report.get('state') != 'finished' or report.get('real_model_calls') != 0
            or len(task_ids) != 300 or len(set(task_ids)) != 300
            or len(rows) != 300 or {r['task_id'] for r in rows} != set(task_ids)
            or any(r.get('kind') != 'reference' for r in rows)):
        raise ValueError('Exactly the completed fixed300 reference-only run is required')
    gains, losses = [], []
    counts = {'before': {}, 'after': {}}
    errors = []
    for row in rows:
        before, after = row['baseline_record'], row['record']
        if before['task_id'] != row['task_id'] or after['task_id'] != row['task_id']:
            raise ValueError('Reference identity mismatch')
        if after.get('error') or after.get('cleanup_error'):
            errors.append(row['task_id'])
        for phase in ('p1_passed', 'p2_passed'):
            old, new = before.get(phase) is True, after.get(phase) is True
            for label, value in (('before', old), ('after', new)):
                counts[label][phase] = counts[label].get(phase, 0) + value
            if old and not new:
                losses.append({'task_id': row['task_id'], 'phase': phase})
            if new and not old:
                gains.append({'task_id': row['task_id'], 'phase': phase})
    return {'completed_cases': 300, 'phase_counts': counts, 'phase_gains': gains, 'phase_losses': losses,
            'runtime_or_cleanup_errors': errors, 'all_previously_passing_phases_retained': not losses,
            'eligible_for_historical_submission_audit': not losses and not errors,
            'safe_to_auto_deploy': False, 'model_requests': 0,
            'scope': 'Reference execution regression only. Does not prove old agent feedback/grades are unchanged, model correctness improved, or that nondeterministic reference changes are caused by the compatibility fix.'}


def main(source, output):
    if output.exists():
        raise ValueError('Fresh report output required')
    plan, report, checks = read(source / 'plan.json'), read(source / 'report.json'), read(source / 'checks.json')
    if not plan.get('full_reference_only') or plan['saved_p1_checks'] != 0:
        raise ValueError('The full reference-only regression is required')
    module = Path(__file__).with_name('oracle_scorer_compat.py')
    if hashlib.sha256(module.read_bytes()).hexdigest() != plan['compat_source_sha256']:
        raise ValueError('Compatibility implementation changed since the execution')
    result = summarize(report, [r['task_id'] for r in checks])
    result.update(time_utc=now(), compat_source_sha256=plan['compat_source_sha256'],
                  input_report_sha256=hashlib.sha256((source / 'report.json').read_bytes()).hexdigest(),
                  scoring_data_sha256=plan['scoring_data_sha256'], source=str(source))
    write(output, result)
    print(json.dumps({key: result[key] for key in ('completed_cases', 'phase_counts', 'phase_losses',
                     'eligible_for_historical_submission_audit', 'safe_to_auto_deploy', 'model_requests')}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    main(args.source.resolve(), args.output.resolve())
