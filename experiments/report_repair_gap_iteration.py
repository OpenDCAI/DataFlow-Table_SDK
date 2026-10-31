"""Read-only benchmark/repair/cost report; optional wait, never any model API calls."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

from eval_file_io import write_json_atomic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'experiments/bird_sql'))
from report_pair import audit_task


def read(path, default=None):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def final_account_read(output):
    state = read(output / 'progress.json', {})
    if (state.get('state') not in ('completed', 'stopped') or state.get('active')
            or not (output / 'closed.json').exists()):
        raise ValueError('Only read final accounting after the main queue has closed.')
    destination = output / 'final_account_snapshot.json'
    if destination.exists():
        return
    last = read(output / 'last_quota.json')
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(last['checked_utc'])).total_seconds()
    if age < 122:
        time.sleep(122 - age)
    import run_upgrade_crossbench as common
    common.credentials()
    quota = common.load('repair_gap_final_quota', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
    import os
    try:
        snapshot = {'quota': quota.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']),
                    'checked_utc': datetime.now(timezone.utc).isoformat(), 'actual_model_calls': 0,
                    'provider_invoice': False}
    except Exception as error:
        snapshot = {'read_failed': True, 'error_type': type(error).__name__,
                    'http_status': getattr(getattr(error, 'response', None), 'status_code', None),
                    'retry': False, 'actual_model_calls': 0}
    write_json_atomic(destination, snapshot)


def build(output):
    plan = read(output / 'manifest.json')
    rows = read(output / 'finished.json', [])
    identities = [(row['variant'], row['id']) for row in rows]
    if len(identities) != len(set(identities)):
        raise ValueError('Duplicate outcomes; refuse silent last/best selection.')
    result = {'state': read(output / 'progress.json', {}), 'model_calls_by_reporter': 0, 'benchmarks': {}}
    for kind in ('light', 'bird', 'spider'):
        variants = {name: {row['task']: row for row in rows if row['kind'] == kind
                          and row['variant'] == name and row['valid']} for name in ('control', 'candidate')}
        common = sorted(set(variants['control']) & set(variants['candidate']))
        result['benchmarks'][kind] = {'common_valid_pairs': len(common), 'variants': {},
            'control_only_correct': [task for task in common if variants['control'][task]['correct'] and not variants['candidate'][task]['correct']],
            'candidate_only_correct': [task for task in common if variants['candidate'][task]['correct'] and not variants['control'][task]['correct']]}
        if kind == 'light':
            request_pairs = []
            for task in common:
                hashes = []
                for name in ('control', 'candidate'):
                    shared_hash = variants[name][task].get('shared_initial_request_sha256')
                    if shared_hash:
                        hashes.append(shared_hash)
                        continue
                    root = Path(variants[name][task].get('result_root') or output / (name + '_r1'))
                    folder = root / 'jobs' / variants[name][task]['id']
                    events = [json.loads(line) for path in (folder / 'attempt-starts').glob('*.jsonl')
                              for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
                    hashes.append((events[0].get('request_snapshot') or {}).get('sha256') if events else None)
                request_pairs.append({'task': task, 'identical_initial_request': bool(hashes[0] and hashes[0] == hashes[1])})
            result['benchmarks'][kind]['initial_request_equality'] = request_pairs
        for name, records in variants.items():
            selected = [records[task] for task in common]
            stats = {'common_correct': sum(row['correct'] for row in selected), 'common_valid': len(common),
                     'all_valid': len(records), 'wrong_unrepaired': [], 'wrong_after_repair': [],
                     'correct_after_repair': [], 'actual_requests_all_attempts': 0,
                     'terminal_receipts': 0, 'unknown_usage': 0, 'http_errors': 0,
                     'input_tokens': 0, 'output_tokens': 0, 'cached_tokens': 0,
                     'unmatched_start_count': 0, 'times': []}
            for row in selected:
                folder = Path(row.get('result_root') or output / (name + '_r1')) / 'jobs' / row['id']
                if kind == 'spider':
                    elapsed = read(folder / 'paid/summary.json', {}).get('record', {}).get('elapsed_seconds')
                    product = {}
                elif kind == 'bird':
                    elapsed = row['seconds']
                    product = read(folder / row.get('paid_directory', 'paid') / 'product_result.json', {})
                else:
                    elapsed = row['seconds']
                    product = read(folder / 'product_result.json', {})
                if elapsed is not None:
                    stats['times'].append(elapsed)
                if kind != 'spider':
                    escalated = bool((product.get('hybrid_metrics') or {}).get('escalated'))
                    if not row['correct']:
                        stats['wrong_after_repair' if escalated else 'wrong_unrepaired'].append(row['task'])
                    elif escalated:
                        stats['correct_after_repair'].append(row['task'])
            for job in plan['jobs']:
                if job['kind'] != kind or job['variant'] != name:
                    continue
                folder = Path(job.get('result_root') or output / (name + '_r1')) / 'jobs' / job['id']
                directories = [folder] if kind == 'light' else [folder / 'paid', folder / 'paid_resume01']
                for paid in directories:
                    audit = audit_task(paid)
                    for source, destination in [('starts', 'actual_requests_all_attempts'), ('terminals', 'terminal_receipts'),
                        ('unknown_usage', 'unknown_usage'), ('http_errors', 'http_errors'), ('input_tokens', 'input_tokens'),
                        ('output_tokens', 'output_tokens'), ('cached_tokens', 'cached_tokens')]:
                        stats[destination] += audit[source]
                    stats['unmatched_start_count'] += len(audit['unmatched_start_ids'])
            stats['common_mean_seconds'] = sum(stats['times']) / len(stats['times']) if stats['times'] else None
            if kind == 'bird':
                stats['returned_table_scored'] = sum(row.get('returned_table_match') is not None for row in selected)
                stats['returned_table_correct'] = sum(row.get('returned_table_match') == 1 for row in selected)
            result['benchmarks'][kind]['variants'][name] = stats
    final = read(output / 'final_account_snapshot.json', {})
    latest = final if final.get('quota') else read(output / 'last_quota.json', {})
    start = read(output / 'iteration_initial_quota.json', {})
    shared = read(Path(plan['shared_initial_quota_path']), {})
    current = latest.get('quota', {})
    result['observed_account'] = {'checked_utc': latest.get('checked_utc'), 'provider_invoice': False,
        'iteration_debit_usd': (start['total_available'] - current['total_available']) / 500000 if start and current else None,
        'shared_window_debit_usd': (shared['total_available'] - current['total_available']) / 500000 if shared and current else None,
        'available_usd': current['total_available'] / 500000 if current else None}
    probe = Path(plan.get('controlled_probe_root') or ROOT / 'runs/repair_gap_iteration_20261029_r1/fixed_sql_probe02')
    result['controlled_probe_not_pooled'] = {}
    result['offline_repair_recovery_replay'] = read(output / 'repair_recovery_replay.json', {})
    for name in ('control', 'candidate'):
        record = read(probe / name / 'outcome.json', {})
        if record:
            result['controlled_probe_not_pooled'][name] = {
                **{key: record.get(key) for key in ('correct', 'actual_requests', 'seconds', 'escalated')},
                'audit': audit_task(probe / name),
                'failure_class': record.get('result', {}).get('repair_failure_class'),
                'selected_source': record.get('result', {}).get('repair_selected_source')}
    result['light_comparison_mode'] = plan.get('light_comparison_mode', 'fresh_end_to_end_pairs')
    result['fixed_control_reuse'] = read(output / 'fixed_control_reuse.json', {})
    result['infrastructure_exclusions'] = [{'variant': row['variant'], 'task': row['task'], 'kind': row['kind']}
                                           for row in rows if not row['valid']]
    write_json_atomic(output / 'evaluation_report.json', result)
    lines = ['# Repair-policy iteration results', '', f"State: {result['state'].get('state')}. Frozen-source pairs; no best-of-history selection.", '',
        '| Benchmark | Common pairs | Control correct | Candidate correct | Mean seconds control / candidate |',
        '| --- | ---: | ---: | ---: | ---: |']
    for kind, bench in result['benchmarks'].items():
        old, new = (bench['variants'][name] for name in ('control', 'candidate'))
        times = [f"{value:.2f}" if value is not None else 'n/a' for value in (old['common_mean_seconds'], new['common_mean_seconds'])]
        lines.append(f"| {kind} | {bench['common_valid_pairs']} | {old['common_correct']} | {new['common_correct']} | {' / '.join(times)} |")
    lines += ['', 'BIRD here means BIRD-SQL, not BIRD-Interact. The table uses unchanged raw-SQL SQLite EX.',
        'Actual returned-table matches are recorded separately in evaluation_report.json.', '',
        'Identical first-generation request hashes are audited per lightweight pair. Different first answers from identical requests',
        'are generation/service nondeterminism, not proof of a repair-policy contribution. The fixed-SQL probe is separate.', '',
        '## Repair coverage', '', 'Counts below use common valid pairs only; entering repair does not mean the answer was corrected.']
    if result['light_comparison_mode'] == 'shared_initial_response_repair_ablation':
        lines += ['', 'Lightweight results are a SHARED-INITIAL-RESPONSE repair ablation, NOT fresh end-to-end accuracy.',
            'A predeclared prior first response is context-verified and reused for both variants on every task.',
            'The historical initial call consumes one of 20 steps; at most 19 NEW provider calls remain per job.',
            'Light latency excludes historical initial generation. New token/account ledgers exclude its historical charge, which is recorded separately.']
    if result['fixed_control_reuse']:
        lines += ['', 'The declared fixed control is reused unchanged, including wrong and invalid outcomes.',
            'Only its previously unstarted tasks were newly run. Hashes and origin paths are in fixed_control_reuse.json.',
            'Per-variant ledgers include imported control requests; the current iteration account delta includes only new charges.']
    for kind in ('light', 'bird'):
        for name, stats in result['benchmarks'][kind]['variants'].items():
            lines.append(f"- {kind}/{name}: wrong without repair {len(stats['wrong_unrepaired'])}; wrong after repair {len(stats['wrong_after_repair'])}; correct after repair {len(stats['correct_after_repair'])}.")
    lines += ['', '## Accounting', '', f"Latest observed account movement: {json.dumps(result['observed_account'])}",
        'This readout does not poll the gateway and is not a settled invoice. Interrupted requests remain in the attempt audit.',
        'Cached input is part of input tokens, not an additional token total.', '',
        '## Limitations', '', 'Fixed small Spider/BIRD diagnostics do not establish full-benchmark improvement.',
        'Infrastructure exclusions are listed in evaluation_report.json and are not silently counted as model errors.',
        'Known public-question/reference discrepancies remain scored unchanged and are not given to generation.',
        'See docs/extraction_repair_gap_iteration_20261029.md for evidence and the generic implementation changes.']
    if result['controlled_probe_not_pooled']:
        lines += ['', '## Controlled Fixed-SQL Probe (Not Pooled)', '',
                  json.dumps(result['controlled_probe_not_pooled'], indent=2), '',
                  'This reuses the same previously generated wrong SQL and public inputs, not a hidden reference answer.',
                  'Read success or failure from these outcomes; this diagnostic is never pooled into the main score.',
                  'Both variants retain the same evidence and actual-provider-call limits.']
    (output / 'evaluation_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(json.dumps({'state': result['state'].get('state'), 'common_pairs':
        {kind: bench['common_valid_pairs'] for kind, bench in result['benchmarks'].items()}, 'model_calls': 0}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--wait', action='store_true')
    parser.add_argument('--final-account-read', action='store_true')
    args = parser.parse_args()
    if args.wait:
        deadline = time.monotonic() + 7200
        while time.monotonic() < deadline:
            state = read(args.output / 'progress.json', {})
            if state.get('state') in ('completed', 'stopped'):
                break
            time.sleep(15)
    if args.final_account_read:
        final_account_read(args.output.resolve())
    build(args.output.resolve())
