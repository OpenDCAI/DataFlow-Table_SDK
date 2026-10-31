"""Replay recorded repair diagnostics offline, without a new score or answer."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import statistics
import time
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))


def text_parts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from text_parts(item)
    elif isinstance(value, dict) and isinstance(value.get('text'), str):
        yield value['text']


def diagnostics(value, kind='tool_diagnostic'):
    if isinstance(value, dict):
        if value.get('error_type') == 'repair_static_validation_failed':
            kind = 'tool_static_rejection'
        if value.get('canonical_sql') and 'blocking_issues' in value:
            yield kind, value
        for item in value.values():
            yield from diagnostics(item, kind)
    elif isinstance(value, list):
        for item in value:
            yield from diagnostics(item, kind)
    elif isinstance(value, str) and value.startswith(('{', '[')):
        try:
            yield from diagnostics(json.loads(value), kind)
        except ValueError:
            pass


def main():
    from tableflow.extraction.tools.repair_tools import ast_diagnostics
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cohort, output = args.cohort.resolve(), args.output.resolve()
    if not cohort.is_relative_to(ROOT) or not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Use a new additive workspace report.')
    records, decoded_requests = {}, 0
    decoder = json.JSONDecoder()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids network')):
        for summary_file in sorted((cohort / 'cohort').glob('*/trial/summary.json')):
            summary = json.loads(summary_file.read_text(encoding='utf-8'))
            for request_file in (summary_file.parent / 'request-snapshots').glob('*.json'):
                request = json.loads(request_file.read_text(encoding='utf-8'))
                messages = request.get('messages') or []
                packets = []
                for message in messages:
                    for text in text_parts(message.get('content')):
                        marker = 'RepairPacket JSON:\n'
                        if marker not in text:
                            continue
                        try:
                            packet, _ = decoder.raw_decode(text.split(marker, 1)[1])
                        except ValueError:
                            continue
                        if packet.get('candidate_schema'):
                            packets.append(packet)
                if len(packets) != 1:
                    continue
                decoded_requests += 1
                packet = packets[0]
                profiles, required = packet['candidate_schema'], packet['required_columns']
                schema_digest = hashlib.sha256(json.dumps(profiles, sort_keys=True).encode()).hexdigest()
                observations = [('initial_repair_packet', packet['ast_diagnostics'])]
                for message in messages:
                    if message.get('role') != 'tool':
                        continue
                    for text in text_parts(message.get('content')):
                        observations.extend(diagnostics(text))
                for kind, old in observations:
                    sql = old.get('canonical_sql')
                    if not sql or not old.get('blocking_issues'):
                        continue
                    key = (summary['task_id'], schema_digest,
                           hashlib.sha256(sql.encode()).hexdigest())
                    if key in records:
                        records[key]['observed_as'].add(kind)
                        continue
                    started = time.perf_counter()
                    new = ast_diagnostics(sql, profiles, required)
                    records[key] = {'task_id': summary['task_id'], 'schema_sha256': schema_digest,
                        'sql_sha256': key[2], 'recorded_request': str(request_file.relative_to(ROOT)),
                        'recorded_request_sha256': hashlib.sha256(request_file.read_bytes()).hexdigest(),
                        'observed_as': {kind}, 'old': old, 'new': new,
                        'elapsed_ms': (time.perf_counter() - started) * 1000,
                        'official_correct_unchanged': summary['score']['correct']}
    rows = [{**row, 'observed_as': sorted(row['observed_as'])} for row in records.values()]
    rejected = [row for row in rows if 'tool_static_rejection' in row['observed_as']]
    changed = [row for row in rows if set(row['old']['blocking_issues']) != set(row['new']['blocking_issues'])
               or row['old'].get('unbound_table_qualifiers') != row['new'].get('unbound_table_qualifiers')]
    source_files = ['src/tableflow/extraction/core/sql_binding.py',
                    'src/tableflow/extraction/tools/repair_tools.py', str(Path(__file__).relative_to(ROOT))]
    report = {'model_calls': 0, 'model_api_cost_usd': 0, 'official_scores_modified': False,
        'scope': 'Saved diagnostic replay only. Removing a false static rejection is not a correct Spider answer.',
        'decoded_repair_requests': decoded_requests, 'distinct_recorded_sql_and_schema_pairs': len(rows),
        'distinct_static_rejected_pairs': len(rejected), 'pairs_with_changed_diagnostics': len(changed),
        'static_rejected_pairs_without_new_blocking': sum(not row['new']['blocking_issues'] for row in rejected),
        'static_rejected_pairs_now_past_full_static_gate': sum(
            row['new']['safe_read_only'] and not row['new']['blocking_issues']
            and not row['new'].get('unexpected_output_names') for row in rejected),
        'mean_diagnostic_elapsed_ms': statistics.mean(row['elapsed_ms'] for row in rows) if rows else None,
        'max_diagnostic_elapsed_ms': max((row['elapsed_ms'] for row in rows), default=None),
        'affected_tasks': sorted({row['task_id'] for row in changed}),
        'old_blocking': dict(Counter(issue for row in rows for issue in row['old']['blocking_issues'])),
        'new_blocking': dict(Counter(issue for row in rows for issue in row['new']['blocking_issues'])),
        'source_hashes': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in source_files},
        'rows': rows}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, indent=2)
    print(json.dumps({key: value for key, value in report.items() if key not in {'rows', 'source_hashes'}}))


if __name__ == '__main__':
    main()
