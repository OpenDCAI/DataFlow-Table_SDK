"""Sequence explicitly authorized auto-group campaigns without overlapping BIRD rounds."""

import argparse
import contextlib
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import psutil

import audit_claude_our_formal as auditor
import guard_bird_transport_recovery as bird_guard
import resume_bird_formal as bird_recovery
import run_our_model_formal as entry

formal = entry.formal
TERMINAL_JOBS = {'completed', 'preflight_blocked', 'resource_blocked', 'runtime_blocked', 'infra_watchdog'}


def closure(parent, bird, spider, *, live):
    if live:
        return 'observing_live_owner'
    branches = parent.get('children', {})
    if (parent.get('state') != 'controllers_closed' or set(branches) != {'bird', 'spider'}
            or any(branch.get('exit_code') != 0 for branch in branches.values())):
        return 'needs_controller_review'
    counts = bird.get('arms', {}).get('current', {})
    if (bird.get('state') != 'completed' or counts.get('completed') != 300
            or counts.get('valid', 0) + counts.get('infra', 0) != 300
            or any(worker.get('pid') for worker in bird.get('workers', []))):
        return 'needs_bird_review'
    jobs = spider.get('jobs', [])
    if (spider.get('state') != 'completed' or spider.get('circuit_breaker')
            or len(jobs) != 67 or len({job['task_id'] for job in jobs}) != 67
            or any(job.get('state') not in TERMINAL_JOBS for job in jobs)):
        return 'needs_spider_review'
    return 'closed_sweep'


def stop_on_repeated_protocol_failure(root, kind):
    """Optional cost protection; never relabel or retry a valid failed task."""
    limit = formal.read(root / 'manifest.json').get('maximum_consecutive_protocol_failures', 0)
    if not limit:
        return False
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError('Invalid explicit protocol-failure stop threshold.')
    records = []
    if kind == 'bird':
        path = root / 'bird/records.jsonl'
        if path.exists():
            records = [row['record'] for row in auditor.events(path, [])]
    else:
        paths = sorted((root / 'spider').glob('*/trial/summary.json'), key=lambda p: p.stat().st_mtime)
        records = [formal.read(path)['record'] for path in paths]
    def malformed(record):
        message = str(record.get('error') or '').lower()
        return record.get('error_class') == 'agent_failure' and any(text in message for text in (
            'valid json action object', 'invalid json', 'jsondecodeerror', 'unterminated string'))
    if len(records) < limit or not all(malformed(record) for record in records[-limit:]):
        return False
    marker = root / 'dispatch-stop.json'
    if not marker.exists():
        formal.write(marker, {'reason': 'repeated_structured_output_failures', 'benchmark': kind,
                             'threshold': limit, 'updated_utc': formal.now(),
                             'recorded_failures_unchanged': True, 'automatic_paid_retry': False})
    if kind == 'bird' and not (root / 'bird/dispatch-stop.json').exists():
        formal.write(root / 'bird/dispatch-stop.json', formal.read(marker))
    return True


def alive(pid):
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def references_root(command, root):
    for argument in command:
        try:
            path = Path(argument)
            if path.is_absolute() and path.resolve().is_relative_to(root):
                return True
        except (ValueError, OSError):
            continue
    return False


def evaluation_command(command):
    scripts = {'run_our_model_formal.py', 'resume_bird_formal.py', 'resume_spider_formal.py',
               'agent_job.py', 'windows_memory_guard.py', 'run_calculation_context_trial.py',
               'run_spider2_module_trial.py'}
    return any(Path(argument).name in scripts for argument in command)


def owner_live(root):
    if not (root / 'coordinator_pid.json').exists():
        # BIRD's zero-model preflight runs before it writes coordinator_pid.json.
        # Identify that live launcher instead of mistaking startup for a crash.
        for process in psutil.process_iter(['pid', 'cmdline']):
            command = process.info.get('cmdline') or []
            if references_root(command, root) and evaluation_command(command):
                return True
        return False
    owner = formal.read(root / 'coordinator_pid.json')
    pids = {owner['pid'], *owner.get('children', {}).values()}
    for kind, key in (('bird', 'workers'), ('spider', 'jobs')):
        path = root / kind / 'progress.json'
        if path.exists():
            pids.update(row['pid'] for row in formal.read(path).get(key, []) if row.get('pid')
                        and (kind == 'bird' or row.get('state') == 'running'))
    # Windows reuses PIDs quickly. Only a process whose arguments still name this
    # exact workspace is this job; a sibling "replicate-01-recovery" is not inside it.
    for pid in pids:
        try:
            if alive(pid):
                command = psutil.Process(pid).cmdline()
                if references_root(command, root) and evaluation_command(command):
                    return True
        except psutil.NoSuchProcess:
            continue
    return False


