"""Bounded same-repeat Claude BIRD transport recovery; never retry valid outcomes."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

import audit_claude_our_formal as auditor
import finish_claude_bird_repeats as rollover
import resume_bird_formal as recovery
import run_claude_our_formal as formal


NETWORK_ERRORS = {'ReadTimeout', 'ConnectTimeout', 'ConnectionError', 'ChunkedEncodingError'}


def decision(parent, bird, *, live, root_stop, bird_stop, receipts, retained,
             expected_model='claude-sonnet-5'):
    if live:
        return 'observing_live_owner'
    if rollover.readiness(parent, bird, False) == 'ready':
        return 'closed_sweep'
    if (parent.get('state') != 'controllers_closed'
            or parent.get('children', {}).get('bird', {}).get('exit_code') != 0):
        return 'needs_controller_review'
    if root_stop is not None:
        return 'needs_budget_or_authorization_review'
    if (bird.get('state') != 'stopped'
            or bird_stop.get('reason') != 'three_consecutive_infrastructure_failures'
            or any(worker.get('pid') for worker in bird.get('workers', []))):
        return 'needs_stop_review'
    accounting = bird.get('accounting', {})
    if accounting.get('unclosed', 0) or accounting.get('duplicate_ids', 0):
        return 'needs_ledger_review'
    if bird.get('arms', {}).get('current', {}).get('valid', 0) <= retained:
        return 'no_valid_progress'
    failures = 0
    for row in receipts:
        status, error = row.get('http_status'), row.get('error_type')
        if row.get('requested_model') != expected_model:
            return 'needs_model_route_review'
        if status == 200 and not error and row.get('usage_known'):
            continue
        if (status in (502, 503, 504)
                or status in (None, 200) and error in NETWORK_ERRORS):
            failures += 1
        else:
            return 'needs_provider_or_runtime_review'
    return 'recover_transport' if failures else 'no_transport_evidence'


def observe(root):
    owner = formal.read(root / 'coordinator_pid.json')
    parent, bird = formal.read(root / 'progress.json'), formal.read(root / 'bird/progress.json')
    pids = {owner['pid'], *owner.get('children', {}).values()}
    pids.update(worker['pid'] for worker in bird.get('workers', []) if worker.get('pid'))
    live = any(recovery.process_alive(pid) for pid in pids)
    receipts, malformed = [], []
    if not live:
        for path in (root / 'bird/trials').rglob('receipts.jsonl'):
            receipts.extend(auditor.events(path, malformed))
    if malformed:
        return 'needs_ledger_review', bird
    plan = formal.read(root / 'manifest.json')
    state = decision(parent, bird, live=live,
                     root_stop=formal.read(root / 'dispatch-stop.json')
                     if (root / 'dispatch-stop.json').exists() else None,
                     bird_stop=formal.read(root / 'bird/dispatch-stop.json')
                     if (root / 'bird/dispatch-stop.json').exists() else {},
                     receipts=receipts, retained=plan.get('bird_prior_valid_retained', 0),
                     expected_model=plan['model'])
    return state, bird


def limits(max_recoveries, already_recovered):
    if not 0 <= already_recovered <= max_recoveries <= 3:
        raise ValueError('At most three total recovery segments are permitted.')


def run(source, origin, amendment_file, *, max_recoveries=3, already_recovered=1,
        first_service_port=16000, cooldown_seconds=90, poll_seconds=30):
    limits(max_recoveries, already_recovered)
    campaign, used = source.parent, already_recovered
    base, amendment = formal.read(source / 'manifest.json'), formal.read(amendment_file)
    if (base['model'] != 'claude-sonnet-5' or base['replicate'] != 3
            or base['shared_model_steps_per_task'] != 20
            or recovery.amended_limit(base, source, amendment) != base['observed_stop_usd']
            or not origin.is_relative_to(campaign)):
        raise ValueError('Only the approved frozen Claude R3 may be continued.')
    with (campaign / 'bird-r3-transport.guard.lock').open('x') as lock:
        lock.write(str(os.getpid()))
    status_file = campaign / 'bird-r3-transport-guard.json'

    def publish(state, **extra):
        formal.write(status_file, {'state': state, 'checked_utc': formal.now(),
            'guard_pid': os.getpid(), 'current_root': str(source),
            'total_recoveries_used': used, 'max_total_recoveries': max_recoveries,
            'observed_stop_usd': base['observed_stop_usd'], 'reserve_usd': base['reserve_usd'],
            **extra})

    try:
        while True:
            state, bird = observe(source)
            publish(state, live_controller_counts=bird.get('arms', {}).get('current', {}))
            if state == 'observing_live_owner':
                time.sleep(poll_seconds)
                continue
            if state != 'recover_transport':
                return
            if used >= max_recoveries:
                publish('recovery_limit_reached')
                return
            publish('cooldown_before_finite_recovery', cooldown_seconds=cooldown_seconds)
            time.sleep(cooldown_seconds)
            # Recheck after cooldown; never admit against an owner that reappeared.
            if observe(source)[0] != 'recover_transport':
                publish('needs_changed_state_review')
                return
            destination = campaign / ('replicate-03-bird-auto-recovery' + f'{used + 1:02}')
            publish('preparing_finite_recovery', next_root=str(destination))
            recovery.prepare(destination, source, origin,
                             first_service_port=first_service_port + 500 * (used - already_recovered),
                             budget_amendment=amendment_file)
            plan = formal.read(destination / 'manifest.json')
            if (plan['model'], plan['replicate'], plan['opening_quota'], plan['observed_stop_usd']) != (
                    base['model'], base['replicate'], base['opening_quota'], base['observed_stop_usd']):
                raise ValueError('Model, replicate or cumulative budget changed.')
            used += 1
            source = destination
            with (source / 'coordinator.stdout.log').open('wb') as stdout, (
                    source / 'coordinator.stderr.log').open('wb') as stderr:
                child = subprocess.Popen([sys.executable, '-u', str(formal.ROOT / 'experiments/resume_bird_formal.py'),
                    '--output', str(source)], cwd=formal.ROOT, stdout=stdout, stderr=stderr,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                while child.poll() is None:
                    publish('recovery_child_running', child_pid=child.pid)
                    time.sleep(poll_seconds)
            if child.returncode != 0:
                publish('needs_child_exit_review', child_exit_code=child.returncode)
                return
    except Exception as error:
        publish('needs_guard_review', error_type=type(error).__name__)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--bird-origin', required=True, type=Path)
    parser.add_argument('--budget-amendment', required=True, type=Path)
    parser.add_argument('--max-recoveries', type=int, default=3)
    parser.add_argument('--already-recovered', type=int, default=1)
    parser.add_argument('--first-service-port', type=int, default=16000)
    args = parser.parse_args()
    run(args.source.resolve(), args.bird_origin.resolve(), args.budget_amendment.resolve(),
        max_recoveries=args.max_recoveries, already_recovered=args.already_recovered,
        first_service_port=args.first_service_port)
