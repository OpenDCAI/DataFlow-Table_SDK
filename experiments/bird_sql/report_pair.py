"""Read-only paired BIRD-SQL reporting; never generates or selects answers."""

import argparse
from collections import Counter
import json
from pathlib import Path
import statistics


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def events(folder):
    rows, malformed = [], []
    for path in sorted(folder.glob('*.jsonl')):
        for line_number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                malformed.append({'file': str(path), 'line': line_number})
    return rows, malformed


def audit_task(folder):
    starts, start_errors = events(folder / 'attempt-starts')
    terminals, terminal_errors = events(folder / 'usage-ledger')
    start_ids = Counter(row.get('attempt_id') for row in starts)
    terminal_ids = Counter(row.get('attempt_id') for row in terminals)
    return {
        'starts': len(starts), 'terminals': len(terminals),
        'unmatched_start_ids': sorted(set(start_ids) - set(terminal_ids), key=str),
        'unmatched_terminal_ids': sorted(set(terminal_ids) - set(start_ids), key=str),
        'duplicate_ids': sorted({key for key, value in start_ids.items() if value > 1}
                                | {key for key, value in terminal_ids.items() if value > 1}, key=str),
        'missing_ids': start_ids.get(None, 0) + terminal_ids.get(None, 0),
        'unknown_usage': sum(not row.get('usage_known') for row in terminals),
        'http_errors': sum(row.get('http_status') != 200 for row in terminals),
        'malformed': start_errors + terminal_errors,
        'input_tokens': sum((row.get('usage') or {}).get('prompt_tokens') or 0 for row in terminals),
        'output_tokens': sum((row.get('usage') or {}).get('completion_tokens') or 0 for row in terminals),
        'cached_tokens': sum(((row.get('usage') or {}).get('prompt_tokens_details') or {}).get('cached_tokens') or 0
                             for row in terminals),
    }


def failure_kind(record):
    score = record.get('score') or {}
    if score.get('gold_status') != 'executed':
        return 'reference_unscored'
    if not record.get('entry_success'):
        return 'extraction_failed'
    if score.get('pred_status') != 'executed':
        return 'sql_' + str(score.get('pred_status', 'missing'))
    if score.get('ex') == 0:
        return 'executed_result_mismatch'
    return 'correct'


