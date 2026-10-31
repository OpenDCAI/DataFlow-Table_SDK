"""Offline, evidence-backed reconciliation of the closed worklist evaluation."""

import argparse
from collections import Counter
import json
from pathlib import Path

import audit_public_output_constraints as constraints
import compare_worklist_checkpoint as checkpoint
import prepare_worklist_validation as prep
import run_worklist_infra_recovery as recovery
import summarize_worklist_continuation as combined


def classify(row, summary=None, *, stop_receipt=False, stop_marker=False):
    result = {**row}
    error = (summary or {}).get('record', {}).get('error') or ''
    if ('"type": "evaluation_stopped"' in error
            and stop_receipt and stop_marker and row['state'] == 'completed'):
        result.update(state='budget_stopped_unscored', raw_error_class=row.get('error_class'),
                      error_class='budget_stop', score=None, submitted=0,
                      outcome_reason='Local budget gate rejected dispatch; not a model failure.')
    return result


def paired(jobs, baseline):
    old = {row['task_id']: row for row in baseline['rows']}
    if len(old) != 62 or set(old) != {row['task_id'] for row in jobs}:
        raise ValueError('The same fixed62 task identities are required.')
    pairs, excluded = [], []
    for row in jobs:
        if not combined.valid_completed_outcome(row):
            continue
        previous = old[row['task_id']]
        if (previous.get('error_class') == 'infra_failure' or previous.get('score_errors')
                or not previous.get('source_provenance_verified') or not previous.get('requests_within_limit')):
            excluded.append(row['task_id'])
            continue
        pairs.append({'task_id': row['task_id'], 'baseline_correct': bool(previous['success']),
                      'candidate_correct': bool(row.get('score')),
                      'baseline_elapsed_seconds': previous.get('elapsed_seconds'),
                      'candidate_elapsed_seconds': row.get('elapsed_seconds'),
                      'baseline_model_requests': previous.get('model_requests'),
                      'candidate_model_requests': row.get('model_requests')})
    efficiency = {}
    for metric in ('elapsed_seconds', 'model_requests'):
        covered = [row for row in pairs if row['baseline_' + metric] is not None
                   and row['candidate_' + metric] is not None]
        efficiency[metric] = {'covered_pairs': len(covered)}
        for version in ('baseline', 'candidate'):
            total = sum(row[version + '_' + metric] for row in covered)
            efficiency[metric].update({version + '_total': total,
                                       version + '_mean': total / len(covered) if covered else None})
    return {'valid_pairs': len(pairs), 'efficiency': efficiency,
            'baseline_correct': sum(row['baseline_correct'] for row in pairs),
            'candidate_correct': sum(row['candidate_correct'] for row in pairs),
            'candidate_only_correct': [row['task_id'] for row in pairs if row['candidate_correct'] and not row['baseline_correct']],
            'baseline_only_correct': [row['task_id'] for row in pairs if row['baseline_correct'] and not row['candidate_correct']],
            'excluded_baseline_unscored': excluded, 'rows': pairs}


def final_cost(initial, accounting):
    final = accounting.get('final')
    if not final or final['total_granted'] != initial['total_granted']:
        raise ValueError('A verified final account snapshot without top-up is required.')
    return {'observed_original_account_delta_usd': (initial['total_available'] - final['total_available']) / 500000,
            'latest_account_balance_usd': final['total_available'] / 500000,
            'accounting_checked_utc': accounting['checked_utc'],
            'scope': 'Observed original grant window, including interruptions and concurrent diagnostics; not a per-request invoice.'}


def request_policy_verified(row, summary):
    budget = summary['request_budget']
    if budget['limit'] == 20 and 0 <= budget['used'] <= 20:
        return True
    return (row.get('delivery_mechanism') == 'provided_input_only'
            and budget == {'used': 0, 'limit': 0} and summary['requests'] == 0)


