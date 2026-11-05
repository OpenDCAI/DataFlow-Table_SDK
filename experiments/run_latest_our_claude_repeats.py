"""Independent Claude R2/R3, with one frozen product and a shared spending guard."""

import argparse
from pathlib import Path
import subprocess
import sys

import audit_claude_our_formal as auditor
import run_claude_our_formal as formal


R1 = formal.ROOT / 'runs/claude_our_bird_20261101_finish01'


def source_fingerprint(root):
    import hashlib
    return {p.relative_to(root).as_posix(): hashlib.sha256(
        p.read_text(encoding='utf-8').replace('\r\n', '\n').encode()).hexdigest()
        for p in root.rglob('*.py')}


def round_finished(root):
    bird = formal.read(root / 'bird/progress.json')
    spider = formal.read(root / 'spider/progress.json')
    jobs = spider.get('jobs', [])
    return (bird.get('state') == 'completed'
            and bird.get('arms', {}).get('current', {}).get('valid') == 300
            and spider.get('state') == 'completed' and len(jobs) == 67
            and all(j['state'] in ('completed', 'preflight_blocked') for j in jobs)
            and not spider.get('circuit_breaker'))


def prepare_round(campaign, repeat):
    plan = formal.read(campaign / 'campaign.json')
    root = campaign / ('replicate-%02d' % repeat)
    if root.exists():
        raise ValueError('A new replicate must never overwrite an existing directory.')
    manifest = formal.prepare(root)
    expected = plan['product_fingerprint']
    if source_fingerprint(root / 'stable_profile_r1/source') != expected:
        raise ValueError('Product changed since R1; no model dispatch permitted.')
    config = formal.read(root / 'bird/runtime.json')
    old_config = formal.read(R1 / 'bird/runtime.json')
    for key in ('model', 'task_ids', 'model_step_limit', 'common_action_max_tokens',
                'max_official_actions', 'infra_watchdog_seconds', 'request_timeout_seconds'):
        if config[key] != old_config[key]:
            raise ValueError('BIRD R1 configuration changed: ' + key)
    config.update(opening_quota={
        'available_units': plan['opening_quota']['total_available'],
        'available_usd': plan['opening_quota']['total_available'] / 500000},
        continuation_startup_gate=True,
        common_transport_revision='sse_error_usage_tail_retained_outcomes_20261101')
    formal.write(root / 'bird/runtime.json', config)
    manifest.update(replicate=repeat, campaign=str(campaign),
        opening_quota=plan['opening_quota'],
        campaign_budget_origin=str(campaign),
        independent_replicate=True, historical_answers_reused=False,
        r1_reference=str(R1), product_equal_to_r1=True)
    # Budget sharing is not a continuation: the auditor must not union different runs.
    manifest['shared_budget_origin'] = None
    formal.write(root / 'manifest.json', manifest)
    return root


def prepare(campaign):
    if campaign.exists():
        raise ValueError('Fresh campaign directory required.')
    expected = source_fingerprint(R1 / 'stable_profile_r1/source')
    if not expected or source_fingerprint(formal.ROOT / 'src') != expected:
        # src also contains other modules; compare just the frozen product directories.
        current = source_fingerprint(formal.ROOT / 'src')
        if not expected or any(current.get(k) != v for k, v in expected.items()):
            raise ValueError('The measured product source has changed.')
    formal.common.credentials()
    quota = formal.query_quota()
    if quota['total_available'] < 15000000:
        raise ValueError('Less than $30 available; do not start a fresh full run.')
    campaign.mkdir(parents=True)
    formal.write(campaign / 'campaign.json', {
        'created_utc': formal.now(), 'model': 'claude-sonnet-5', 'agent': 'our',
        'replicates': [2, 3], 'retained_r1': str(R1),
        'opening_quota': quota, 'observed_stop_usd': 100, 'reserve_usd': 20,
        'product_fingerprint': expected,
        'baseline_scope': 'Previously measured CLI baselines, not contemporary reruns',
        'workers': {'bird': 4, 'spider': 4}, 'model_steps': 20,
        'cross_replicate_answer_reuse': False,
        'controller_sha256': formal.digest(Path(__file__))})
    root = prepare_round(campaign, 2)
    formal.write(campaign / 'progress.json', {'state': 'prepared', 'repeat': 2,
        'current_result_dir': str(root), 'updated_utc': formal.now()})
    print({'prepared': str(root), 'available_usd': quota['total_available'] / 500000,
           'model_calls': 0}, flush=True)


def run(campaign):
    plan = formal.read(campaign / 'campaign.json')
    if formal.digest(Path(__file__)) != plan['controller_sha256']:
        raise ValueError('Campaign controller changed after preparation.')
    with (campaign / 'admission.lock').open('x') as lock:
        lock.write(str(__import__('os').getpid()))
    try:
        for repeat in plan['replicates']:
            root = campaign / ('replicate-%02d' % repeat)
            if not root.exists():
                root = prepare_round(campaign, repeat)
            if formal.read(root / 'progress.json')['state'] != 'prepared':
                raise ValueError('Previously started rounds require explicit audited recovery.')
            formal.write(campaign / 'progress.json', {'state': 'running', 'repeat': repeat,
                'current_result_dir': str(root), 'updated_utc': formal.now()})
            formal.common.credentials()
            sys.path.insert(0, str(root / 'bird/runtime'))
            import run_comparison as bird
            bird.start_service(root / 'bird', 1, 8400)
            subprocess.run([sys.executable, str(root / 'bird/runtime/preflight_official.py'),
                '--output', str(root / 'bird')], cwd=formal.ROOT, check=True)
            formal.run(root)
            auditor.audit(root)
            if not round_finished(root):
                formal.write(campaign / 'progress.json', {'state': 'needs_attention',
                    'repeat': repeat, 'current_result_dir': str(root),
                    'reason': 'Round not fully scanned; do not hide it by starting the next run.',
                    'updated_utc': formal.now()})
                return
        formal.write(campaign / 'progress.json', {'state': 'completed', 'repeat': 3,
            'current_result_dir': str(root), 'updated_utc': formal.now()})
    except Exception as error:
        state = formal.read(campaign / 'progress.json')
        formal.write(campaign / 'progress.json', {**state, 'state': 'needs_attention',
            'error_type': type(error).__name__, 'updated_utc': formal.now()})
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args()
    (prepare if args.prepare_only else run)(args.output.resolve())