def summarize(root):
    plan = read(root / 'plan.json')
    recovery_states = sorted([*root.glob('recovery*_closed.json'), *root.glob('recovery*_progress.json')],
                             key=lambda path: (path.name.split('_')[0], path.name.endswith('_closed.json')), reverse=True)
    state_file = recovery_states[0] if recovery_states else next((root / name for name in (
        'continuation_closed.json', 'continuation_progress.json', 'closed.json', 'progress.json'
    ) if (root / name).exists()), None)
    state = read(state_file) if state_file else {}
    expected = {(arm, int(identity)) for arm, identity in plan['jobs']}
    records, audits, unexpected = {}, {}, []
    for path in sorted((root / 'trials').glob('*/*/record.json')):
        arm, identity = path.parent.parent.name, int(path.parent.name)
        record = read(path)
        if (arm, identity) not in expected or record.get('question_id') != identity:
            unexpected.append(str(path))
            continue
        records[arm, identity] = record
    # Include starts without a final record, so interrupted spend cannot disappear.
    for arm, identity in sorted(expected):
        folder = root / 'trials' / arm / str(identity)
        if folder.exists():
            audits[arm, identity] = audit_task(folder)
    finished = {(job['arm'], int(job['question_id'])): job for job in state.get('finished', [])}
    exclusions = {}
    for key in expected:
        audit, job = audits.get(key, {}), finished.get(key, {})
        reasons = []
        if audit.get('unknown_usage') or audit.get('http_errors'):
            reasons.append('transport_error_or_unknown_usage')
        if job.get('returncode') or job.get('watchdog') or job.get('infrastructure_failure'):
            reasons.append('infrastructure_process_outcome')
        if key in finished and key not in records:
            reasons.append('missing_final_record')
        if key in records and records[key].get('score', {}).get('ex') is None:
            reasons.append('reference_unscored')
        if reasons:
            exclusions[key] = reasons
    arms = {}
    for arm in sorted({arm for arm, _ in expected}):
        rows = [record for (name, _), record in records.items() if name == arm]
        ledgers = [audit for (name, _), audit in audits.items() if name == arm]
        valid = [row for row in rows if row.get('score', {}).get('ex') is not None]
        quality_rows = [row for (name, identity), row in records.items()
                        if name == arm and (name, identity) not in exclusions
                        and row.get('score', {}).get('ex') is not None]
        quality_times = [row['seconds'] for row in quality_rows if isinstance(row.get('seconds'), (int, float))]
        times = [row['seconds'] for row in rows if isinstance(row.get('seconds'), (int, float))]
        correct = sum(row['score']['ex'] == 1 for row in valid)
        arms[arm] = {
            'planned': sum(name == arm for name, _ in expected), 'finished': len(rows),
            'sqlite_scored': len(valid), 'sqlite_correct': correct,
            'sqlite_ex_completed': correct / len(valid) if valid else None,
            'quality_valid_outcomes': len(quality_rows),
            'quality_exclusions': sum(name == arm for name, _ in exclusions),
            'quality_sqlite_correct': sum(row['score']['ex'] == 1 for row in quality_rows),
            'quality_returned_correct': sum(row.get('entry_success') and row.get('returned_table_match') == 1
                                           for row in quality_rows),
            'quality_seconds_mean': statistics.mean(quality_times) if quality_times else None,
            'quality_seconds_median': statistics.median(quality_times) if quality_times else None,
            'entry_success': sum(bool(row.get('entry_success')) for row in rows),
            'returned_table_checked': sum(row.get('returned_table_match') is not None for row in rows),
            'returned_table_correct': sum(row.get('returned_table_match') == 1 for row in rows),
            'seconds_mean': statistics.mean(times) if times else None,
            'seconds_median': statistics.median(times) if times else None,
            'failure_types': dict(Counter(failure_kind(row) for row in rows)),
            **{key: sum(audit[key] for audit in ledgers) for key in (
                'starts', 'terminals', 'unknown_usage', 'http_errors', 'input_tokens', 'output_tokens', 'cached_tokens')},
        }
    pairs, quality_pairs, paired_quality_rows = Counter(), Counter(), []
    for identity in plan['question_ids']:
        pair = [records.get((arm, identity), {}).get('score', {}).get('ex') for arm in ('control52', 'current')]
        if all(value is not None for value in pair):
            name = {(1, 1): 'both_correct', (1, 0): 'control_only',
                    (0, 1): 'current_only', (0, 0): 'both_wrong'}[tuple(pair)]
            pairs[name] += 1
            if not any((arm, identity) in exclusions for arm in ('control52', 'current')):
                quality_pairs[name] += 1
                paired_quality_rows.append({'question_id': identity, 'control52_ex': pair[0], 'current_ex': pair[1],
                    **{arm + '_seconds': records[arm, identity]['seconds'] for arm in ('control52', 'current')}})
    return {
        'benchmark': plan['benchmark'], 'state': state.get('state', 'prepared'), 'stop': state.get('stop'),
        'state_file': state_file.name if state_file else None, 'tasks_per_arm': plan['tasks_per_arm'],
        'finished_jobs': len(state.get('finished', [])),
        'jobs_without_final_record': [{'arm': job['arm'], 'question_id': job['question_id'],
                                      'returncode': job.get('returncode'), 'watchdog': job.get('watchdog')}
                                     for job in state.get('finished', [])
                                     if (job['arm'], int(job['question_id'])) not in records],
        'observed_account_movement_usd': state.get('observed_account_movement_usd'),
        'final_quota_fresh': state.get('final_quota_fresh'),
        'arms': arms, 'paired_outcomes': dict(pairs), 'unexpected_records': unexpected,
        'quality_paired_outcomes': dict(quality_pairs), 'quality_paired_rows': paired_quality_rows,
        'quality_exclusions': [{'arm': arm, 'question_id': identity, 'reasons': reasons,
                                'raw_sql_ex_if_present': records.get((arm, identity), {}).get('score', {}).get('ex')}
                               for (arm, identity), reasons in sorted(exclusions.items())],
        'request_audit': [{'arm': arm, 'question_id': identity, 'record_present': (arm, identity) in records, **audit}
                          for (arm, identity), audit in sorted(audits.items())],
        'failures': [{'arm': arm, 'question_id': identity, 'db_id': record.get('db_id'),
                      'kind': failure_kind(record), 'score': record.get('score'), 'error': record.get('error')}
                     for (arm, identity), record in sorted(records.items()) if failure_kind(record) != 'correct'],
    }