def validate_plan(root, model, replicate):
    plan = formal.read(root / 'manifest.json')
    entry.check_binding(plan, formal.read(root / 'bird/runtime.json'), {'model': model})
    if (plan['model'] != model or plan['replicate'] != replicate
            or plan.get('continuation_from') or plan.get('historical_answers_reused')
            or not plan.get('independent_replicate')
            or set(plan['active_benchmarks']) != {'bird', 'spider'}):
        raise ValueError('Only an independent frozen two-benchmark repeat may be admitted.')
    entry.verify_product(root)
    entry.recovery.verify_lock(root)


def preflight(root):
    formal.common.credentials()
    runtime = root / 'bird/runtime'
    sys.path.insert(0, str(runtime))
    try:
        import run_comparison as bird
        bird.start_service(root / 'bird', 1, formal.read(root / 'bird/runtime.json')['service_ports'][0])
        subprocess.run([sys.executable, str(runtime / 'preflight_official.py'), '--output', str(root / 'bird')],
                       cwd=formal.ROOT, check=True)
    finally:
        sys.path.remove(str(runtime))
    check = formal.read(root / 'bird/preflight-official.json')
    if not check.get('official_oracle_only') or check.get('real_model_calls') != 0 or len(check.get('results', [])) != 2:
        raise ValueError('Zero-model official scorer gate did not complete.')


def ports_available(ports):
    held = []
    try:
        for port in ports:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            held.append(listener)
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(('127.0.0.1', port))
        return True
    except OSError:
        return False
    finally:
        for listener in held:
            listener.close()


def select_unstarted_ports(root):
    if formal.read(root / 'progress.json')['state'] != 'prepared' or (root / 'coordinator_pid.json').exists():
        raise ValueError('Only an unstarted service set may be reallocated.')
    config = formal.read(root / 'bird/runtime.json')
    prior = config['service_ports']
    candidates = [prior] + [[start + 100 * i for i in range(4)] for start in range(
        30000 + entry.MODELS.index(config['model']) * 4000, 46000, 400)]
    for ports in candidates:
        all_ports = [value for port in ports for value in (port, port + 1)]
        if not ports_available(all_ports):
            continue
        if ports != prior:
            config.update(service_ports=ports, simulator_service_ports=[port + 1 for port in ports])
            plan = formal.read(root / 'manifest.json')
            plan['service_port_reallocation'] = {'original': prior, 'allocated': ports,
                'reason': 'Existing listener, including closed campaign services; inference unchanged.'}
            formal.write(root / 'bird/runtime.json', config)
            formal.write(root / 'manifest.json', plan)
        return ports
    raise ValueError('No isolated free service block is available; no paid dispatch.')


def combined_spider(roots):
    jobs = {}
    for root in roots:
        progress = formal.read(root / 'spider/progress.json')
        jobs.update({job['task_id']: job for job in progress.get('jobs', [])})
        path = root / 'runtime_exclusions.json'
        if path.exists():
            for task, reason in formal.read(path).items():
                if jobs[task]['state'] == 'worker_error':
                    jobs[task] = {**jobs[task], 'state': 'runtime_blocked', 'unscored_reason': reason}
    latest = formal.read(roots[-1] / 'spider/progress.json')
    return {**latest, 'jobs': list(jobs.values())}


