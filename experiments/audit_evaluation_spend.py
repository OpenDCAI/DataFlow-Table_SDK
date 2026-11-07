"""Read-only cross-campaign ledger audit; no model requests or inferred invoices."""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

import requests

import run_claude_our_formal as formal


ROOT = Path(__file__).resolve().parents[1]
HKT = timezone(timedelta(hours=8))
# Compatibility name: amounts are station balance units, not a verified FX rate.
UNITS_PER_USD = 500000


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def stamp(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('A financial timestamp must include its timezone.')
    return parsed.astimezone(timezone.utc)


def sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def model_name(value):
    return str(value or 'unknown').split('/')[-1]


def usage(row):
    data = row.get('usage') or {}
    def integer(*values):
        return next((v for v in values if type(v) is int and v >= 0), None)
    inputs = integer(data.get('prompt_tokens'), data.get('input_tokens'))
    outputs = integer(data.get('completion_tokens'), data.get('output_tokens'))
    details = data.get('prompt_tokens_details') or data.get('input_tokens_details') or {}
    cached = integer(details.get('cached_tokens'), data.get('prompt_cache_hit_tokens'))
    return {'input_tokens': inputs or 0, 'output_tokens': outputs or 0,
            'cached_input_subset': cached or 0,
            'usage_known': row.get('usage_known') is True and inputs is not None and outputs is not None}


def load_events(paths):
    """Deduplicate copied events by identity; conflicting copies remain explicit."""
    starts, receipts, problems = {}, {}, []
    for path in paths:
        target = (starts if path.name == 'starts.jsonl' or path.parent.name == 'attempt-starts'
                  else receipts if path.name == 'receipts.jsonl' or path.parent.name == 'usage-ledger' else None)
        if target is None:
            continue
        for number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                identity = row['attempt_id']
            except (ValueError, KeyError, TypeError):
                problems.append({'kind': 'malformed_or_identity_missing', 'path': str(path), 'line': number})
                continue
            existing = target.get(identity)
            if existing:
                existing['paths'].append(path)
                if sha(existing['event']) != sha(row):
                    existing['conflict'] = True
                    problems.append({'kind': 'conflicting_identity', 'attempt_id': identity, 'path': str(path)})
            else:
                target[identity] = {'event': row, 'paths': [path], 'conflict': False}
    return starts, receipts, problems


def project_location(path):
    parts = path.relative_to(ROOT / 'runs').parts
    for index, name in enumerate(parts):
        if name == 'trials' and index and parts[index - 1] == 'bird':
            return Path(*parts[:index + 4]), 'bird-interact', parts[index + 2], 'current'
        if name == 'spider' and index + 1 < len(parts) and '__' in parts[index + 1]:
            task, profile = parts[index + 1].rsplit('__', 1)
            return Path(*parts[:index + 2]), 'spider2-dbt', task, profile
    # Synthetic/context-only checks use the existing journal's output directory.
    root = path.parent.parent
    if path.name in ('starts.jsonl', 'receipts.jsonl'):
        root = path.parent
    return root.relative_to(ROOT / 'runs'), 'protocol-diagnostic', '', ''


def describe_project(relative):
    directory = ROOT / 'runs' / relative
    formal_scope = relative.parts[0].startswith('latest_our_') and '_repeats_' in relative.parts[0]
    repeat = next((int(m[1]) for part in relative.parts
                   if (m := re.match(r'replicate-(\d+)', part))), None)
    result = {'project_id': relative.as_posix(), 'scope': 'formal' if formal_scope else 'diagnostic',
              'replicate': repeat, 'outcome': 'unrecorded_or_interrupted',
              'quality_valid': False, 'submitted': None, 'correct': None,
              'p1': None, 'p2': None, 'error_class': None, 'failure_category': None}
    record_path = directory / 'record.json'
    summary_path = directory / 'trial/summary.json'
    if record_path.is_file():
        record = read(record_path)
        error = record.get('error_class')
        result.update(p1=bool(record.get('phase1_passed')), p2=bool(record.get('phase2_passed')),
                      error_class=error, submitted=sum(a.get('action') == 'submit_sql' for a in record.get('actions', [])))
        result['quality_valid'] = error not in ('infra_failure', 'cleanup_failure')
        result['outcome'] = ('infrastructure_failure' if not result['quality_valid'] else
            'p2_passed' if result['p2'] else 'p1_only' if result['p1'] else
            'agent_failure' if error == 'agent_failure' else 'scored_no_phase_pass')
        text = str(record.get('error') or '').lower()
        result['failure_category'] = ('json_protocol' if 'json' in text else
            'request_step_limit' if 'budget' in text or 'request limit' in text else
            'connection_reset' if 'connectionreset' in text else
            'provider_overload' if 'system_cpu_overloaded' in text or 'system cpu overloaded' in text else
            'http_failure' if 'httperror' in text or 'model error ' in text else error)
    elif summary_path.is_file():
        summary = read(summary_path)
        record, score = summary.get('record') or {}, summary.get('score') or {}
        result.update(error_class=record.get('error_class'), submitted=score.get('submitted'), correct=score.get('correct'))
        valid = (not summary.get('unknown_usage') and not summary.get('errors')
                 and result['error_class'] != 'infra_failure' and not score.get('scorer_error')
                 and not any(row.get('error') for row in score.get('rows', [])))
        result['quality_valid'] = bool(valid)
        result['outcome'] = ('unscored_infrastructure_or_scorer' if not valid else
            'correct' if result['correct'] else 'submitted_incorrect' if result['submitted'] else 'agent_no_submission')
    elif (directory / 'summary.json').is_file():
        summary = read(directory / 'summary.json')
        result['outcome'] = summary.get('state', 'diagnostic_unknown')
    elif (directory / 'preflight.stdout.log').is_file():
        text = (directory / 'preflight.stdout.log').read_text(encoding='utf-8', errors='replace')
        proof = directory / 'preflight/preflight.json'
        result['outcome'] = 'offline_gate_only'
        if not proof.is_file() and 'Owned trial directory required.' in text:
            result.update(outcome='local_preflight_path_error', error_class='infra_failure',
                          failure_category='canonical_path_ownership')
        elif proof.is_file():
            result['outcome'] = 'offline_preflight_ready' if read(proof).get('ready_for_model') else 'offline_preflight_blocked'
    return result


def local_inventory(paths, start, end):
    journals = [p for p in paths if p.suffix == '.jsonl' and
                (p.name in ('starts.jsonl', 'receipts.jsonl') or p.parent.name in ('attempt-starts', 'usage-ledger'))]
    starts, receipts, problems = load_events(journals)
    calls, projects = [], {}
    for identity in starts.keys() | receipts.keys():
        s, r = starts.get(identity), receipts.get(identity)
        a, b = s['event'] if s else {}, r['event'] if r else {}
        started = stamp(a.get('time_utc') or b.get('time_utc'))
        if started is None:
            continue
        elapsed = b.get('elapsed_seconds')
        finished = started + timedelta(seconds=elapsed) if type(elapsed) in (int, float) else started
        if finished < start or started >= end:
            continue
        source = (r or s)['paths'][0]
        relative, benchmark, task, profile = project_location(source)
        key = relative.as_posix()
        if key not in projects:
            projects[key] = {**describe_project(relative), 'benchmark': benchmark, 'task_id': task,
                             'profile': profile, 'model': model_name(a.get('requested_model') or b.get('requested_model') or a.get('model') or b.get('model'))}
        if projects[key]['outcome'].startswith(('offline_preflight_', 'offline_gate_')):
            projects[key].update(outcome='interrupted_after_preflight_without_trial_summary',
                                 quality_valid=False, error_class='unrecorded_or_interrupted')
        tokens = usage(b)
        conflict = bool(s and s['conflict'] or r and r['conflict'])
        if conflict:
            tokens['usage_known'] = False
        calls.append({'attempt_id': identity, 'project_id': key, 'benchmark': benchmark,
            'scope': projects[key]['scope'], 'task_id': task, 'replicate': projects[key]['replicate'],
            'model': projects[key]['model'], 'component': a.get('component') or b.get('component') or 'agent',
            'started_utc': started.isoformat(), 'estimated_finished_utc': finished.isoformat(),
            'started_before_window': started < start, 'http_status': b.get('http_status'),
            'start_present': bool(s), 'receipt_present': bool(r), 'conflicting_event': conflict,
            'request_id': b.get('request_id'), 'elapsed_seconds': elapsed, **tokens,
            'project_outcome': projects[key]['outcome'], 'source_ledger': source.relative_to(ROOT).as_posix(),
            'backend_match': None, 'backend_billed_usd': None})
    # Keep zero-request tasks: preflight errors and original-input baselines are
    # neither paid attempts nor missing rows in the outcome inventory.
    for path in paths:
        if path.name not in ('record.json', 'summary.json', 'preflight.stdout.log'):
            continue
        if not start.timestamp() <= path.stat().st_mtime < end.timestamp():
            continue
        if path.name == 'record.json' and '/bird/trials/' in path.as_posix():
            relative = path.parent.relative_to(ROOT / 'runs')
            benchmark, task, profile = 'bird-interact', relative.parts[-2], 'current'
        elif path.name == 'summary.json' and path.parent.name == 'trial' and '__' in path.parent.parent.name:
            relative = path.parent.parent.relative_to(ROOT / 'runs')
            benchmark, (task, profile) = 'spider2-dbt', path.parent.parent.name.rsplit('__', 1)
        elif path.name == 'preflight.stdout.log' and '__' in path.parent.name:
            relative = path.parent.relative_to(ROOT / 'runs')
            benchmark, (task, profile) = 'spider2-dbt', path.parent.name.rsplit('__', 1)
        else:
            continue
        key = relative.as_posix()
        if key not in projects:
            model = 'unknown'
            for parent in path.parents:
                if parent == ROOT / 'runs':
                    break
                if (parent / 'manifest.json').is_file():
                    model = read(parent / 'manifest.json').get('model') or model
                    break
            projects[key] = {**describe_project(relative), 'benchmark': benchmark, 'task_id': task,
                             'profile': profile, 'model': model_name(model)}
    return sorted(calls, key=lambda r: (r['started_utc'], r['attempt_id'])), projects, problems


def fetch_recent_billing():
    """The API-key endpoint supplies at most1000 recent rows, not all history."""
    formal.common.credentials()
    address = urlsplit(os.environ['BIRD_API_BASE'])
    response = requests.get(address.scheme + '://' + address.netloc + '/api/log/token',
        headers={'Authorization': 'Bearer ' + os.environ['BIRD_API_KEY']},
        timeout=(5, 15), allow_redirects=False)
    response.raise_for_status()
    body = response.json()
    if body.get('success') is not True or not isinstance(body.get('data'), list):
        raise ValueError('Recent billing log response is unavailable.')
    fields = ('created_at', 'type', 'model_name', 'quota', 'prompt_tokens', 'completion_tokens',
              'use_time', 'is_stream', 'group', 'request_id', 'upstream_request_id')
    result = []
    for index, row in enumerate(body['data']):
        safe = {key: row.get(key) for key in fields}
        safe['audit_row'] = index + 1
        safe['source_row_sha256'] = sha(row)
        result.append(safe)
    return result


def match_billing(calls, billing, tolerance=3):
    signatures, ids = defaultdict(list), defaultdict(list)
    for index, call in enumerate(calls):
        if call.get('request_id'):
            ids[call['request_id']].append(index)
        if call['usage_known'] and not call['conflicting_event']:
            signatures[(call['model'], call['input_tokens'], call['output_tokens'])].append(index)
    used, matches = set(), []
    for row in billing:
        if row.get('type') != 2:
            matches.append({'audit_row': row['audit_row'], 'status': 'non_consumption_record'})
            continue
        exact = ids.get(row.get('request_id'), [])
        method = 'request_id'
        candidates = exact
        if not candidates:
            method = 'unique_model_tokens_completion_time'
            signature = (model_name(row['model_name']), row['prompt_tokens'], row['completion_tokens'])
            candidates = [i for i in signatures.get(signature, []) if
                abs(stamp(calls[i]['estimated_finished_utc']).timestamp() - row['created_at']) <= tolerance]
        # Never choose the nearest of ambiguous requests or reuse a local charge.
        if len(candidates) != 1 or candidates[0] in used:
            matches.append({'audit_row': row['audit_row'], 'status': 'unmatched_or_ambiguous', 'candidates': len(candidates)})
            continue
        index = candidates[0]
        used.add(index)
        calls[index]['backend_match'] = method
        calls[index]['backend_billed_usd'] = row['quota'] / UNITS_PER_USD
        matches.append({'audit_row': row['audit_row'], 'status': 'matched', 'method': method,
                        'attempt_id': calls[index]['attempt_id'], 'project_id': calls[index]['project_id']})
    return matches


def aggregate(calls, fields):
    grouped = {}
    for call in calls:
        key = tuple(call.get(field) for field in fields)
        row = grouped.setdefault(key, {**dict(zip(fields, key)), 'requests': 0, 'receipts': 0,
            'http_200': 0, 'http_or_transport_errors': 0, 'unknown_usage': 0,
            'input_tokens': 0, 'output_tokens': 0, 'cached_input_subset': 0,
            'backend_matched_requests': 0, 'backend_matched_charge_usd_partial': 0.0})
        row['requests'] += 1
        row['receipts'] += call['receipt_present']
        row['http_200'] += call['http_status'] == 200
        row['http_or_transport_errors'] += call['http_status'] != 200
        row['unknown_usage'] += not call['usage_known']
        for name in ('input_tokens', 'output_tokens', 'cached_input_subset'):
            row[name] += call[name]
        if call['backend_billed_usd'] is not None:
            row['backend_matched_requests'] += 1
            row['backend_matched_charge_usd_partial'] += call['backend_billed_usd']
    for row in grouped.values():
        row['backend_matched_charge_usd_partial'] = round(row['backend_matched_charge_usd_partial'], 6)
    return list(grouped.values())


def write_csv(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows({key: "'" + value if isinstance(value, str) and value.startswith(('=', '+', '-', '@'))
                          else value for key, value in row.items()} for row in rows)


def reconcile_windows(anchors):
    """Use nonoverlapping cumulative counters, never overlapping trial deltas."""
    result = []
    for opening, closing in zip(anchors, anchors[1:]):
        if stamp(opening['time_utc']) >= stamp(closing['time_utc']):
            raise ValueError('Financial windows must be chronologically ordered and nonoverlapping.')
        a, b = opening['quota'], closing['quota']
        for quota in (a, b):
            if (any(type(quota.get(key)) is not int for key in ('total_used', 'total_granted', 'total_available'))
                    or quota['total_used'] + quota['total_available'] != quota['total_granted']):
                raise ValueError('Inconsistent account quota snapshot.')
        debit, credits = b['total_used'] - a['total_used'], b['total_granted'] - a['total_granted']
        if debit < 0 or a['total_available'] + credits - debit != b['total_available']:
            raise ValueError('Account counters cannot be reconciled monotonically.')
        result.append({'window': opening['following_window'], 'start_utc': opening['time_utc'],
            'end_utc': closing['time_utc'], 'opening_balance_usd': a['total_available'] / UNITS_PER_USD,
            'closing_balance_usd': b['total_available'] / UNITS_PER_USD,
            'observed_account_debit_usd': debit / UNITS_PER_USD,
            'additional_granted_usd': credits / UNITS_PER_USD,
            'opening_source': opening.get('source'), 'closing_source': closing.get('source'),
            'cost_scope': 'Nonoverlapping observed account window, not a model-specific or per-task invoice.'})
    return result


def campaign_anchors(closing):
    prefix = ROOT / 'runs'
    definitions = [
        ('Claude_remaining_before_GPT', prefix / 'latest_our_claude_repeats_20261105/replicate-02-bird-recovery03/manifest.json', 'actual_preparation_quota'),
        ('GPT_initial', prefix / 'latest_our_gpt_repeats_20261106/replicate-01/manifest.json', 'opening_quota'),
        ('DeepSeek_formal_and_earlier_diagnostics', prefix / 'latest_our_deepseek_repeats_20261106/replicate-01/manifest.json', 'opening_quota'),
        ('Mixed_small_protocol_checks', ROOT / 'packages/tableflow-bench/extraction/evaluation_artifacts/latest_our_campaign_20261105/deepseek_paid_window_paused_20261107.json', 'closing_quota'),
        ('GPT_overnight_BIRD', prefix / 'latest_our_gpt_repeats_20261106/replicate-01-bird-transport-recovery04/manifest.json', 'actual_preparation_quota')]
    anchors = []
    for label, path, field in definitions:
        data = read(path)
        anchors.append({'following_window': label, 'quota': data[field],
            'time_utc': data.get('closing_checked_utc') or data['created_utc'],
            'source': path.relative_to(ROOT).as_posix() + '#' + field,
            'source_sha256': sha(data)})
    anchors.append({'following_window': None, 'quota': closing,
        'time_utc': datetime.now(timezone.utc).isoformat(), 'source': 'read_only_account_usage_endpoint'})
    return anchors


def run(output, start, end, fetch_billing=False):
    if output.exists():
        raise ValueError('Use a fresh financial audit directory; do not overwrite previous evidence.')
    if start >= end:
        raise ValueError('An increasing audit window is required.')
    files = subprocess.check_output(['rg', '--files', '--hidden', '--no-ignore', 'runs',
        '-g', '*.json', '-g', '*.jsonl', '-g', 'preflight.stdout.log'], cwd=ROOT, text=True, encoding='utf-8')
    paths = [ROOT / line for line in files.splitlines()]
    calls, projects, problems = local_inventory(paths, start, end)
    billing = fetch_recent_billing() if fetch_billing else []
    closing = formal.query_quota() if fetch_billing else None
    anchors = campaign_anchors(closing) if closing else []
    windows = reconcile_windows(anchors) if anchors else []
    matched = match_billing(calls, billing)
    by_project = {r['project_id']: r for r in aggregate(calls, ('project_id',))}
    project_rows = []
    for key, project in projects.items():
        counts = by_project.get(key, {'requests': 0, 'receipts': 0, 'input_tokens': 0, 'output_tokens': 0,
            'cached_input_subset': 0, 'unknown_usage': 0, 'backend_matched_requests': 0,
            'backend_matched_charge_usd_partial': 0.0})
        complete = counts['requests'] == counts['backend_matched_requests']
        project_rows.append({**project, **counts, 'window_api_charge_fully_matched': complete,
            'fully_matched_window_api_charge_usd': counts['backend_matched_charge_usd_partial'] if complete else None})
    summary = {'created_utc': datetime.now(timezone.utc).isoformat(), 'window_start_utc': start.isoformat(),
        'currency_scope': 'Legacy *_usd fields are numeric station balance units at 500000 quota ticks/unit; '
                          'no claim of USD cash or foreign-exchange conversion.',
        'window_end_utc': end.isoformat(), 'model_calls_by_audit': 0, 'formal_results_changed': False,
        'local_requests': len(calls), 'project_attempts': len(project_rows),
        'missing_receipts': sum(not r['receipt_present'] for r in calls),
        'missing_starts': sum(not r['start_present'] for r in calls),
        'conflicting_events_in_window': sum(r['conflicting_event'] for r in calls),
        'by_model': aggregate(calls, ('model',)),
        'by_model_benchmark_scope': aggregate(calls, ('model', 'benchmark', 'scope')),
        'by_model_benchmark_component': aggregate(calls, ('model', 'benchmark', 'component')),
        'by_model_project_outcome': aggregate(calls, ('model', 'project_outcome')),
        'project_outcome_counts': dict(Counter(r['outcome'] for r in project_rows)),
        'recent_backend': {'rows': len(billing), 'is_complete_history': False,
            'earliest_epoch': min((r['created_at'] for r in billing), default=None),
            'latest_epoch': max((r['created_at'] for r in billing), default=None),
            'consumption_quota_units': sum(r['quota'] for r in billing if r['type'] == 2),
            'consumption_usd': sum(r['quota'] for r in billing if r['type'] == 2) / UNITS_PER_USD,
            'matching': dict(Counter(r['status'] for r in matched))},
        'account_window_anchors': anchors, 'nonoverlapping_account_windows': windows,
        'current_account_quota': closing,
        'limitations': ['HTTP200 is not benchmark correctness.',
            'Unknown usage and unreceipted requests are not free.',
            'Backend token logs expose at most1000 recent records; full history needs account-authorized export.',
            'Partial matched backend charges are not the total cost of a task or model.',
            'Project request counts and matched charges cover the audit window, not the lifetime of a cross-boundary trial.',
            'No unverified per-token price, group multiplier or allocation by request-count share is applied.',
            'Zero-request entries use filesystem write time for inventory inclusion, not for billing attribution.']}
    output.mkdir(parents=True)
    write_csv(output / 'requests.csv', calls)
    write_csv(output / 'project_attempts.csv', sorted(project_rows, key=lambda r: r['project_id']))
    formal.write(output / 'summary.json', summary)
    formal.write(output / 'recent_backend_billing.json', billing)
    formal.write(output / 'recent_backend_matches.json', matched)
    formal.write(output / 'journal_problems_all_scanned_history.json', problems)
    print(json.dumps({key: summary[key] for key in ('local_requests', 'project_attempts',
        'missing_receipts', 'conflicting_events_in_window', 'by_model', 'recent_backend',
        'nonoverlapping_account_windows')}, ensure_ascii=True), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end')
    parser.add_argument('--fetch-recent-billing', action='store_true')
    args = parser.parse_args()
    run(args.output.resolve(), stamp(args.start), stamp(args.end) if args.end else datetime.now(timezone.utc),
        args.fetch_recent_billing)
