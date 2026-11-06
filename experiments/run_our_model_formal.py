"""Explicit-model entry point for future repeats; never dispatch on a group assumption."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import run_claude_our_formal as formal
import run_latest_our_claude_repeats as repeats
import resume_spider_formal as recovery
from eval_quota import spent_usd


MODELS = ('claude-sonnet-5', 'gpt-5.6-terra', 'deepseek-v4-flash')
DEFAULT_CAMPAIGN_STOP_USD = 300
DEFAULT_BUDGET_AUTHORIZATION = 'explicit_user_reply_20261106_f3f2552f0b714c76ab1c60d559de51f2'


def validate_model(model):
    if model not in MODELS:
        raise ValueError('An explicit supported model is required; no Claude fallback.')
    return model


def service_ports(model, replicate):
    validate_model(model)
    if replicate not in (1, 2, 3):
        raise ValueError('Independent replicate must be 1, 2 or 3.')
    first = 12000 + MODELS.index(model) * 2000 + (replicate - 1) * 400
    return [first + worker * 100 for worker in range(4)]


def check_binding(plan, bird_config, confirmation):
    model = validate_model(plan['model'])
    if bird_config['model'] != model or confirmation.get('model') != model:
        raise ValueError('Agent, BIRD simulator and explicitly confirmed route must match.')
    if plan['shared_model_steps_per_task'] != 20 or bird_config['model_step_limit'] != 20:
        raise ValueError('The frozen 20-request policy changed.')
    if plan.get('trial_memory_limit_mib') != 8192:
        raise ValueError('The approved Spider memory guard is required.')
    kinds = plan['active_benchmarks']
    if not kinds or len(set(kinds)) != len(kinds) or not set(kinds) <= {'spider', 'bird'}:
        raise ValueError('Explicit nonempty benchmark subset required.')
    return model


def verify_product(root):
    expected = repeats.source_fingerprint(repeats.R1 / 'stable_profile_r1/source')
    sources = (root / 'stable_profile_r1/source', root / 'bird_source/sources/current')
    if not expected or any(repeats.source_fingerprint(source) != expected for source in sources):
        raise ValueError('Frozen product snapshots no longer match accepted R1.')


def prepare(root, model, replicate, benchmarks=('spider', 'bird')):
    validate_model(model)
    if replicate not in (1, 2, 3):
        raise ValueError('Independent replicate must be 1, 2 or 3.')
    if not benchmarks or len(set(benchmarks)) != len(benchmarks) or not set(benchmarks) <= {'spider', 'bird'}:
        raise ValueError('Explicit nonempty benchmark subset required.')
    reference = repeats.source_fingerprint(repeats.R1 / 'stable_profile_r1/source')
    campaign_path = root.parent / 'campaign.json'
    campaign = formal.read(campaign_path) if campaign_path.exists() else None
    if campaign and (campaign['model'] != model or campaign['product_fingerprint'] != reference):
        raise ValueError('Existing campaign model/product does not match this preparation.')
    prior_model = formal.common.MODEL
    try:
        formal.common.MODEL = model
        plan = formal.prepare(root)
    finally:
        formal.common.MODEL = prior_model
    if repeats.source_fingerprint(root / 'stable_profile_r1/source') != reference:
        raise ValueError('The accepted R1 product changed; no dispatch permitted.')
    if campaign is None:
        campaign = {'created_utc': formal.now(), 'model': model, 'agent': 'our',
                    'replicates': [1, 2, 3], 'model_steps': 20, 'product_fingerprint': reference,
                    'opening_quota': plan['opening_quota'],
                    'observed_stop_usd': DEFAULT_CAMPAIGN_STOP_USD,
                    'budget_authorization': DEFAULT_BUDGET_AUTHORIZATION,
                    'reserve_usd': 20, 'cross_replicate_answer_reuse': False,
                    'baseline_scope': 'Previously measured CLI baselines, not contemporary reruns.'}
        with campaign_path.open('x', encoding='utf-8') as stream:
            import json
            json.dump(campaign, stream, ensure_ascii=False, indent=2)
    config = formal.read(root / 'bird/runtime.json')
    config['model'] = model
    config['service_ports'] = service_ports(model, replicate)
    config['simulator_service_ports'] = [port + 1 for port in config['service_ports']]
    config['opening_quota'] = {'available_units': campaign['opening_quota']['total_available'],
                               'available_usd': campaign['opening_quota']['total_available'] / 500000}
    config.update(observed_stop_usd=campaign['observed_stop_usd'], reserve_usd=campaign['reserve_usd'])
    formal.write(root / 'bird/runtime.json', config)
    # This is a new, unlaunched preparation. Only model metadata changes; public
    # task data, scoring data, product code and prompts stay byte-identical.
    source = root / 'bird_source'
    bird_plan = formal.read(source / 'plan.json')
    bird_plan.update(model=model, version='one independent Our-only replicate')
    formal.write(source / 'plan.json', bird_plan)
    hashes = formal.read(source / 'freeze_hashes.json')
    hashes['plan.json'] = formal.digest(source / 'plan.json')
    formal.write(source / 'freeze_hashes.json', hashes)
    plan.update(model=model, replicate=replicate, independent_replicate=True,
                active_benchmarks=list(benchmarks), trial_memory_limit_mib=8192,
                product_equal_to_r1=True, r1_reference=str(repeats.R1),
                campaign=str(root.parent), campaign_budget_origin=str(root.parent), shared_budget_origin=None,
                opening_quota=campaign['opening_quota'], observed_stop_usd=campaign['observed_stop_usd'],
                reserve_usd=campaign['reserve_usd'],
                required_route_confirmation=model, route_confirmed=False,
                coordinator_sha256=formal.digest(Path(__file__)))
    lock = formal.read(root / 'runtime_lock.json')
    lock[str(Path(__file__).relative_to(formal.ROOT).as_posix())] = formal.digest(Path(__file__))
    formal.write(root / 'runtime_lock.json', lock)
    plan['runtime_lock_sha256'] = formal.digest(root / 'runtime_lock.json')
    formal.write(root / 'manifest.json', plan)
    verify_product(root)
    shutil.copy2(__file__, root / 'model_controller_snapshot.py')
    return plan


def worker(root, kind):
    plan = formal.read(root / 'manifest.json')
    model = check_binding(plan, formal.read(root / 'bird/runtime.json'),
                          formal.read(root / 'route-confirmation.json'))
    if kind not in plan['active_benchmarks']:
        raise ValueError('Benchmark was not admitted.')
    recovery.verify_lock(root)
    verify_product(root)
    formal.common.MODEL = model
    os.environ.update(recovery.worker_environment(plan, kind))
    formal.worker(root, kind)


def run(root, confirmed_model):
    plan = formal.read(root / 'manifest.json')
    check_binding(plan, formal.read(root / 'bird/runtime.json'), {'model': confirmed_model})
    if (plan['coordinator_sha256'] != formal.digest(Path(__file__))
            or formal.read(root / 'progress.json')['state'] != 'prepared'):
        raise ValueError('A fresh frozen preparation is required; use audited recovery after interruption.')
    recovery.verify_lock(root)
    verify_product(root)
    if 'bird' in plan['active_benchmarks']:
        server = subprocess.run(['docker', 'info', '--format', '{{.ServerVersion}}'],
                                capture_output=True, text=True, timeout=8)
        if server.returncode != 0 or not server.stdout.strip():
            raise RuntimeError('Docker Server is unavailable; no paid worker was admitted.')
    formal.common.credentials()
    q = formal.query_quota()
    if spent_usd(plan['opening_quota'], q) >= plan['observed_stop_usd'] or q['total_available'] <= plan['reserve_usd'] * 500000:
        raise ValueError('Shared spending or reserve protection prevents dispatch.')
    # Exclusive admission happens after read-only gates, before any paid worker.
    with (root / 'model-admission.lock').open('x') as lock:
        lock.write(str(os.getpid()))
    formal.write(root / 'shared_quota.json', {'verified': True, 'checked_utc': formal.now(), 'quota': q})
    formal.write(root / 'route-confirmation.json', {'model': confirmed_model, 'time_utc': formal.now(),
                 'scope': 'Operator confirmed the gateway group; this is not a claim about hidden provider routing.'})
    children = {}
    for kind in plan['active_benchmarks']:
        try:
            with (root / (kind + '.controller.log')).open('wb') as log:
                children[kind] = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--output', str(root),
                    '--worker', kind], cwd=formal.ROOT, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                    env=recovery.worker_environment(plan, kind))
            formal.write(root / 'coordinator_pid.json', {'pid': os.getpid(),
                         'children': {name: child.pid for name, child in children.items()}})
        except Exception as error:
            # Keep supervising any admitted sibling; never strand a paid worker
            # merely because another child could not be created.
            formal.write(root / 'dispatch-stop.json', {'reason': 'worker_launch_failure',
                         'kind': kind, 'error_type': type(error).__name__})
            break
    checked, failures, interval = time.monotonic(), 0, 120
    while any(child.poll() is None for child in children.values()):
        if time.monotonic() - checked >= interval:
            try:
                q = formal.query_quota()
                formal.write(root / 'shared_quota.json', {'verified': True, 'checked_utc': formal.now(), 'quota': q})
                failures, interval = 0, 120
                if spent_usd(plan['opening_quota'], q) >= plan['observed_stop_usd'] or q['total_available'] <= plan['reserve_usd'] * 500000:
                    formal.write(root / 'dispatch-stop.json', {'reason': 'shared_budget_or_reserve'})
            except Exception as error:
                failures += 1
                response = getattr(error, 'response', None)
                status = getattr(response, 'status_code', None)
                try:
                    interval = max(120, int(response.headers.get('retry-after', '120'))) if response is not None else 120
                except ValueError:
                    interval = 120
                old = formal.read(root / 'shared_quota.json')
                formal.write(root / 'shared_quota.json', {**old, 'verified': False, 'http_status': status})
                if failures >= 3 or status in (401, 402, 403):
                    formal.write(root / 'dispatch-stop.json', {'reason': 'shared_quota_unverified'})
            checked = time.monotonic()
        if (root / 'dispatch-stop.json').exists() and not (root / 'bird/dispatch-stop.json').exists():
            formal.write(root / 'bird/dispatch-stop.json', formal.read(root / 'dispatch-stop.json'))
        formal.write(root / 'progress.json', {'state': 'running', 'updated_utc': formal.now(),
                     'children': {kind: {'pid': child.pid, 'running': child.poll() is None,
                                  'exit_code': child.poll()} for kind, child in children.items()},
                     'stop_requested': (root / 'dispatch-stop.json').exists()})
        time.sleep(5)
    formal.write(root / 'progress.json', {'state': 'controllers_closed', 'updated_utc': formal.now(),
                 'children': {kind: {'pid': child.pid, 'exit_code': child.returncode}
                              for kind, child in children.items()}})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--model', choices=MODELS)
    parser.add_argument('--replicate', type=int, choices=(1, 2, 3), default=1)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--benchmarks', choices=('spider', 'bird'), nargs='+', default=['spider', 'bird'])
    parser.add_argument('--confirmed-model', choices=MODELS)
    parser.add_argument('--worker', choices=('spider', 'bird'))
    args = parser.parse_args()
    root = args.output.resolve()
    if args.prepare_only:
        prepare(root, args.model, args.replicate, args.benchmarks)
    elif args.worker:
        worker(root, args.worker)
    else:
        run(root, args.confirmed_model)