def launch_spider_continuation(previous, destination):
    entry.recovery.prepare(destination, previous, allow_live_bird=True, exclude_projection_errors=True)
    with (destination / 'coordinator.stdout.log').open('xb') as stdout, (destination / 'coordinator.stderr.log').open('xb') as stderr:
        return subprocess.Popen([sys.executable, '-u', str(formal.ROOT / 'experiments/resume_spider_formal.py'),
            '--output', str(destination)], cwd=formal.ROOT, stdout=stdout, stderr=stderr,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def set_unstarted_budget(root, limit=350):
    """Apply the explicit goal's financial ceiling before a new run is admitted."""
    if formal.read(root / 'progress.json')['state'] != 'prepared' or (root / 'coordinator_pid.json').exists():
        raise ValueError('Do not rewrite an admitted run.')
    plan = formal.read(root / 'manifest.json')
    campaign = formal.read(root.parent / 'campaign.json')
    if campaign['opening_quota'] != plan['opening_quota']:
        raise ValueError('Budget origin changed.')
    campaign.update(observed_stop_usd=limit, budget_authorization='user_goal_20261106_auto_models_350')
    plan.update(observed_stop_usd=limit, budget_authorization=campaign['budget_authorization'])
    config = formal.read(root / 'bird/runtime.json')
    config['observed_stop_usd'] = limit
    formal.write(root.parent / 'campaign.json', campaign)
    formal.write(root / 'manifest.json', plan)
    formal.write(root / 'bird/runtime.json', config)


def validate_chain(roots, origin):
    original = formal.read(origin / 'manifest.json')
    if not roots or roots[0] != origin:
        raise ValueError('Continuation chain must start at the independent repeat.')
    previous = None
    for root in roots:
        plan = formal.read(root / 'manifest.json')
        if (not root.is_relative_to(origin.parent)
                or (plan['model'], plan['replicate'], plan['opening_quota']) !=
                   (original['model'], original['replicate'], original['opening_quota'])
                or previous is not None and plan.get('continuation_from') != str(previous)):
            raise ValueError('Continuation changed model, repeat, budget origin or lineage.')
        entry.recovery.verify_lock(root)
        if entry.repeats.source_fingerprint(root / 'stable_profile_r1/source') != entry.repeats.source_fingerprint(origin / 'stable_profile_r1/source'):
            raise ValueError('Frozen product changed during continuation.')
        previous = root


def launch_bird_continuation(previous, origin, destination, port):
    amendment = origin.parent / 'budget_amendment_350_20261106.json'
    bird_recovery.prepare(destination, previous, origin, allow_live_spider=True,
                          first_service_port=port, budget_amendment=amendment if amendment.exists() else None)
    select_unstarted_ports(destination)
    with (destination / 'coordinator.stdout.log').open('xb') as stdout, (destination / 'coordinator.stderr.log').open('xb') as stderr:
        return subprocess.Popen([sys.executable, '-u', str(formal.ROOT / 'experiments/resume_bird_formal.py'),
            '--output', str(destination)], cwd=formal.ROOT, stdout=stdout, stderr=stderr,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def bird_status(root):
    """Use command-identified owners rather than a recycled Windows PID."""
    bird = formal.read(root / 'bird/progress.json')
    if owner_live(root):
        return 'observing_live_owner', bird
    receipts, malformed = [], []
    for path in (root / 'bird/trials').rglob('receipts.jsonl'):
        receipts.extend(auditor.events(path, malformed))
    if malformed:
        return 'needs_ledger_review', bird
    plan = formal.read(root / 'manifest.json')
    state = bird_guard.decision(formal.read(root / 'progress.json'), bird, live=False,
        root_stop=formal.read(root / 'dispatch-stop.json') if (root / 'dispatch-stop.json').exists() else None,
        bird_stop=formal.read(root / 'bird/dispatch-stop.json') if (root / 'bird/dispatch-stop.json').exists() else {},
        receipts=receipts, retained=plan.get('bird_prior_valid_retained', 0), expected_model=plan['model'])
    return state, bird


def model_schedule(gpt_campaign, ds_campaign, models):
    campaigns = {'gpt-5.6-terra': gpt_campaign, 'deepseek-v4-flash': ds_campaign}
    if not models or len(set(models)) != len(models) or not set(models) <= set(campaigns):
        raise ValueError('Explicit nonempty unique supported model order is required.')
    return [(model, repeat, campaigns[model] / f'replicate-{repeat:02}')
            for model in models for repeat in (1, 2, 3)]


def sequence_has_live_work(sequence):
    state = formal.read(sequence / 'progress.json')
    pid = state.get('supervisor_pid')
    if pid and alive(pid) and references_root(psutil.Process(pid).cmdline(), sequence):
        return True
    return any(owner_live(Path(state[key])) for key in ('bird_result_dir', 'spider_result_dir') if state.get(key))


def run(output, gpt_campaign, ds_campaign, *, confirmed_auto_group, poll_seconds=15, resume=False,
        models=('gpt-5.6-terra', 'deepseek-v4-flash'), after_sequence=None):
    if not confirmed_auto_group:
        raise ValueError('Explicit auto-group confirmation is required before any setup.')
    output.mkdir(parents=True, exist_ok=True)
    schedule = model_schedule(gpt_campaign, ds_campaign, models)
    campaigns = {'gpt-5.6-terra': gpt_campaign, 'deepseek-v4-flash': ds_campaign}
    plan_file = output / 'schedule.json'
    units = [{'model': model, 'replicate': repeat, 'root': str(root)} for model, repeat, root in schedule]
    if resume:
        old = formal.read(plan_file)
        if old.get('operator_confirmed_auto_group') is not True or old.get('units') != units:
            raise ValueError('Cannot resume another schedule or assume a model route.')
    else:
      with plan_file.open('x', encoding='utf-8') as stream:
        import json
        profile_commits = {}
        for selected_model in models:
            campaign_path = campaigns[selected_model] / 'campaign.json'
            campaign = formal.read(campaign_path) if campaign_path.exists() else {}
            profile = campaign.get('explicit_product_profile') or {}
            profile_commits[selected_model] = profile.get('source_commit', 'e1448945df3e7cf77dc806ee43e7e16a5432475e')
        json.dump({'created_utc': formal.now(), 'operator_confirmed_auto_group': True,
                   'authorization': 'user_20261106_auto_group_continue_gpt_and_deepseek',
                   'product_commits_by_model': profile_commits,
                   'product_commit': next(iter(set(profile_commits.values()))) if len(set(profile_commits.values())) == 1 else None,
                   'model_steps': 20, 'cross_replicate_answer_reuse': False,
                   'automatic_repeat_of_started_run': False,
                   'units': units}, stream, indent=2)
    lock_file = output / 'supervisor.lock'
    if lock_file.exists():
        prior = int(lock_file.read_text())
        if alive(prior):
            command = psutil.Process(prior).cmdline()
            if references_root(command, output) and any(Path(arg).name == Path(__file__).name for arg in command):
                raise ValueError('A live supervisor already owns this schedule.')
        lock_file.rename(output / f'supervisor.closed-{prior}.lock')
    with lock_file.open('x') as stream:
        stream.write(str(os.getpid()))

    def publish(state, **extra):
        formal.write(output / 'progress.json', {'state': state, 'updated_utc': formal.now(),
                     'supervisor_pid': os.getpid(), **extra})

    try:
        if after_sequence:
            while sequence_has_live_work(after_sequence):
                publish('waiting_for_prior_paid_work_to_drain', dependency=str(after_sequence),
                        scope='Prior incomplete units remain deferred, not completed.')
                time.sleep(poll_seconds)
            publish('prior_sequence_idle', dependency=str(after_sequence))
        for model, repeat, root in schedule:
            publish('preparing_or_adopting', model=model, replicate=repeat, current_result_dir=str(root))
            if not root.exists():
                entry.prepare(root, model, repeat)
            validate_plan(root, model, repeat)
            state = formal.read(root / 'progress.json')['state']
            child = None
            unit_path = output / f'unit-{model}-r{repeat}.json'
            unit = formal.read(unit_path) if unit_path.exists() else {'bird_roots': [str(root)], 'spider_roots': [str(root)]}
            bird_roots = [Path(value).resolve() for value in unit['bird_roots']]
            spider_roots = [Path(value).resolve() for value in unit['spider_roots']]
            validate_chain(bird_roots, root)
            validate_chain(spider_roots, root)
            recovery_child, bird_child = None, None

            def save_unit():
                formal.write(unit_path, {'model': model, 'replicate': repeat,
                    'bird_roots': [str(p) for p in bird_roots], 'spider_roots': [str(p) for p in spider_roots]})

            save_unit()
            if state == 'prepared':
                set_unstarted_budget(root)
                select_unstarted_ports(root)
                preflight(root)
                with (root / 'coordinator.stdout.log').open('xb') as stdout, (root / 'coordinator.stderr.log').open('xb') as stderr:
                    child = subprocess.Popen([sys.executable, '-u', str(formal.ROOT / 'experiments/run_our_model_formal.py'),
                        '--output', str(root), '--confirmed-model', model], cwd=formal.ROOT,
                        stdout=stdout, stderr=stderr,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            elif state not in {'running', 'controllers_closed'}:
                raise ValueError('Started or interrupted work requires audited recovery, not a new run.')
            while True:
                bird_root = bird_roots[-1]
                for kind, current in (('bird', bird_root), ('spider', spider_roots[-1])):
                    stop_on_repeated_protocol_failure(current, kind)
                if (bird_root / 'coordinator_pid.json').exists() and not owner_live(bird_root):
                    verdict, unused = bird_status(bird_root)
                    if verdict == 'recover_transport':
                        if len(bird_roots) > 3:
                            publish('transport_recovery_limit', model=model, replicate=repeat, current_result_dir=str(root))
                            return
                        publish('transport_cooldown', model=model, replicate=repeat, current_result_dir=str(root),
                                bird_result_dir=str(bird_root), spider_result_dir=str(spider_roots[-1]))
                        time.sleep(90)
                        if bird_status(bird_root)[0] != 'recover_transport':
                            raise ValueError('BIRD state changed during cooldown; do not restart blindly.')
                        destination = root.parent / f'replicate-{repeat:02}-bird-transport-recovery{len(bird_roots):02}'
                        port = 42000 + (4000 if model == 'deepseek-v4-flash' else 0) + (repeat - 1) * 1000 + len(bird_roots) * 400
                        bird_child = launch_bird_continuation(bird_root, root, destination, port)
                        bird_roots.append(destination)
                        save_unit()
                        time.sleep(poll_seconds)
                        continue
                spider_root = spider_roots[-1]
                spider_path = spider_root / 'spider/progress.json'
                if spider_path.exists():
                    spider = formal.read(spider_path)
                    branch = formal.read(spider_root / 'progress.json').get('children', {}).get('spider', {})
                    if (spider.get('state') == 'circuit_stopped' and branch.get('exit_code') == 0
                            and branch.get('pid') and not alive(branch['pid'])
                            and not any(job.get('state') == 'running' for job in spider.get('jobs', []))
                            and entry.recovery.projection_runtime_failures(spider_root)
                            and not (spider_root / 'dispatch-stop.json').exists()):
                        if len(spider_roots) > 3:
                            publish('local_runtime_recovery_limit', current_result_dir=str(root))
                            return
                        destination = root.parent / f'replicate-{repeat:02}-spider-runtime-recovery{len(spider_roots):02}'
                        publish('continuing_unstarted_spider_tasks', model=model, replicate=repeat,
                                current_result_dir=str(root), bird_result_dir=str(bird_roots[-1]), spider_result_dir=str(destination))
                        recovery_child = launch_spider_continuation(spider_root, destination)
                        spider_roots.append(destination)
                        save_unit()
                        time.sleep(poll_seconds)
                        continue
                if child is not None and child.poll() is None:
                    live = True
                else:
                    live = owner_live(bird_roots[-1])
                if bird_child is not None and bird_child.poll() is None:
                    live = True
                if recovery_child is not None and recovery_child.poll() is None:
                    live = True
                elif len(spider_roots) > 1:
                    live = owner_live(spider_roots[-1]) or live
                if live:
                    publish('running', model=model, replicate=repeat, current_result_dir=str(root),
                            bird_result_dir=str(bird_roots[-1]), spider_result_dir=str(spider_roots[-1]))
                    time.sleep(poll_seconds)
                    continue
                if any((segment / 'dispatch-stop.json').exists() for segment in (bird_roots[-1], spider_roots[-1])):
                    publish('needs_budget_or_runtime_review', model=model, replicate=repeat, current_result_dir=str(root))
                    return
                bird_parent = formal.read(bird_roots[-1] / 'progress.json')
                spider_parent = formal.read(spider_roots[-1] / 'progress.json')
                combined_parent = {'state': 'controllers_closed' if bird_parent['state'] == spider_parent['state'] == 'controllers_closed' else 'needs_review',
                    'children': {'bird': bird_parent.get('children', {}).get('bird', {}),
                                 'spider': spider_parent.get('children', {}).get('spider', {})}}
                verdict = closure(combined_parent, formal.read(bird_roots[-1] / 'bird/progress.json'),
                                  combined_spider(spider_roots), live=False)
                if verdict != 'closed_sweep':
                    publish(verdict, model=model, replicate=repeat, current_result_dir=str(root))
                    return
                with contextlib.redirect_stdout(io.StringIO()):
                    for segment in {bird_roots[-1], spider_roots[-1]}:
                        auditor.audit(segment)
                        accounting = formal.read(segment / 'canonical_readout.json')['accounting']
                        if accounting['duplicates'] or accounting['malformed'] or accounting['unmatched_start_ids']:
                            publish('needs_ledger_review', model=model, replicate=repeat, current_result_dir=str(root))
                            return
                publish('closed_repeat', model=model, replicate=repeat, current_result_dir=str(root))
                break
        publish('completed_selected_model_repeats', models=list(models))
    except Exception as error:
        publish('needs_review', error_type=type(error).__name__)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--gpt-campaign', required=True, type=Path)
    parser.add_argument('--ds-campaign', required=True, type=Path)
    parser.add_argument('--confirmed-auto-group', action='store_true')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--models', choices=('gpt-5.6-terra', 'deepseek-v4-flash'), nargs='+',
                        default=['gpt-5.6-terra', 'deepseek-v4-flash'])
    parser.add_argument('--after-sequence', type=Path)
    args = parser.parse_args()
    run(args.output.resolve(), args.gpt_campaign.resolve(), args.ds_campaign.resolve(),
        confirmed_auto_group=args.confirmed_auto_group, resume=args.resume, models=args.models,
        after_sequence=args.after_sequence.resolve() if args.after_sequence else None)
