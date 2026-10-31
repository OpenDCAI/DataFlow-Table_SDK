"""Audit terminal paired trials and actual request bodies without paid calls."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[2]
ARMS = ['without_partial_feedback', 'with_partial_feedback']


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def events(output, kind):
    return [json.loads(line) for file in (output / kind).glob('*.jsonl')
            for line in file.read_text(encoding='utf-8').splitlines()]


def normalize_dbt_log_clock(body):
    copied = json.loads(json.dumps(body))
    for message in copied.get('messages', []):
        content = message.get('content')
        if not isinstance(content, str) or not content.startswith('Batched public project inspection:\n'):
            continue
        prefix, text = content.split('\n', 1)
        packet = json.loads(text)
        diagnostic = packet.get('initial_public_project_diagnostic') or {}
        if isinstance(diagnostic.get('dbt_parse_output'), str):
            # Only clock prefixes of DBT log lines, never source dates or task text.
            diagnostic['dbt_parse_output'] = re.sub(
                r'(?m)^((?:\x1b\[[0-9;]*m)*)\d{2}:\d{2}:\d{2}(?=  )',
                r'\1<DBT_LOG_TIME>', diagnostic['dbt_parse_output'])
            message['content'] = prefix + '\n' + json.dumps(packet, ensure_ascii=False)
    return copied


def audit(preparation):
    manifest = read(preparation / 'experiment_manifest.json')
    kind = manifest.get('comparison_kind', 'partial_feedback')
    arms = manifest['arms']
    if arms not in [ARMS, ['without_scope_fix', 'with_scope_fix']]:
        raise ValueError('Unexpected paired comparison arms.')
    paid = read(preparation / 'paid_execution/report.json')
    if paid['state'] in {'starting', 'running'}:
        raise ValueError('Audit requires a terminal process, not a live request.')
    hashes = read(preparation / 'runtime_lock.json')
    with zipfile.ZipFile(preparation / 'frozen_runtime.zip') as archive:
        if any(hashlib.sha256(archive.read(name)).hexdigest() != digest for name, digest in hashes.items()):
            raise ValueError('Frozen runtime archive mismatch.')
    runner = preparation / 'paid_execution/runner.py'
    if hashlib.sha256(runner.read_bytes()).hexdigest() != paid['runner_sha256']:
        raise ValueError('Runner snapshot changed.')
    report = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'audit_model_calls': 0,
        'comparison_kind': kind, 'task_id': manifest['task_id'],
        'runtime_archive_files_verified': len(hashes), 'runner_verified': True,
        'observed_account_delta_usd': paid.get('observed_account_delta_usd'),
        'latest_observed_balance_usd': paid.get('latest_balance_usd'),
        'no_historical_answer_merge': True, 'full_cohort_accuracy': None,
        'scope': 'One diagnostic pair only. No cohort improvement or >=33% claim.', 'arms': []}
    identities = set()
    initial_bodies = []
    for arm in arms:
        output = preparation / 'trials' / arm
        starts, ends = events(output, 'attempt-starts'), events(output, 'usage-ledger')
        start_ids, end_ids = [row['attempt_id'] for row in starts], [row['attempt_id'] for row in ends]
        if len(set(start_ids)) != len(start_ids) or identities.intersection(start_ids) or len(starts) > 20:
            raise ValueError('Duplicate attempt identity or exceeded per-arm budget.')
        identities.update(start_ids)
        native, feedback_requests, unique_feedback, verified_bodies = 0, 0, {}, 0
        for row in starts:
            evidence = row['request_snapshot']
            path = (output / evidence['path']).resolve()
            if not path.is_relative_to(output.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != evidence['sha256']:
                raise ValueError('Request evidence missing, changed or outside trial.')
            body = read(path)
            if row is starts[0]:
                initial_bodies.append(body)
            if body.get('model') != row['requested_model'] or body.get('max_tokens') != row.get('max_tokens'):
                raise ValueError('Captured request differs from actual request journal.')
            messages = body.get('messages') or []
            if not evidence['redacted'] and sum(len(str(message.get('content') or '')) for message in messages) != row['message_chars']:
                raise ValueError('Actual message character count does not match snapshot.')
            verified_bodies += 1
            if messages and str(messages[0].get('content', '')).startswith('You are the fast SQL generation stage'):
                native += 1
            saw_feedback = False
            for message in messages:
                content = message.get('content')
                if not isinstance(content, str) or not content.startswith('Tool result:\n'):
                    continue
                tool = json.loads(content[len('Tool result:\n'):])
                quality = (tool.get('response') or {}).get('module_result_quality')
                if not quality or not quality.get('partial_null_outputs'):
                    continue
                saw_feedback = True
                fingerprint = hashlib.sha256(json.dumps(tool, sort_keys=True).encode()).hexdigest()
                unique_feedback[fingerprint] = {'step': tool.get('step'),
                    'model_path': (tool.get('arguments') or {}).get('path'), 'quality': quality}
            feedback_requests += int(saw_feedback)
        summary = read(output / 'summary.json') if (output / 'summary.json').exists() else None
        report['arms'].append({'arm': arm, 'requests_started': len(starts), 'requests_completed': len(ends),
            'unfinished_attempt_ids': sorted(set(start_ids) - set(end_ids)),
            'http_errors': sum(row.get('http_status') != 200 for row in ends),
            'unknown_usage_responses': sum(not row.get('usage_known') for row in ends),
            'request_body_snapshots_verified': verified_bodies, 'native_requests': native,
            'project_requests': len(starts) - native, 'requests_with_partial_feedback': feedback_requests,
            'unique_partial_feedback_events': list(unique_feedback.values()),
            'score': summary['score'] if summary else None, 'usage': summary['usage'] if summary else None,
            'module_calls': summary['module_calls'] if summary else None,
            'elapsed_seconds': summary['record']['elapsed_seconds'] if summary else None,
            'error_class': summary['record'].get('error_class') if summary else None})
    report['total_requests_started'] = len(identities)
    if len(initial_bodies) == 2:
        report['initial_request_body_exactly_equal'] = initial_bodies[0] == initial_bodies[1]
        report['initial_request_equal_after_only_dbt_clock_normalization'] = (
            normalize_dbt_log_clock(initial_bodies[0]) == normalize_dbt_log_clock(initial_bodies[1]))
    report['feedback_effect_exercised'] = bool(report['arms'][1]['unique_partial_feedback_events'])
    report['causal_limit'] = ('Independent stochastic project rollouts; one task pair cannot establish a general '
        'effect. If no partial feedback reached the model, any score difference cannot verify its benefit.')
    if kind == 'scope_binding':
        report['causal_limit'] = ('One fixed-task comparison of independent stochastic rollouts. '
            'Offline tests verify the binding defect, but this pair cannot establish a62-task or>=33% result.')
    if len(identities) > 40:
        raise ValueError('Authorized total exceeded.')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preparation', type=Path, required=True)
    args = parser.parse_args()
    preparation = args.preparation.resolve()
    if not preparation.is_relative_to(ROOT):
        raise SystemExit('Workspace evidence is required.')
    destination = preparation / 'paid_execution/terminal_audit.json'
    if destination.exists():
        raise SystemExit('Never overwrite a previous terminal audit.')
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids network')):
        report = audit(preparation)
    with destination.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
