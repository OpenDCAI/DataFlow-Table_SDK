"""Summarize the closed authorized diagnostic without generating or rescoring SQL."""

import argparse
from collections import Counter
import json
from pathlib import Path

import prepare_worklist_validation as prep
import launch_public_contract_pair as launch


def summarize(output):
    authorization = prep.read(output / 'paid_authorization.json')
    if not authorization.get('task_id') or not authorization.get('approval_question_id'):
        raise ValueError('Recorded task identity and authorization required.')
    terminal = prep.read(output / 'terminal_accounting_audit.json')
    paid = prep.read(output / 'paid_execution/report.json')
    if paid['state'] == 'running':
        raise ValueError('Wait for actual paid supervisor closure, not a stale sample.')
    rows = []
    ledger = {row['arm']: row for row in terminal['arms']}
    for arm in launch.prepared.ARMS:
        trial = output / 'trials' / arm
        summary = trial / 'summary.json'
        row = {'arm': arm, 'accounting': ledger[arm], 'valid_outcome': False,
               'incomplete_usage_attempts': len(ledger[arm]['unfinished_attempt_ids']) + ledger[arm]['unknown_usage']}
        if summary.exists():
            data = prep.read(summary)
            if data.get('task_id') != authorization['task_id']:
                raise ValueError('Trial task identity differs from its authorization.')
            record = data['record']
            calls = record.get('metadata', {}).get('extraction_module_calls', [])
            job = next((item for item in paid['jobs'] if item['arm'] == arm), {})
            valid = (job.get('state') == 'completed' and not ledger[arm]['unfinished_attempt_ids']
                and not ledger[arm]['unknown_usage'] and not ledger[arm]['http_errors']
                and not ledger[arm]['step_limit_exceeded'] and not ledger[arm]['duplicate_or_cross_arm_ids']
                and not ledger[arm]['unmatched_terminal_ids'] and data['request_budget']['limit'] == 20
                and data['request_budget']['used'] <= 20 and record.get('error_class') != 'infra_failure'
                and not any(item.get('error') for item in data['score'].get('rows', [])))
            checks = [item.get('output_contract_validation') for item in calls
                      if item.get('output_contract_validation')]
            evidence = [item['output_contract_repair_evidence'] for item in calls
                        if item.get('output_contract_repair_evidence')]
            feedback_events = [action for action in record.get('metadata', {}).get('last_actions', [])
                               if action.get('response', {}).get('output_contract_repair_evidence')]
            row.update(valid_outcome=valid, submitted=data['score']['submitted'], correct=data['score']['correct'],
                elapsed_seconds=record['elapsed_seconds'], request_budget=data['request_budget'],
                token_usage=data['usage'], error_class=record.get('error_class'), error=record.get('error'),
                module_calls=len(calls), contract_statuses=dict(Counter(item['status'] for item in checks)),
                rejected_candidate_packets=len(evidence), rejected_feedback_events=len(feedback_events),
                candidate_sql_characters_forwarded=sum(item.get('candidate_sql_characters', 0)
                    for item in evidence if item.get('candidate_sql_included')),
                contract_violations=[item.get('violations', []) for item in checks if item.get('violations')],
                summary_sha256=prep.digest(summary))
        rows.append(row)
    comparison = None
    if all(row['valid_outcome'] for row in rows):
        off, on = rows
        comparison = {'off_correct': off['correct'], 'on_correct': on['correct'],
                      'candidate_constraint_path_exercised': bool(on['contract_statuses']),
                      'candidate_rejected_feedback_exercised': on['rejected_feedback_events'] > 0,
                      'scope': 'One known-failure diagnostic, not causal proof or a whole-cohort score.'}
    return {'state': paid['state'], 'task_id': authorization['task_id'],
        'approval_question_id': authorization['approval_question_id'], 'rows': rows, 'comparison': comparison,
        'observed_account_delta_usd': paid.get('observed_account_delta_usd'),
        'last_account_snapshot_usd': paid.get('last_account_snapshot_usd'),
        'account_scope': 'Observed diagnostic account movement, not a verified per-request invoice or hard cap.',
        'requests_started': terminal['requests_started'], 'requests_completed': terminal['requests_completed'],
        'missing_terminal_receipts': sum(len(row['unfinished_attempt_ids']) for row in terminal['arms']),
        'incomplete_usage_attempts': sum(row['incomplete_usage_attempts'] for row in rows),
        'new_model_calls_for_summarization': 0, 'automatic_expansion': False,
        'historical_answers_merged': False, 'whole_cohort_accuracy_updated': False,
        'supervisor_runtime_unchanged': terminal['supervisor_unchanged'],
        'raw_accounting_sha256': prep.digest(output / 'terminal_accounting_audit.json'),
        'paid_report_sha256': prep.digest(output / 'paid_execution/report.json')}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=launch.OUTPUT)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = summarize(args.run)
    prep.write(args.output, report)
    print(json.dumps(report))
