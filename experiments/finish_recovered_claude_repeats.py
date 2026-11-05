"""Join same-run R2 segments before safely admitting the independent Claude R3."""

import argparse
from pathlib import Path
import subprocess
import sys
import time

import audit_claude_our_formal as auditor
import resume_bird_formal as recovery
import run_claude_our_formal as formal
import run_latest_our_claude_repeats as repeats


def rollover_decision(original, continuation, spider, bird_valid, live,
                      duplicates=False, malformed=False):
    if any(live):
        return 'waiting_for_live_r2'
    if any(p.get('state') != 'controllers_closed' for p in (original, continuation)):
        return 'needs_process_recovery'
    if duplicates or malformed:
        return 'needs_accounting_review'
    if bird_valid != 300:
        return 'needs_bird_recovery'
    jobs = spider.get('jobs', [])
    if (spider.get('state') != 'completed' or len(jobs) != 67
            or spider.get('circuit_breaker')
            or any(j['state'] not in ('completed', 'preflight_blocked') for j in jobs)):
        return 'needs_spider_recovery'
    if any(j.get('error_class') == 'infra_failure' for j in jobs):
        return 'needs_spider_infra_recovery'
    return 'ready'


def safe_segment(campaign, name):
    path = (campaign / name).resolve()
    if path.parent != campaign.resolve() or not name.startswith('replicate-02'):
        raise ValueError('Only explicit same-campaign R2 segments are allowed.')
    return path


def controller_live(root):
    pidfile = root / 'coordinator_pid.json'
    if not pidfile.exists():
        raise ValueError('No authoritative controller PID; do not assume it exited.')
    return recovery.process_alive(formal.read(pidfile)['pid'])


def check(campaign):
    registry = formal.read(campaign / 'recovery_segments.json')
    if registry['replicate'] != 2 or not registry['same_run_not_new_replicate']:
        raise ValueError('Recovery registry does not describe one R2.')
    original = safe_segment(campaign, registry['primary'])
    resumed = safe_segment(campaign, registry['bird_segments'][-1])
    for root in (original, resumed):
        manifest = formal.read(root / 'manifest.json')
        if manifest['replicate'] != 2 or manifest['model'] != 'claude-sonnet-5':
            raise ValueError('Cross-model or cross-run union is forbidden.')
    primary = formal.read(original / 'progress.json')
    continuation = formal.read(resumed / 'progress.json')
    live = [controller_live(root) for root in (original, resumed)]
    if any(live):
        return 'waiting_for_live_r2', resumed
    auditor.audit(resumed)
    canonical = formal.read(resumed / 'canonical_readout.json')
    decision = rollover_decision(primary, continuation,
        formal.read(original / 'spider/progress.json'), canonical['bird']['valid'], live,
        duplicates=bool(canonical['accounting']['duplicates']),
        malformed=bool(canonical['accounting']['malformed']
                       or canonical['accounting']['closed_segment_unreceipted_ids']))
    return decision, resumed


def start_r3(campaign):
    # This lock is independent of the old R2 controller and is never auto-bypassed.
    with (campaign / 'replicate03-admission.lock').open('x') as lock:
        lock.write(str(__import__('os').getpid()))
    decision, _ = check(campaign)
    if decision != 'ready':
        raise ValueError('R2 readiness changed before R3 admission: ' + decision)
    root = repeats.prepare_round(campaign, 3)
    config = formal.read(root / 'bird/runtime.json')
    config.update(service_ports=[9600, 9700, 9800, 9900],
                  simulator_service_ports=[9601, 9701, 9801, 9901])
    formal.write(root / 'bird/runtime.json', config)
    formal.write(root / 'rollover_provenance.json', {
        'r2_registry': str(campaign / 'recovery_segments.json'),
        'independent_replicate': True, 'retained_answers': 0,
        'fresh_service_ports': config['service_ports'],
        'product_profile_and_step_limit_unchanged': True})
    formal.write(campaign / 'progress.json', {'state': 'running', 'repeat': 3,
        'current_result_dir': str(root), 'updated_utc': formal.now()})
    formal.common.credentials()
    sys.path.insert(0, str(root / 'bird/runtime'))
    import run_comparison as bird
    bird.start_service(root / 'bird', 1, config['service_ports'][0])
    subprocess.run([sys.executable, str(root / 'bird/runtime/preflight_official.py'),
        '--output', str(root / 'bird')], cwd=formal.ROOT, check=True)
    formal.run(root)
    auditor.audit(root)
    formal.write(campaign / 'progress.json', {
        'state': 'completed' if repeats.round_finished(root) else 'needs_attention',
        'repeat': 3, 'current_result_dir': str(root), 'updated_utc': formal.now()})


def run(campaign, once=False):
    if not once:
        with (campaign / 'rollover-controller.lock').open('x') as lock:
            lock.write(str(__import__('os').getpid()))
    while True:
        decision, result = check(campaign)
        formal.write(campaign / 'rollover_progress.json', {
            'state': decision, 'r2_result_dir': str(result),
            'checked_utc': formal.now(), 'pid': __import__('os').getpid()})
        if once:
            print(decision, flush=True)
            return
        if decision == 'ready':
            formal.common.credentials()
            quota = formal.query_quota()
            plan = formal.read(campaign / 'campaign.json')
            spent = (plan['opening_quota']['total_available'] - quota['total_available']) / 500000
            if quota['total_available'] < 15000000 or spent >= plan['observed_stop_usd']:
                formal.write(campaign / 'rollover_progress.json', {
                    'state': 'waiting_for_credit', 'available_usd': quota['total_available'] / 500000,
                    'checked_utc': formal.now(), 'no_r3_model_dispatch': True})
                return
            start_r3(campaign)
            return
        if decision != 'waiting_for_live_r2':
            return
        time.sleep(60)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign', type=Path, required=True)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    run(args.campaign.resolve(), args.once)
