"""Decompose saved development runs without model calls or billing assumptions."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def mean(values) -> float | None:
    values = list(values)
    return statistics.mean(values) if values else None


def inspect_run(directory: Path) -> tuple[dict, dict]:
    history = read_rows(directory / 'records.jsonl')
    records = list({row['task']: row for row in history}.values())
    events = [row for path in sorted((directory / 'usage-ledger').glob('*.jsonl')) for row in read_rows(path)]
    count = len(records)
    elapsed = sum(row['elapsed_seconds'] for row in records)
    request_elapsed = sum(row['elapsed_seconds'] for row in events)
    phases = {}
    fast_by_task = {}
    for phase, rows in (
        ('fast', [e for e in events if e.get('tools') == 0]),
        ('repair', [e for e in events if e.get('tools', 0) > 0]),
    ):
        phases[phase] = {
            'requests': len(rows),
            'seconds_total': sum(row['elapsed_seconds'] for row in rows),
            'seconds_per_request': mean(row['elapsed_seconds'] for row in rows),
            'seconds_per_task': sum(row['elapsed_seconds'] for row in rows) / count if count else None,
            'input_tokens': sum((row.get('usage') or {}).get('prompt_tokens', 0) for row in rows),
            'output_tokens': sum((row.get('usage') or {}).get('completion_tokens', 0) for row in rows),
            'length_finishes': sum(row.get('finish_reason') == 'length' for row in rows),
        }
        if phase == 'fast':
            for row in sorted(rows, key=lambda row: row['time_utc']):
                fast_by_task.setdefault(row['task'], row)
    summary = {
        'run': directory.name, 'completed': count,
        'correct': sum(row['correct'] for row in records),
        'execution_success': sum(row['execution_success'] for row in records),
        'task_seconds_total': elapsed,
        'mean_task_seconds': elapsed / count if count else None,
        'request_seconds_total': request_elapsed,
        'non_request_seconds_residual': elapsed - request_elapsed,
        'mean_non_request_seconds': (elapsed - request_elapsed) / count if count else None,
        'request_time_share': request_elapsed / elapsed if elapsed else None,
        'phases': phases,
        'notes': [
            'Summed per-task durations, not wall-clock throughput. Requests overlap between workers.',
            'HTTP duration includes networking, upstream queueing/prefill/generation and response handling; those are not separately measured.',
            'All ledger attempts are retained. Residuals are interpretable for complete runs without orphaned attempts; inspect startup incidents separately.',
            'Input/output-matched comparisons are observational, not a randomized prompt ablation.',
        ],
    }
    return summary, fast_by_task


def compare_requests(reference: dict, candidate: dict) -> dict:
    pairs = []
    for task in sorted(reference.keys() & candidate.keys()):
        a, b = reference[task], candidate[task]
        ua, ub = a.get('usage') or {}, b.get('usage') or {}
        old_in, old_out = ua.get('prompt_tokens', 0), ua.get('completion_tokens', 0)
        if not old_in or not old_out:
            continue
        input_ratio = ub.get('prompt_tokens', 0) / old_in
        output_ratio = ub.get('completion_tokens', 0) / old_out
        if 2 / 3 <= input_ratio <= 1.5 and 2 / 3 <= output_ratio <= 1.5:
            pairs.append({
                'task': task, 'input_ratio': input_ratio, 'output_ratio': output_ratio,
                'reference_seconds': a['elapsed_seconds'], 'candidate_seconds': b['elapsed_seconds'],
            })
    return {
        'similar_token_pairs': len(pairs),
        'reference_mean_seconds': mean(row['reference_seconds'] for row in pairs),
        'candidate_mean_seconds': mean(row['candidate_seconds'] for row in pairs),
        'pairs': pairs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, action='append', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    summaries, requests = zip(*(inspect_run(path) for path in args.run))
    report = {
        'model_calls': 0, 'runs': summaries,
        'matched_first_requests_vs_reference': {
            path.name: compare_requests(requests[0], candidate)
            for path, candidate in zip(args.run[1:], requests[1:])
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({
        'output': str(args.output),
        'runs': summaries,
        'matched': {name: {k: v for k, v in result.items() if k != 'pairs'}
                    for name, result in report['matched_first_requests_vs_reference'].items()},
    }, indent=2))


if __name__ == '__main__':
    main()
