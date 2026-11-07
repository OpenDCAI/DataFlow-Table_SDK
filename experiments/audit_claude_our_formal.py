"""Read-only canonical same-run outcomes and all-attempt accounting across resumptions."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import hashlib
from pathlib import Path

from eval_file_io import write_json_atomic as write
from eval_quota import spent_usd

READ_OVERRIDES = {}


def read(path, default=None):
    override = READ_OVERRIDES.get(str(path.resolve()))
    if override:
        if path.name != 'progress.json' or hashlib.sha256(path.read_bytes()).hexdigest() != override['original_sha256']:
            raise ValueError('Crash metadata evidence changed: ' + str(path))
        return override['value']
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def linked_roots(root):
    result, pending = set(), [root.resolve()]
    while pending:
        current = pending.pop()
        if current in result:
            continue
        result.add(current)
        plan = read(current / 'manifest.json', {})
        pending += [Path(plan[key]).resolve() for key in ('continuation_from', 'shared_budget_origin') if plan.get(key)]
    return sorted(result, key=lambda p: read(p / 'manifest.json', {}).get('created_utc', ''))


def events(path, errors):
    text = path.read_text(encoding='utf-8')
    result = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            result.append(json.loads(line))
        except ValueError:
            # A currently written tail is not a closed malformed record.
            errors.append({'file': str(path), 'line': index + 1,
                           'possible_live_tail': index == len(lines) - 1 and not text.endswith('\n')})
    return result


def audit(root):
    global READ_OVERRIDES
    old = READ_OVERRIDES
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    READ_OVERRIDES = manifest.get('metadata_read_overrides', {})
    try:
        return _audit(root)
    finally:
        READ_OVERRIDES = old


def legacy_ownership_crash(segment, job):
    """A missing proof plus the known zero-call wrapper crash is not a GT block."""
    directory = segment / 'spider' / job['id']
    log = directory / 'preflight.stdout.log'
    return (job.get('exit_code') == 1
            and not (directory / 'preflight/preflight.json').exists()
            and log.is_file()
            and 'ValueError: Owned trial directory required.' in log.read_text(encoding='utf-8', errors='replace')
            and not any(file.stat().st_size for file in directory.rglob('*.jsonl')))


def missing_reference_preflight(segment, job, *, gold_root=None):
    """Recognize the explicit zero-call refusal before a missing gold input."""
    directory = segment / 'spider' / job['id']
    log = directory / 'preflight.stdout.log'
    if (job.get('phase') != 'preflight' or job.get('exit_code') != 1
            or not log.is_file() or log.read_text(encoding='utf-8', errors='replace').strip()
            != 'Task gold file missing; refusing billable work that cannot be scored.'
            or any(file.stat().st_size for file in directory.rglob('*.jsonl'))):
        return False
    # Verify the refusal against the official input inventory, not just a log label.
    manifest = read(segment / 'manifest.json', {})
    repo = Path(__file__).resolve().parents[1]
    root = Path(gold_root) if gold_root else repo / 'external/spider2-upstream/spider2-dbt/evaluation_suite/gold'
    inventory = root / 'spider2_eval.jsonl'
    if not inventory.is_file() or job['task_id'] not in manifest.get('benchmarks', {}).get('spider', {}).get('task_ids', []):
        return False
    rows = [json.loads(line) for line in inventory.read_text(encoding='utf-8').splitlines() if line.strip()]
    row = next((row for row in rows if row['instance_id'] == job['task_id']), None)
    if row is None:
        return False
    evaluations = row['evaluation'] if isinstance(row['evaluation'], list) else [row['evaluation']]
    return any(not (root / job['task_id'] / value['parameters']['gold']).is_file() for value in evaluations)


def _audit(root):
    roots = linked_roots(root)
    canonical, bird, starts, receipts, malformed, duplicates = {}, {}, {}, {}, [], []
    resource_blocks = {}
    for segment in roots:
        state = read(segment / 'spider/progress.json', {})
        for job in state.get('jobs', []):
            task = job['task_id']
            if job['state'] == 'preflight_blocked' and not legacy_ownership_crash(segment, job):
                resource_blocks[task] = str(segment / 'spider' / job['id'] / 'preflight/preflight.json')
            elif job['state'] == 'preflight_error' and missing_reference_preflight(segment, job):
                resource_blocks[task] = 'Official scoring input missing; zero-call preflight refusal: ' + str(segment)
            if job['state'] == 'completed' and job.get('quality_valid'):
                if task in canonical:
                    duplicates.append({'kind': 'spider', 'task': task, 'segment': str(segment)})
                else:
                    canonical[task] = {**job, 'result_root': str(segment / 'spider')}
        file = segment / 'bird/records.jsonl'
        if file.exists():
            for row in events(file, malformed):
                if row['record'].get('error_class') not in ('infra_failure', 'cleanup_failure'):
                    if row['task_id'] in bird:
                        duplicates.append({'kind': 'bird', 'task': row['task_id'], 'segment': str(segment)})
                    else:
                        bird[row['task_id']] = row
        for path in segment.rglob('*.jsonl'):
            category = ('starts' if path.name == 'starts.jsonl' or path.parent.name == 'attempt-starts'
                        else 'receipts' if path.name == 'receipts.jsonl' or path.parent.name == 'usage-ledger' else None)
            if category is None:
                continue
            target = starts if category == 'starts' else receipts
            for event in events(path, malformed):
                identity = event.get('attempt_id')
                if not identity or identity in target:
                    duplicates.append({'kind': category, 'attempt_id': identity, 'file': str(path)})
                else:
                    target[identity] = {**event, 'ledger_file': str(path)}
    tokens = Counter()
    for row in receipts.values():
        usage = row.get('usage') or {}
        tokens['input'] += int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
        tokens['output'] += int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
        tokens['cached_input_subset'] += int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
    plan, quota = read(root / 'manifest.json'), read(root / 'shared_quota.json')
    closed = [p for p in roots if read(p / 'progress.json', {}).get('state') == 'controllers_closed']
    orphaned = [identity for identity in starts.keys() - receipts.keys()
                if any(Path(starts[identity]['ledger_file']).is_relative_to(p) for p in closed)]
    result = {'updated_utc': datetime.now(timezone.utc).isoformat(), 'model_calls_by_auditor': 0,
        'segments': [str(p) for p in roots], 'spider': {'fixed_tasks': 67, 'valid': len(canonical),
            'correct': sum(j.get('score', 0) for j in canonical.values()),
            'submitted': sum(j.get('submitted', 0) for j in canonical.values()),
            'resource_blocks': resource_blocks, 'jobs': list(canonical.values())},
        'bird': {'fixed_tasks': 300, 'valid': len(bird),
            'p1': sum(bool(j['record'].get('phase1_passed')) for j in bird.values()),
            'p2': sum(bool(j['record'].get('phase2_passed')) for j in bird.values()),
            'reward': sum(float(j['record'].get('total_reward') or 0) for j in bird.values())},
        'accounting': {'starts': len(starts), 'receipts': len(receipts),
            'unmatched_start_ids': sorted(starts.keys() - receipts.keys()),
            'closed_segment_unreceipted_ids': sorted(orphaned),
            'unmatched_receipt_ids': sorted(receipts.keys() - starts.keys()),
            'unknown_usage': sum(not j.get('usage_known') for j in receipts.values()),
            'tokens': dict(tokens), 'malformed': malformed, 'duplicates': duplicates,
            'observed_shared_debit_usd': spent_usd(plan['opening_quota'], quota['quota']),
            'available_usd': quota['quota']['total_available'] / 500000,
            'billing_note': 'Account movement is not an invoice; missing/unknown usage is not zero cost.'}}
    write(root / 'canonical_readout.json', result)
    print(json.dumps({'spider': {k: result['spider'][k] for k in ('valid', 'submitted', 'correct')},
        'bird': result['bird'], 'starts': len(starts), 'receipts': len(receipts),
        'malformed': len(malformed), 'unmatched': len(starts.keys() - receipts.keys()),
        'observed_cost': result['accounting']['observed_shared_debit_usd']}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    audit(parser.parse_args().output.resolve())