def markdown(summary):
    lines = ['# BIRD-SQL Source Comparison', '',
        f"State: `{summary['state']}`. Fixed diagnostic cohort: {summary['tasks_per_arm']} tasks per version.", '',
        '## Audited Quality', '',
        '| Version | Valid / excluded | SQLite EX (valid outcomes) | Delivered-table matches | Mean / median seconds (valid) |',
        '| --- | --- | --- | --- | --- |']
    for arm, row in summary['arms'].items():
        valid = row['quality_valid_outcomes']
        rate = f"{row['quality_sqlite_correct'] / valid:.1%}" if valid else 'N/A'
        duration = f"{row['quality_seconds_mean']:.2f} / {row['quality_seconds_median']:.2f}" if valid else 'N/A'
        lines.append(f"| {arm} | {valid} / {row['quality_exclusions']} | {row['quality_sqlite_correct']}/{valid} ({rate}) "
                     f"| {row['quality_returned_correct']}/{valid} | {duration} |")
    lines += ['', 'Common-valid paired outcomes: `' + json.dumps(summary['quality_paired_outcomes'], sort_keys=True) + '`.', '',
        'Transport/unknown-usage outcomes are excluded from quality comparisons, not counted as model failures or zero-cost attempts. Raw SQL can match the reference even when Entry failed to deliver; the raw diagnostics below are not usable-success counts.', '',
        'Exclusions: `' + json.dumps(summary['quality_exclusions']) + '`.', '',
        '## Raw Diagnostics', '',
        '| Version | Finished | SQLite EX (completed/scorable) | Returned-table match (checked) | Mean / median seconds | Calls | Input / output tokens |',
        '| --- | --- | --- | --- | --- | --- | --- |']
    for arm, row in summary['arms'].items():
        rate = f"{row['sqlite_ex_completed']:.1%}" if row['sqlite_ex_completed'] is not None else 'N/A'
        duration = f"{row['seconds_mean']:.2f} / {row['seconds_median']:.2f}" if row['seconds_mean'] is not None else 'N/A'
        lines.append(f"| {arm} | {row['finished']}/{row['planned']} | {row['sqlite_correct']}/{row['sqlite_scored']} ({rate}) "
                     f"| {row['returned_table_correct']}/{row['returned_table_checked']} | {duration} "
                     f"| {row['starts']} | {row['input_tokens']:,} / {row['output_tokens']:,} |")
    cost = summary['observed_account_movement_usd']
    lines += ['', 'Paired outcomes: `' + json.dumps(summary['paired_outcomes'], sort_keys=True) + '`.', '',
        'Closed jobs without a final scoring record: `' + json.dumps(summary['jobs_without_final_record']) + '`.', '',
        ('Observed account movement for both versions: $' + f'{cost:.6f}.' if cost is not None else 'Account movement: not yet available.'),
        'Account movement is not an itemized invoice; concurrent account use or delayed posting can affect it.', '',
        'SQLite EX compares exact unordered row sets, without string normalization. Returned-table match separately checks the actual full table delivered by Entry; N/A checks are not counted as correct.',
        'Latency includes extraction and local grading, excluding worker initialization. This 33-task diagnostic is not a full 1,534-task benchmark result.', '',
        '## Request Accounting', '',
        '| Version | Starts / terminals | Unknown usage | HTTP errors | Unmatched starts |',
        '| --- | --- | --- | --- | --- |']
    for arm, row in summary['arms'].items():
        unmatched = sum(len(item['unmatched_start_ids']) for item in summary['request_audit'] if item['arm'] == arm)
        lines.append(f"| {arm} | {row['starts']} / {row['terminals']} | {row['unknown_usage']} | {row['http_errors']} | {unmatched} |")
    lines += ['', 'In-flight requests can temporarily have no terminal event. In a closed run, unmatched/duplicate/malformed records require investigation, not a zero-cost assumption.', '',
              '## Failure Categories', '']
    for arm, row in summary['arms'].items():
        lines.append('- ' + arm + ': `' + json.dumps(row['failure_types'], sort_keys=True) + '`.')
    return '\n'.join(lines) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = summarize(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.with_suffix('.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    args.output.with_suffix('.md').write_text(markdown(result), encoding='utf-8')
    print(json.dumps({key: result[key] for key in ('state', 'arms', 'paired_outcomes', 'observed_account_movement_usd')}))
