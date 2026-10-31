"""Verify four saved diagnostic requests without HTTP or model calls."""

import argparse
from collections import Counter
import json
from pathlib import Path

from run_portfolio_selection import read, digest, write


def lines(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def audit(output):
    manifest = read(output / 'experiment_manifest.json')
    starts = lines(output / 'attempt-starts/judge.jsonl')
    ends = lines(output / 'usage-ledger/judge.jsonl')
    start_ids = [row['attempt_id'] for row in starts]
    end_ids = [row['attempt_id'] for row in ends]
    if len(set(start_ids)) != len(start_ids) or len(set(end_ids)) != len(end_ids) or set(start_ids) != set(end_ids):
        raise ValueError('Every unique request needs exactly one terminal record.')
    if len(starts) > 4 or any(count != 1 for count in Counter(row['task'] for row in starts).values()):
        raise ValueError('The four-call/no-retry limit was violated.')
    for file, expected in {**manifest['source_hashes'], **manifest['runtime_hashes']}.items():
        if digest(Path(file)) != expected:
            raise ValueError('Recorded source/runtime drift.')
    for row in starts:
        file = (output / row['request_snapshot']['path']).resolve()
        if not file.is_relative_to(output.resolve()) or digest(file) != row['request_snapshot']['sha256']:
            raise ValueError('Actual HTTP request body changed.')
        payload = read(file)
        if any(name in json.dumps(payload) for name in ('selected_route', 'default_correct', 'correct_selected', 'historical_score')):
            raise ValueError('Private report field entered a judge request.')
    report = read(output / 'diagnostic_report.json')
    result = {'requests_started': len(starts), 'requests_completed': len(ends),
        'http_errors': sum(row.get('http_status') != 200 for row in ends),
        'unknown_usage': sum(not row.get('usage_known') for row in ends),
        'input_tokens': sum((row.get('usage') or {}).get('prompt_tokens', 0) for row in ends),
        'output_tokens': sum((row.get('usage') or {}).get('completion_tokens', 0) for row in ends),
        'actual_request_hashes_verified': len(starts), 'source_runtime_hashes_verified': True,
        'correct_selected': report['correct_selected'],
        'correct_default_same_tasks': sum(row['default_correct'] for row in report['rows']),
        'rescues': sum(row['correct'] and not row['default_correct'] for row in report['rows']),
        'regressions': sum(not row['correct'] and row['default_correct'] for row in report['rows']),
        'observed_account_delta_usd': read(output / 'billing.json')['observed_account_delta_usd'],
        'benchmark_accuracy_verified': False, 'promoted_to_default': False, 'model_calls_for_audit': 0}
    write(output / 'terminal_audit.json', result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    print(json.dumps(audit(parser.parse_args().output.resolve())))
