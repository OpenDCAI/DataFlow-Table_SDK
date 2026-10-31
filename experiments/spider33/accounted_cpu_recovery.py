"""Opt-in transport recovery ABOVE the actual shared budget and request ledger.

This module does not install itself. The caller must initialize the journal
with `defer_transport_stop_for=is_cpu_overload`, install the shared20 guard,
then call install. Old experiments keep their original strict-stop policy.
"""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlparse
from uuid import uuid4

import requests

from cpu_overload_recovery_policy import bounded_dispatch, is_cpu_overload
from quota_read_recovery import wait_for_dispatch_permission


def install(budget, output, *, sleep=time.sleep, delays=(30, 60)):
    if budget.get('limit') != 20 or type(budget.get('used')) is not int:
        raise ValueError('An existing shared20 transport guard must be installed first')
    output = Path(output)
    host = urlparse(os.environ['BIRD_API_BASE']).hostname
    original = requests.sessions.Session.request
    lock = threading.RLock()

    def write(event):
        output.mkdir(parents=True, exist_ok=True)
        with (output / 'cpu-recovery.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'time_utc': datetime.now(timezone.utc).isoformat(), **event}) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    def stop(reason):
        marker = output / 'stop-requested'
        try:
            with marker.open('x', encoding='utf-8') as stream:
                stream.write(json.dumps(reason) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            pass

    def request(session, method, url, *args, **kwargs):
        tracked = (method.upper() == 'POST' and urlparse(url).hostname == host
                   and urlparse(url).path.endswith('/chat/completions'))
        if not tracked:
            return original(session, method, url, *args, **kwargs)
        with lock:
            if budget['used'] >= budget['limit'] or (output / 'stop-requested').exists():
                # Preserve the original guard's local cancellation/budget error;
                # it is not a new upstream request or a recovery chain.
                return original(session, method, url, *args, **kwargs)
            frozen = deepcopy(kwargs)
            payload_sha = hashlib.sha256(json.dumps(frozen.get('json'), sort_keys=True,
                ensure_ascii=True, separators=(',', ':')).encode('utf-8')).hexdigest()
            group = uuid4().hex
            attempts = []
            write({'event': 'chain_started', 'chain_id': group, 'payload_sha256': payload_sha,
                   'shared_used_before': budget['used'], 'limit': 20, 'delays': list(delays)})

            def dispatch():
                try:
                    wait_for_dispatch_permission(output)
                    response = original(session, method, url, *args, **deepcopy(frozen))
                except Exception:
                    stop({'reason': 'non_retryable_transport_exception', 'chain_id': group})
                    raise
                attempt = getattr(response, '_tableflow_attempt_id', None)
                if not attempt:
                    stop({'reason': 'missing_accounted_attempt_identity', 'chain_id': group})
                    raise RuntimeError('Recovery dispatch did not pass through the real request journal')
                attempts.append({'attempt_id': attempt, 'cpu_overload': is_cpu_overload(response)})
                write({'event': 'dispatch_receipt', 'chain_id': group, 'payload_sha256': payload_sha,
                       'attempt_id': attempt, 'http_status': response.status_code,
                       'cpu_overload': attempts[-1]['cpu_overload'], 'shared_used': budget['used']})
                return response

            try:
                result = bounded_dispatch(dispatch, budget=budget,
                    record=lambda event: write({'chain_id': group, **event}),
                    stop_requested=lambda: (output / 'stop-requested').exists(),
                    stop_after_failure=stop, sleep=sleep, delays=delays)
                try:
                    body = result.json()
                except ValueError:
                    body = None
                known_success = result.status_code == 200 and isinstance(body, dict) and isinstance(body.get('usage'), dict)
                if not known_success:
                    stop({'reason': 'unrecovered_or_unknown_transport_outcome', 'chain_id': group})
                write({'event': 'chain_closed', 'chain_id': group, 'payload_sha256': payload_sha,
                       'attempts': attempts, 'known_success': known_success, 'shared_used': budget['used']})
                return result
            except Exception as exc:
                stop({'reason': 'recovery_chain_exception', 'chain_id': group})
                write({'event': 'chain_failed', 'chain_id': group, 'error_type': type(exc).__name__,
                       'attempts': attempts, 'shared_used': budget['used']})
                raise

    requests.sessions.Session.request = request


def recovered_cpu_attempt_ids(output):
    """Return recoveries only after an ID-linked, known-success terminal call."""
    path = Path(output) / 'cpu-recovery.jsonl'
    if not path.exists():
        return set()
    recovered = set()
    for line in path.read_text(encoding='utf-8').splitlines():
        row = json.loads(line)
        if row.get('event') == 'chain_closed' and row.get('known_success'):
            recovered.update(attempt['attempt_id'] for attempt in row['attempts'] if attempt['cpu_overload'])
    return recovered


def deferred_cpu_receipt(row):
    return (row.get('transport_recovery_deferred') is True and row.get('http_status') == 503
            and row.get('error_type') == 'new_api_error' and row.get('error_code') == 'system_cpu_overloaded'
            and not row.get('usage_known') and row.get('usage') is None)


def verified_recovered_cpu_attempt_ids(output, receipts):
    """Independently check closed recovery evidence against the raw ledger."""
    index = {row['attempt_id']: row for row in receipts}
    if len(index) != len(receipts):
        raise ValueError('Duplicate ledger receipt identities')
    path = Path(output) / 'cpu-recovery.jsonl'
    if not path.is_file():
        return set()
    recovered, groups = set(), set()
    for line in path.read_text(encoding='utf-8').splitlines():
        chain = json.loads(line)
        if chain.get('event') != 'chain_closed' or not chain.get('known_success'):
            continue
        attempts = chain.get('attempts') or []
        identities = [row['attempt_id'] for row in attempts]
        if (chain['chain_id'] in groups or not 1 <= len(attempts) <= 3
                or len(set(identities)) != len(identities) or any(key not in index for key in identities)
                or not 1 <= chain.get('shared_used', 0) <= 20):
            raise ValueError('Invalid closed CPU recovery chain')
        groups.add(chain['chain_id'])
        rows = [index[key] for key in identities]
        last = rows[-1]
        if last.get('http_status') != 200 or not last.get('usage_known') or attempts[-1]['cpu_overload']:
            raise ValueError('CPU recovery lacks a known-success final receipt')
        snapshots = [row.get('request_snapshot', {}).get('sha256') for row in rows]
        if not all(snapshots) or len(set(snapshots)) != 1:
            raise ValueError('Recovery changed the actual upstream JSON payload')
        for attempt, row in zip(attempts[:-1], rows[:-1]):
            if not attempt['cpu_overload'] or not deferred_cpu_receipt(row) or row['attempt_id'] in recovered:
                raise ValueError('Only exact CPU rejection receipts may be recovered')
            recovered.add(row['attempt_id'])
    return recovered


def transport_failures(rows, trial, *, final=False):
    recovered = verified_recovered_cpu_attempt_ids(trial, rows) if final else {
        row['attempt_id'] for row in rows if deferred_cpu_receipt(row)}
    return [row for row in rows if (row.get('http_status') != 200 or not row.get('usage_known'))
            and row.get('attempt_id') not in recovered]
