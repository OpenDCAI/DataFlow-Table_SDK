"""Current same-task comparison, never a best-answer union or completed cohort claim."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import prepare_worklist_validation as prep
import summarize_worklist_continuation as continuation

ROOT = prep.ROOT
BASELINE = ROOT / 'runs/spider33_20261024/provided_validation_r2/fresh_report.json'


def compare(output):
    progress = continuation.summarize(output)
    original = prep.read(BASELINE)
    baseline = {row['task_id']: row for row in original['rows']}
    if len(baseline) != 62 or original['fixed_denominator'] != 62:
        raise ValueError('Full original fixed62 baseline required.')
    rows, excluded = [], []
    for candidate in progress['jobs']:
        if not continuation.valid_completed_outcome(candidate):
            continue
        old = baseline[candidate['task_id']]
        if (old.get('error_class') == 'infra_failure' or old.get('score_errors')
                or not old.get('source_provenance_verified') or not old.get('requests_within_limit')):
            excluded.append(candidate['task_id'])
            continue
        rows.append({'task_id': candidate['task_id'], 'baseline_correct': bool(old['success']),
            'candidate_correct': bool(candidate.get('score')), 'candidate_mechanism': candidate.get('delivery_mechanism'),
            'baseline_mechanism': old.get('delivery_mechanism')})
    return {'checked_utc': datetime.now(timezone.utc).isoformat(), 'fixed_denominator': 62,
        'candidate_scored_so_far': progress['official_scored'], 'candidate_correct_so_far': progress['confirmed_correct'],
        'paired_valid_completed_tasks': len(rows),
        'baseline_correct_on_paired_tasks': sum(row['baseline_correct'] for row in rows),
        'candidate_correct_on_paired_tasks': sum(row['candidate_correct'] for row in rows),
        'candidate_only_correct': [row['task_id'] for row in rows if row['candidate_correct'] and not row['baseline_correct']],
        'baseline_only_correct': [row['task_id'] for row in rows if row['baseline_correct'] and not row['candidate_correct']],
        'excluded_baseline_unscored': excluded, 'baseline_sha256': prep.digest(BASELINE),
        'excluded_candidate_infra': progress.get('completed_infra_failure_tasks', []),
        'observed_original_account_delta_usd': progress['observed_original_account_delta_usd'],
        'historical_answers_merged': False, 'cohort_gain_verified': False,
        'scope': 'Incomplete, completion-order subset; not a random sample, not a new whole-cohort score or causal estimate.',
        'rows': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = compare(args.run)
    prep.write(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
