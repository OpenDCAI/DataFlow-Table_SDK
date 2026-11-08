"""Publish hash-linked CLI diagnostics without exposing raw requests or changing scores."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import run_claude_our_formal as formal
from eval_model_windows import attach_evidence, observed_plan_spend


def pilot(root):
    progress = formal.read(root / 'progress.json')
    summary_path = root / 'summary.json'
    plan_path = root / 'manifest.json'
    summary, plan = formal.read(summary_path), formal.read(plan_path)
    if (progress['state'] != 'closed' or summary['historical_results_changed'] is not False
            or summary['kind'] != 'independent_cli_deadline_diagnostic_not_formal'):
        raise ValueError('Only independently named, closed diagnostics may be published.')
    arms = []
    for row in summary['records']:
        directory = root / 'bird/trials' / row['policy'] / plan['task_ids'][0] / 'attempt-01'
        record_path = directory / 'record.json'
        if formal.digest(record_path) != row['record_sha256']:
            raise ValueError('Diagnostic record changed after closure.')
        report = row['accounting']
        if report['starts'] != report['receipts'] or report['unclosed'] or report['duplicate_ids']:
            raise ValueError('Unclosed or conflicting paid attempts require investigation before publication.')
        arms.append(row)
    return {'name': root.name, 'backend': summary['backend'], 'model': summary['model'],
            'task_ids': plan['task_ids'], 'cli_version': summary['cli_version'],
            'cli_executable_sha256': plan['executable_sha256'],
            'runtime_sha256': plan['inference_runtime_sha256'],
            'policies': plan['policies'], 'model_step_limit': summary['model_step_limit'],
            'arms': arms, 'finished_arms': len(arms), 'planned_arms': len(plan['policies']),
            'observed_shared_window_station_units': summary['observed_station_units'],
            'original_model_cycle_station_units_at_close': summary['original_model_cycle_station_units'],
            'manifest_sha256': formal.digest(plan_path), 'summary_sha256': formal.digest(summary_path)}


def accounting_window(root):
    evidence_path = root / 'accounting_evidence.json'
    evidence = formal.read(evidence_path)
    summary = formal.read(root / 'summary.json')
    snapshot = formal.read(root / 'closing_snapshot.json')
    plan = {'model': evidence['model'], 'opening_quota': evidence['original_opening_quota'],
            'observed_stop_usd': evidence['authorized_stop_account_units'],
            'reserve_usd': evidence['physical_reserve_account_units']}
    verified = attach_evidence(plan, evidence_path)
    if (formal.digest(evidence_path) != summary['accounting_evidence_sha256']
            or observed_plan_spend(verified, snapshot['closing_quota']) != summary['model_cycle_station_units']):
        raise ValueError('Closed accounting window no longer matches its verified sources.')
    inventory_summary = formal.read(root / 'inventory/summary.json')
    return {**summary, 'accounting_unit': 'numeric station balance units, not verified cash USD',
            'original_model_stop_station_units': plan['observed_stop_usd'],
            'physical_reserve_station_units': plan['reserve_usd'],
            'window_request_inventory_sha256': formal.digest(root / 'inventory/requests.csv'),
            'window_missing_receipts': inventory_summary['missing_receipts'],
            'window_by_model': inventory_summary['by_model'],
            'scope': 'All locally recorded later DS attempts, including unknown usage and failures, '
                     'excluded from GPT only as a closed foreign account window; not a new allowance.'}


def export(work, names, inventory, output, accounting=None):
    if output.exists():
        raise ValueError('Use a fresh public checkpoint, never replace a frozen report.')
    archive = formal.read(inventory)
    if any(row['state'] != 'tree_verified' for row in archive['refs']):
        raise ValueError('Unverified archive trees cannot establish a recovery search checkpoint.')
    result = {'kind': 'independent_cli_and_archive_checkpoint_not_formal_scores',
        'created_utc': datetime.now(timezone.utc).isoformat(), 'model_calls_by_exporter': 0,
        'original_scores_changed': False, 'pilots': [pilot(work / name) for name in names],
        'archive_inventory': archive, 'archive_inventory_sha256': formal.digest(inventory),
        'interpretation': [
            'Selected single-task diagnostics do not estimate benchmark accuracy or recover original R3 conditions.',
            'Shared account windows can overlap; their debits must not be added as independent invoices.',
            'Unknown usage is not free and stops further pilot admissions.',
            'A nonempty streamed response is not automatically a visible answer or a usable tool call.',
            'The reviewed adapter discarded streamed tool calls and usage on text-free replies; '
            'offline regression fixtures prove the generic defect. The truncated historical last response '
            'does not prove whether its unseen tail contained tools or a usage frame.',
            'Known remote tips were searched in results, evaluation_artifacts and docs; '
            'this is not a claim that all possible private artifacts or historical commits were searched.',
        ]}
    if accounting:
        result['closed_financial_window'] = accounting_window(accounting)
    formal.write(output, result)
    print(json.dumps({'output': str(output), 'pilots': len(result['pilots']), 'model_calls_by_exporter': 0}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--pilots', nargs='+', required=True)
    parser.add_argument('--archive-inventory', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--accounting-window', type=Path)
    args = parser.parse_args()
    export(args.work.resolve(), args.pilots, args.archive_inventory.resolve(), args.output.resolve(),
           args.accounting_window.resolve() if args.accounting_window else None)
