"""Export data-free outcomes and allowlisted accounting, never model prompts."""

import argparse
from contextlib import redirect_stdout
from collections import Counter, defaultdict
import io
import json
from pathlib import Path

import audit_claude_our_formal as auditor
import run_claude_our_formal as formal


def export(root, destination):
    with redirect_stdout(io.StringIO()):
        auditor.audit(root)
    data = formal.read(root / 'canonical_readout.json')
    plan = formal.read(root / 'manifest.json')
    roots = auditor.linked_roots(root)
    rows, seen = [], set()
    mechanism = defaultdict(Counter)
    for job in data['spider']['jobs']:
        rows.append({'benchmark': 'spider2-dbt', **{key: job.get(key) for key in
            ('task_id', 'score', 'submitted', 'quality_valid', 'delivery_mechanism', 'error_class')}})
        group = mechanism[job.get('delivery_mechanism') or 'unspecified']
        group['valid'] += 1
        group['submitted'] += int(job.get('submitted') or 0)
        group['correct'] += int(job.get('score') or 0)
    for segment in roots:
        file = segment / 'bird/records.jsonl'
        if not file.exists():
            continue
        for item in auditor.events(file, []):
            record = item['record']
            if record.get('error_class') in ('infra_failure', 'cleanup_failure') or item['task_id'] in seen:
                continue
            seen.add(item['task_id'])
            rows.append({'benchmark': 'bird-interact', 'task_id': item['task_id'],
                **{key: record.get(key) for key in ('phase1_passed', 'phase2_passed', 'total_reward',
                    'elapsed_seconds', 'error_class')}})
    ledger, identities = [], set()
    for segment in roots:
        for path in sorted(segment.rglob('*.jsonl')):
            kind = ('start' if path.name == 'starts.jsonl' or path.parent.name == 'attempt-starts'
                    else 'receipt' if path.name == 'receipts.jsonl' or path.parent.name == 'usage-ledger' else None)
            if kind is None:
                continue
            for item in auditor.events(path, []):
                identity = (kind, item.get('attempt_id'))
                if identity in identities:
                    continue
                identities.add(identity)
                public = {key: item[key] for key in ('attempt_id', 'time_utc', 'http_status', 'usage_known',
                    'elapsed_seconds', 'requested_model', 'reported_model', 'max_tokens', 'finish_reason',
                    'stream_transport') if key in item}
                usage = item.get('usage') or {}
                public['usage'] = {key: usage[key] for key in ('prompt_tokens', 'completion_tokens',
                    'input_tokens', 'output_tokens', 'total_tokens') if key in usage}
                public['cached_input_tokens'] = int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
                public.update(event=kind, segment=segment.name)
                ledger.append(public)
    source = root / 'stable_profile_r1/source'
    hashes = {p.relative_to(source).as_posix(): formal.digest(p) for p in sorted(source.rglob('*.py'))}
    import hashlib
    normalized = {p.relative_to(source).as_posix(): hashlib.sha256(
        p.read_text(encoding='utf-8').replace('\r\n', '\n').encode('utf-8')).hexdigest()
        for p in sorted(source.rglob('*.py'))}
    summary = {'model_label': plan['model'], 'backend': 'our', 'replicate': 1,
        'source_snapshot_file_sha256': hashes, 'source_lf_normalized_sha256': normalized,
        'source_runtime_lock': formal.read(root / 'runtime_lock.json'),
        'source_segments': [p.name for p in roots], 'spider': {
            **{k: data['spider'][k] for k in ('fixed_tasks', 'valid', 'submitted', 'correct')},
            'full_denominator_accuracy': data['spider']['correct'] / data['spider']['fixed_tasks'],
            'mechanism_breakdown': dict(mechanism),
            'offline_exclusions': plan.get('offline_exclusions', {}),
            'remaining_infrastructure_task': 'atp_tour001'},
        'bird': {**data['bird'], 'state': 'paused_incomplete'},
        'accounting': data['accounting'],
        'limitations': ['Single run, not a three-run mean.', 'Model label does not independently verify provider weights.',
            'Unknown usage is not zero cost.', 'Account movement is not a provider invoice.',
            'Public input reuse is separated from modeled SQL successes.',
            'No prompts, response bodies, source tables, GT or databases are exported.']}
    summary['accounting'] = {k: v for k, v in summary['accounting'].items() if k not in ('malformed', 'duplicates')}
    summary['accounting']['malformed_records'] = len(data['accounting']['malformed'])
    summary['accounting']['duplicate_records'] = len(data['accounting']['duplicates'])
    summary['accounting']['balance_snapshot_utc'] = formal.read(root / 'shared_quota.json')['checked_utc']
    destination.mkdir(parents=True, exist_ok=True)
    formal.write(destination / 'summary.json', summary)
    formal.write(destination / 'task_outcomes.json', rows)
    (destination / 'request_ledger.jsonl').write_text(
        ''.join(json.dumps(row, ensure_ascii=True) + '\n' for row in ledger), encoding='utf-8')
    print(json.dumps({'spider_valid': data['spider']['valid'], 'correct': data['spider']['correct'],
                      'exported_events': len(ledger), 'source_files': len(hashes)}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    export(args.run.resolve(), args.output.resolve())
