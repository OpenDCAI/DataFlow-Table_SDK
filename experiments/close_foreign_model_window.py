"""Close a locally exclusive account window without resetting either model's origin."""

import argparse
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time

import psutil

import audit_evaluation_spend as inventory
from eval_model_windows import attach_evidence, observed_plan_spend
import run_claude_our_formal as formal


def live_evaluation_processes():
    patterns = re.compile(r'(?:probe_cli_step_budget|probe_spider_native_tools|run_spider_cli_reconstruction|'
                          r'run_bird_protocol_probe|resume_spider_formal|'
                          r'resume_bird_formal|run_our_model_formal|run_auto_model_repeats|'
                          r'run_spider2_module_paired|run_trial|agent_job|run_comparison)\.py', re.I)
    found = []
    for process in psutil.process_iter(['pid', 'name', 'cmdline']):
        if process.info['pid'] == os.getpid():
            continue
        try:
            name = (process.info['name'] or '').lower()
            command = ' '.join(process.info['cmdline'] or [])
            if ((('python' in name or name == 'wsl.exe') and patterns.search(command))
                    or (name in ('claude.exe', 'codex.exe') and
                        any(marker in command for marker in ('cli-runtime-codex', 'claude-2.1.226-verified')))):
                found.append({'pid': process.pid, 'name': process.info['name']})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            raise RuntimeError('Cannot verify whether an evaluation process is live.')
    return found


def source(path, field):
    path = path.resolve(strict=True)
    return {'path': path.relative_to(formal.ROOT).as_posix(), 'sha256': formal.digest(path), 'field': field}


def build_evidence(previous, opening_path, closing_path, request_inventory, foreign_model, rows, end):
    evidence = copy.deepcopy(previous)
    opening, closing = formal.read(opening_path), formal.read(closing_path)
    start = opening['created_utc']
    if foreign_model == previous['model'] or not rows or any(r['model'] != foreign_model for r in rows):
        raise ValueError('A nonempty, single foreign-model request interval is required.')
    if any(not r['start_present'] or r['conflicting_event'] for r in rows):
        raise ValueError('Missing starts or conflicting copied journals prevent model attribution.')
    evidence['foreign_windows'].append({
        'model': foreign_model, 'opening_quota': opening['closing_quota'],
        'closing_quota': closing['closing_quota'],
        'opening_source': source(opening_path, 'closing_quota'),
        'closing_source': source(closing_path, 'closing_quota'),
        'start_utc': start, 'end_utc': end,
        'request_inventory': {key: value for key, value in source(request_inventory, '').items() if key != 'field'},
        'local_request_count': len(rows),
    })
    evidence['limitations'] = ('Only locally evidenced, closed foreign-model windows are excluded; '
        'unknown receipt usage remains included in account movement. No claim of external-key exclusivity '
        'or completeness of provider billing history; no origin or authorization reset.')
    return evidence


def close(output, previous_path, opening_path, foreign_model):
    if output.exists() or live_evaluation_processes():
        raise ValueError('Fresh output and no live evaluation processes are required.')
    previous = formal.read(previous_path)
    original = {'model': previous['model'], 'opening_quota': previous['original_opening_quota'],
                'observed_stop_usd': previous['authorized_stop_account_units'],
                'reserve_usd': previous['physical_reserve_account_units']}
    attach_evidence(original, previous_path)
    formal.common.credentials()
    before = formal.query_quota()
    time.sleep(5)
    after = formal.query_quota()
    if before != after or live_evaluation_processes():
        raise RuntimeError('Account movement or live workers prevent closing this window.')
    end = datetime.now(timezone.utc).isoformat()
    output.mkdir(parents=True)
    snapshot_path = output / 'closing_snapshot.json'
    formal.write(snapshot_path, {'kind': 'closed_locally_exclusive_foreign_model_window',
        'created_utc': end, 'closing_quota': after, 'previous_quota': before,
        'local_live_evaluation_processes': [], 'read_only_settlement_check_seconds': 5,
        'model_calls_by_closer': 0, 'original_financial_origin_reset': False,
        'scope': 'Local process and stable counter checks; not a provider invoice or proof of no delayed charges.'})
    start = inventory.stamp(formal.read(opening_path)['created_utc'])
    inventory.run(output / 'inventory', start, inventory.stamp(end), fetch_billing=False)
    with (output / 'inventory/requests.csv').open(encoding='utf-8-sig', newline='') as handle:
        import csv
        rows = list(csv.DictReader(handle))
    # CSV boolean cells are explicit strings; never treat "False" as truthy.
    for row in rows:
        row['start_present'] = row['start_present'] == 'True'
        row['conflicting_event'] = row['conflicting_event'] == 'True'
    evidence = build_evidence(previous, opening_path, snapshot_path, output / 'inventory/requests.csv',
                              foreign_model, rows, end)
    evidence_path = output / 'accounting_evidence.json'
    formal.write(evidence_path, evidence)
    verified = attach_evidence(original, evidence_path)
    debit = observed_plan_spend(verified, after)
    formal.write(output / 'summary.json', {'model': previous['model'], 'foreign_model': foreign_model,
        'original_opening_quota': original['opening_quota'], 'model_cycle_station_units': debit,
        'remaining_original_allowance': max(0, original['observed_stop_usd'] - debit),
        'physical_available_station_units': after['total_available'] / 500000,
        'local_requests': len(rows), 'model_calls_by_closer': 0,
        'accounting_evidence_sha256': formal.digest(evidence_path)})
    print(json.dumps(formal.read(output / 'summary.json')), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--previous-evidence', type=Path, required=True)
    parser.add_argument('--opening-source', type=Path, required=True)
    parser.add_argument('--foreign-model', required=True)
    args = parser.parse_args()
    close(args.output.resolve(), args.previous_evidence.resolve(), args.opening_source.resolve(), args.foreign_model)
