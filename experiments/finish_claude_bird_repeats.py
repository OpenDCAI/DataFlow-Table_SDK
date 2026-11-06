"""Advance completed BIRD R2 to fresh BIRD R3, with one approved shared budget."""

import argparse
import os
from pathlib import Path
import time

import resume_bird_formal as recovery
import resume_spider_formal as supervisor
import run_claude_our_formal as formal


def readiness(parent, bird, live):
    if live:
        return 'waiting_for_r2_processes'
    if parent.get('state') != 'controllers_closed' or parent.get('children', {}).get('bird', {}).get('exit_code') != 0:
        return 'needs_controller_review'
    current = bird.get('arms', {}).get('current', {})
    if (bird.get('state') != 'completed' or current.get('completed') != 300
            or current.get('valid', 0) + current.get('infra', 0) != 300
            or any(worker.get('pid') for worker in bird.get('workers', []))):
        return 'r2_sweep_incomplete'
    return 'ready'


def run(r2, r3_source, r3_origin, output, amendment_file, poll_seconds=30):
    campaign = r2.parent
    amendment = formal.read(amendment_file)
    plan = formal.read(r2 / 'manifest.json')
    if plan['replicate'] != 2 or plan['model'] != 'claude-sonnet-5':
        raise ValueError('Only this Claude R2 may admit the next round.')
    if recovery.amended_limit(plan, r2, amendment) != plan['observed_stop_usd']:
        raise ValueError('R2 must already use the approved cumulative budget.')
    next_plan = formal.read(r3_source / 'manifest.json')
    if next_plan['replicate'] != 3 or next_plan['model'] != plan['model']:
        raise ValueError('R3 source is not the independent same-model repeat.')
    if output.exists() or any(not path.resolve().is_relative_to(campaign.resolve())
                              for path in (r3_source, r3_origin, output)):
        raise ValueError('A fresh R3 output in the same campaign is required.')
    with (campaign / 'bird-r3-after-r2-200.guard.lock').open('x') as lock:
        lock.write(str(os.getpid()))
    status_file = campaign / 'bird-r3-admission.json'
    while True:
        owner = formal.read(r2 / 'coordinator_pid.json')
        parent, bird = formal.read(r2 / 'progress.json'), formal.read(r2 / 'bird/progress.json')
        pids = [owner['pid'], *owner.get('children', {}).values()]
        pids += [worker['pid'] for worker in bird.get('workers', []) if worker.get('pid')]
        live = any(recovery.process_alive(pid) for pid in pids)
        state = readiness(parent, bird, live)
        formal.write(status_file, {'state': state, 'checked_utc': formal.now(), 'pid': os.getpid(),
                                  'r2_source': str(r2), 'r3_output': str(output)})
        if state == 'waiting_for_r2_processes':
            time.sleep(poll_seconds)
            continue
        if state != 'ready':
            return
        break
    try:
        # R3 links only to its own already-closed Spider lineage, never R2 answers.
        recovery.prepare(output, r3_source, r3_origin, first_service_port=12000,
                         budget_amendment=amendment_file)
        new = formal.read(output / 'manifest.json')
        if new['replicate'] != 3 or new['bird_prior_valid_retained'] != 0 or new['bird_pending'] != 300:
            raise ValueError('R3 must start empty; no earlier-repeat BIRD answers may be reused.')
        new.update(independent_bird_replicate=True, earlier_bird_answers_reused=False,
                   r2_gate_only=str(r2), rollover_controller_sha256=formal.digest(Path(__file__)))
        formal.write(output / 'manifest.json', new)
        formal.write(status_file, {'state': 'r3_preflight', 'checked_utc': formal.now(),
                                  'r3_output': str(output), 'retained_r2_bird_answers': 0})
        recovery.preflight(output)
        formal.write(status_file, {'state': 'r3_running', 'checked_utc': formal.now(),
                                  'r3_output': str(output), 'observed_stop_usd': new['observed_stop_usd']})
        supervisor.run(output)
        formal.write(status_file, {'state': 'r3_closed_inspect_results', 'checked_utc': formal.now(),
                                  'r3_output': str(output)})
    except Exception as error:
        formal.write(status_file, {'state': 'needs_review', 'checked_utc': formal.now(),
                                  'error_type': type(error).__name__, 'detail': str(error)})
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--r2', required=True, type=Path)
    parser.add_argument('--r3-source', required=True, type=Path)
    parser.add_argument('--r3-origin', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--budget-amendment', required=True, type=Path)
    args = parser.parse_args()
    run(args.r2.resolve(), args.r3_source.resolve(), args.r3_origin.resolve(),
        args.output.resolve(), args.budget_amendment.resolve())