def finalize(output):
    if not (output / 'exit.json').exists():
        raise ValueError('A closed recovery receipt is required; never finalize a live run.')
    base = prep.read(output / 'base_cohort.json')
    current = prep.read(output / 'paid_controller/progress.json')
    if current['state'] not in {'completed', 'circuit_stopped'} or current.get('workers_active'):
        raise ValueError('The paid queue must be terminal with no active workers.')
    selected = prep.read(output / 'authorization.json')['selected_task_ids']
    merged = recovery.merge(base, current, selected)
    roots = [output / 'paid_controller', *constraints.trial_roots(recovery.MAIN)]
    stops = prep.read(output / 'paid_spend_stop.json').get('stopped_trials', []) if (output / 'paid_spend_stop.json').exists() else []
    jobs = []
    for row in merged['jobs']:
        sources = [root / row['id'] / 'trial/summary.json' for root in roots
                   if (root / row['id'] / 'trial/summary.json').exists()]
        latest = sources[0] if sources else None
        summary = prep.read(latest) if latest else None
        if row['state'] == 'completed' and summary is None:
            raise ValueError('Completed task without an immutable summary: ' + row['task_id'])
        if summary and row['state'] == 'completed':
            if summary['task_id'] != row['task_id'] or summary['score']['correct'] != row['score']:
                raise ValueError('Summary and queue score disagree.')
            if not request_policy_verified(row, summary):
                raise ValueError('Shared model request policy changed.')
        audited = classify(row, summary, stop_receipt=row['id'] in stops,
                           stop_marker=bool(latest and (latest.parent / 'stop-requested').exists()))
        if latest:
            audited.update(summary_path=str(latest.relative_to(prep.ROOT)), summary_sha256=prep.digest(latest),
                           request_budget=summary.get('request_budget'),
                           elapsed_seconds=summary['record'].get('elapsed_seconds'),
                           model_requests=summary.get('requests'),
                           observed_error=summary.get('record', {}).get('error'))
        jobs.append(audited)
    valid = [row for row in jobs if combined.valid_completed_outcome(row)]
    raw_report = prep.read(output / 'combined_report.json')
    initial = prep.read(recovery.resume.ORIGINAL / 'paid_controller/progress.json')['initial_gateway_quota']
    report = {'fixed_denominator': 62, 'valid_outcomes': len(valid),
              'confirmed_correct': sum(row.get('score', 0) for row in valid),
              'submitted': sum(row.get('submitted', 0) for row in valid),
              'unscored': [{'task_id': row['task_id'], 'state': row['state'],
                            'error_class': row.get('error_class'), 'reason': row.get('observed_error')}
                           for row in jobs if row not in valid],
              'correct_by_mechanism': dict(Counter(row.get('delivery_mechanism', 'unknown') for row in valid if row.get('score'))),
              'paired': paired(jobs, prep.read(checkpoint.BASELINE)),
              'cost': final_cost(initial, prep.read(output / 'paid_controller/pilot_accounting.json')),
              'combined_requests_started': raw_report['combined_requests_started'],
              'combined_requests_completed': raw_report['combined_requests_completed'],
              'recovery_usage': raw_report['recovery_usage'],
              'original_budget_receipt_sha256': prep.digest(output / 'paid_spend_stop.json'),
              'raw_report_sha256': prep.digest(output / 'combined_report.json'),
              'historical_answers_merged': False, 'raw_evidence_modified': False,
              'new_model_calls': 0, 'entire_cohort_validated': len(valid) == 62, 'jobs': jobs}
    report['confirmed_correct_over_fixed62'] = report['confirmed_correct'] / 62
    report['usage'] = dict(Counter(base['old_usage_preserved']) + Counter(base['new_usage'])
                           + Counter(raw_report['recovery_usage']))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=recovery.OUTPUT)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = finalize(args.run)
    prep.write(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key not in {'jobs', 'paired'}}))
    print(json.dumps({key: value for key, value in report['paired'].items() if key != 'rows'}))
