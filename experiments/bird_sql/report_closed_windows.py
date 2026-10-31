"""Reconcile this day's three closed, non-overlapping diagnostic windows."""

import argparse
from collections import Counter
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WINDOWS = [
    ('bird_paired33', ROOT / 'runs/bird_sql_20261026/source_pair_r2', 'recovery02_closed.json',
     'observed_account_movement_usd', 'latest_account_snapshot_usd'),
    ('spider_calculation_pair', ROOT / 'runs/spider33_20261026/f1001_calculation_context_pair_r2',
     'paid_execution/report.json', 'observed_account_delta_usd', 'last_account_snapshot_usd'),
    ('spider_ordering_pair', ROOT / 'runs/spider33_20261026/f1001_ordering_context_pair_r1',
     'paid_execution/report.json', 'observed_account_delta_usd', 'last_account_snapshot_usd'),
]


def rows(folder, name):
    return [json.loads(line) for path in folder.rglob(name + '/*.jsonl')
            for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def reconcile():
    windows, all_starts, all_terminals = [], Counter(), Counter()
    for label, root, report_file, cost_field, balance_field in WINDOWS:
        report = json.loads((root / report_file).read_text())
        if report['state'] != 'completed':
            raise ValueError('Only fully closed observation windows may be aggregated.')
        starts, terminals = rows(root / 'trials', 'attempt-starts'), rows(root / 'trials', 'usage-ledger')
        start_ids, terminal_ids = Counter(row['attempt_id'] for row in starts), Counter(row['attempt_id'] for row in terminals)
        all_starts.update(start_ids)
        all_terminals.update(terminal_ids)
        if start_ids != terminal_ids or any(count != 1 for count in start_ids.values()):
            raise ValueError('Unmatched or duplicated request IDs in ' + label)
        known = [row for row in terminals if row.get('usage_known')]
        windows.append({'window': label, 'directory': str(root.relative_to(ROOT)),
            'requests': len(starts), 'terminal_receipts': len(terminals), 'unknown_usage': len(terminals) - len(known),
            'known_input_tokens': sum((row['usage'].get('prompt_tokens') or row['usage'].get('input_tokens') or 0) for row in known),
            'known_output_tokens': sum((row['usage'].get('completion_tokens') or row['usage'].get('output_tokens') or 0) for row in known),
            'observed_account_movement_usd': report[cost_field], 'closing_balance_usd': report[balance_field]})
    if all_starts != all_terminals or any(count != 1 for count in all_starts.values()):
        raise ValueError('Cross-window request ID collision.')
    first = windows[0]['closing_balance_usd'] + windows[0]['observed_account_movement_usd']
    last = windows[-1]['closing_balance_usd']
    total = sum(row['observed_account_movement_usd'] for row in windows)
    if abs((first - last) - total) > 0.000002:
        raise ValueError('Closed account windows do not reconcile; investigate before reporting a total.')
    return {'windows': windows, 'requests': len(all_starts), 'terminal_receipts': len(all_terminals),
        'unknown_usage': sum(row['unknown_usage'] for row in windows), 'observed_account_movement_usd': round(total, 6),
        'opening_balance_usd': round(first, 6), 'closing_balance_usd': last,
        'scope': 'Only these three closed windows, not lifetime spending or the new fixed62 run. '
                 'Endpoint movement is not an invoice; unknown usage or delayed posting is not zero cost.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = reconcile()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result))
