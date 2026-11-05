"""Admit a fresh Spider R3 after the R2 sweep; Docker/BIRD may remain unavailable."""

import argparse
import os
from pathlib import Path
import time

import audit_claude_our_formal as audit
import resume_bird_formal as recovery
import run_claude_our_formal as formal
import run_latest_our_claude_repeats as repeats
from eval_quota import spent_usd


TERMINAL = {'completed', 'resource_blocked', 'preflight_blocked', 'infra_watchdog'}


def ready(state, live):
    return (not live and state.get('state') == 'completed'
            and len(state.get('jobs', [])) == 7
            and not state.get('circuit_breaker')
            and all(j['state'] in TERMINAL for j in state['jobs']))


def source_state(source):
    state = formal.read(source / 'spider/progress.json')
    owner = formal.read(source / 'coordinator_pid.json')
    pids = [owner['pid'], *owner.get('children', {}).values()]
    live = any(recovery.process_alive(pid) for pid in pids)
    return state, live


def run(campaign, source, once=False):
    if not source.resolve().is_relative_to(campaign.resolve()):
        raise ValueError('The source must belong to this campaign.')
    manifest = formal.read(source / 'manifest.json')
    if manifest['replicate'] != 2 or manifest['model'] != 'claude-sonnet-5':
        raise ValueError('Only the current Claude R2 sweep may trigger R3.')
    if not once:
        with (campaign / 'spider-r3-controller.lock').open('x') as lock:
            lock.write(str(os.getpid()))
    while True:
        state, live = source_state(source)
        disposition = 'ready' if ready(state, live) else 'waiting_for_r2' if live else 'needs_r2_review'
        formal.write(campaign / 'spider-r3-admission.json', {
            'state': disposition, 'source': str(source), 'checked_utc': formal.now(),
            'pid': os.getpid(), 'policy': 'Independent run, never reuse prior answers'})
        if once:
            print(disposition, flush=True)
            return
        if disposition == 'waiting_for_r2':
            time.sleep(60)
            continue
        if disposition != 'ready':
            return
        formal.common.credentials()
        quota = formal.query_quota()
        plan = formal.read(campaign / 'campaign.json')
        if (quota['total_available'] < 15000000
                or spent_usd(plan['opening_quota'], quota) >= plan['observed_stop_usd']):
            formal.write(campaign / 'spider-r3-admission.json', {
                'state': 'waiting_for_budget', 'checked_utc': formal.now()})
            return
        with (campaign / 'replicate03-admission.lock').open('x') as lock:
            lock.write(str(os.getpid()))
        # Fresh snapshot and empty task outputs; source R2 is only an admission gate.
        root = repeats.prepare_round(campaign, 3)
        new_plan = formal.read(root / 'manifest.json')
        new_plan.update(active_benchmarks=['spider'], trial_memory_limit_mib=8192,
                        bird_state='waiting_for_docker', r2_gate_only=str(source))
        formal.write(root / 'manifest.json', new_plan)
        os.environ['TABLEFLOW_TRIAL_MEMORY_LIMIT_MIB'] = '8192'
        formal.write(campaign / 'spider-r3-admission.json', {
            'state': 'running', 'result_dir': str(root), 'checked_utc': formal.now(),
            'retained_r2_answers': 0, 'pid': os.getpid()})
        formal.run(root)
        audit.audit(root)
        formal.write(campaign / 'spider-r3-admission.json', {
            'state': 'closed_inspect_results', 'result_dir': str(root),
            'checked_utc': formal.now(), 'bird_still_pending': True})
        return


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    run(args.campaign.resolve(), args.source.resolve(), args.once)
