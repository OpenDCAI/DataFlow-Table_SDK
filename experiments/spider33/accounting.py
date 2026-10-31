"""Cumulative request ledger plus non-additive account-quota reconciliation."""

from datetime import datetime, timezone
import json
from pathlib import Path


RUNS = Path(__file__).resolve().parents[2] / 'runs'
ROOT = RUNS / 'spider33_20261022'


def main():
    starts, ends, snapshots = {}, {}, []
    roots = sorted(path for path in RUNS.glob('spider33_20*') if path.is_dir())
    for file in (file for root in roots for file in root.rglob('*.jsonl')):
        if file.parent.name not in {'attempt-starts', 'usage-ledger'}:
            continue
        for index, line in enumerate(file.read_text(encoding='utf-8').splitlines()):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            key = row.get('attempt_id') or f'{file}:{index}'
            target = starts if file.parent.name == 'attempt-starts' else ends
            if key in target:
                raise ValueError('Duplicate attempt identity; do not silently double-count.')
            target[key] = row
    for file in (file for root in roots for file in root.rglob('quota_checks.jsonl')):
        for line in file.read_text(encoding='utf-8').splitlines():
            row = json.loads(line)
            if row.get('quota'):
                snapshots.append({'time': row['checked_utc'], 'quota': row['quota'], 'source': str(file)})
    for file in (file for root in roots for file in root.rglob('pilot_accounting.json')):
        row = json.loads(file.read_text(encoding='utf-8'))
        if row.get('final'):
            snapshots.append({'time': row.get('checked_utc') or datetime.fromtimestamp(file.stat().st_mtime, timezone.utc).isoformat(),
                              'quota': row['final'], 'source': str(file)})
    snapshots.sort(key=lambda row: datetime.fromisoformat(row['time']))
    input_tokens, output_tokens, cached = 0, 0, 0
    for row in ends.values():
        usage = row.get('usage') or {}
        input_tokens += int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
        output_tokens += int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
        cached += int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
    result = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'ledger_roots': [str(root) for root in roots],
              'requests_started': len(starts),
              'requests_completed': len(ends), 'unfinished_request_ids': sorted(set(starts) - set(ends)),
              'http_errors': sum(row.get('http_status') != 200 for row in ends.values()),
              'unknown_usage_responses': sum(not row.get('usage_known') for row in ends.values()),
              'input_tokens': input_tokens, 'output_tokens': output_tokens, 'cached_input_tokens': cached,
              'per_request_dollar_prices_verified': False, 'per_request_dollar_cost': None,
              'concurrent_pilot_account_deltas_are_not_summed': True}
    if snapshots:
        first, latest = snapshots[0], snapshots[-1]
        delta = first['quota']['total_available'] - latest['quota']['total_available']
        result.update(first_account_snapshot=first, latest_account_snapshot=latest,
                      observed_account_quota_delta=delta, observed_account_dollar_delta=delta / 500000,
                      account_conversion_basis='Previously observed 500000 quota units/USD, not a per-token invoice.')
    (ROOT / 'cumulative_accounting.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps({key: result.get(key) for key in ('requests_started', 'requests_completed',
        'http_errors', 'unknown_usage_responses', 'input_tokens', 'output_tokens', 'observed_account_dollar_delta')}))


if __name__ == '__main__':
    main()
