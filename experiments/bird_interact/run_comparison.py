"""Four isolated service slots; resume only unfinished jobs, retain all costs."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time

import requests

from runtime_common import append, audit, diagnostic_transport_options, events, now, read, write


ROOT = next(parent for parent in Path(__file__).resolve().parents
            if (parent / 'config.local.py').is_file() and (parent / 'src/tableflow').is_dir())
PREPARED = ROOT / 'runs/bird_interact_20261027/source_pair_full300_r1'
SCORING = ROOT / 'runs/bird_interact_20261027/restored_scoring_historical_exact_r2/bird_interact_with_gt.jsonl'
ADK = ROOT / 'external/BIRD-Interact/BIRD-Interact-ADK'


def linux(path):
    path = str(Path(path).resolve()).replace('\\', '/')
    return '/mnt/' + path[0].lower() + path[2:]


def quota():
    from urllib.parse import urlsplit
    base = urlsplit(os.environ['BIRD_API_BASE'])
    session = requests.Session()
    session.trust_env = False
    response = session.get(base.scheme + '://' + base.netloc + '/api/usage/token/',
        headers={'Authorization': 'Bearer ' + os.environ['BIRD_API_KEY']}, timeout=(5, 15))
    response.raise_for_status()
    value = response.json().get('data', {})
    units = value.get('total_available')
    if type(units) is not int or units < 0:
        raise ValueError('Finite account balance required before dispatch.')
    return {'time_utc': now(), 'available_units': units, 'available_usd': units / 500000}


def prepare(output, prepared_source=None):
    if output.exists():
        raise ValueError('Fresh run required; use --resume for an existing run.')
    prepared = Path(prepared_source) if prepared_source else PREPARED
    frozen = read(prepared / 'freeze_hashes.json')
    import hashlib
    for name, expected in frozen.items():
        if hashlib.sha256((prepared / name).read_bytes()).hexdigest() != expected:
            raise ValueError('Frozen preparation changed: ' + name)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    opening = quota()
    if opening['available_usd'] < 30:
        raise ValueError('Insufficient reserve to start a complete source comparison.')
    output.mkdir(parents=True)
    runtime = output / 'runtime'
    shutil.copytree(Path(__file__).parent, runtime, ignore=shutil.ignore_patterns('__pycache__'))
    files = {str(p.relative_to(output)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in runtime.rglob('*') if p.is_file()}
    write(output / 'runtime_hashes.json', files)
    plan = read(prepared / 'plan.json')
    config = {'repo': str(ROOT), 'source_root': str(prepared), 'scoring_data': str(SCORING),
              'arms': plan.get('arms', ['control52', 'current']),
              'model': 'claude-sonnet-5', 'workers': 4, 'service_ports': [6600, 6700, 6800, 6900],
              'model_step_limit': 20, 'common_action_max_tokens': 4000, 'max_official_actions': 40,
              'infra_watchdog_seconds': 1800, 'request_timeout_seconds': 600,
              'observed_stop_usd': 100, 'reserve_usd': 20, 'finite_infra_retries': 1,
              'opening_quota': opening, 'task_ids': read(prepared / 'manifest.json')['task_ids'],
              'fairness': 'Same task, model, source data, tools, scorer, actual-call cap and output cap; no historical answers.',
              'simulator': 'Original v2 prompts, same model; every call journaled; no provider retry.'}
    write(output / 'runtime.json', config)
    write(output / 'progress.json', {'state': 'prepared', 'completed': 0, 'total': len(config['arms']) * len(config['task_ids'])})
    return config


def healthy(port):
    try:
        with requests.Session() as session:
            session.trust_env = False
            return session.get(f'http://127.0.0.1:{port}/health', timeout=2).status_code == 200
    except requests.RequestException:
        return False


def start_service(output, worker, port):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    config = read(output / 'runtime.json') if (output / 'runtime.json').exists() else {}
    if config.get('simulator_runtime') == 'windows':
        start_native_simulator(output, worker, config)
    if healthy(port):
        info = requests.get(f'http://127.0.0.1:{port}/health', timeout=2).json()
        from urllib.parse import urlsplit
        expected_config = read(output / 'runtime.json') if (output / 'runtime.json').exists() else {}
        expected_options = diagnostic_transport_options(expected_config)
        expected_device = expected_config.get('simulator_network_device')
        if (info.get('worker') == worker and info.get('run_root') == linux(output)
                and info.get('gateway_host') == urlsplit(os.environ['BIRD_API_BASE']).netloc
                and info.get('diagnostic_transport_options', diagnostic_transport_options({})) == expected_options
                and info.get('simulator_network_device') == expected_device
                and info.get('scorer_compatibility', {}).get('revision', 'legacy_unchanged') ==
                    expected_config.get('scorer_compatibility_revision', 'legacy_unchanged')
                and (not expected_config.get('scorer_compatibility_revision') or
                     info.get('scorer_compatibility', {}).get('implementation_sha256') ==
                     expected_config.get('scorer_compatibility_sha256'))):
            return None
        raise ValueError('Service port already used by a different run.')
    command = ['wsl.exe', '-d', 'Ubuntu-24.04', '--', '/home/zhu/.venvs/bird-interact-adk/bin/python']
    # Resolve the existing Ubuntu user's venv rather than assuming its username.
    python = subprocess.check_output(['wsl.exe', '-d', 'Ubuntu-24.04', '--', 'sh', '-c',
                                      'printf %s "$HOME/.venvs/bird-interact-adk/bin/python"'], text=True).strip()
    command[-1] = python
    command += [linux(output / 'runtime/service_host.py'), '--run-root', linux(output),
                '--adk-root', linux(ADK), '--repo', linux(ROOT), '--worker', str(worker), '--port', str(port)]
    log = (output / f'service-{worker:02}.log').open('a', encoding='utf-8')
    if not os.environ.get('BIRD_API_KEY'):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            runpy.run_path(str(ROOT / 'config.local.py'))
    env = {**os.environ, 'WSLENV': ':'.join(filter(None, [os.environ.get('WSLENV'), 'BIRD_API_BASE/u', 'BIRD_API_KEY/u']))}
    process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env, stdin=subprocess.PIPE,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    process.stdin.write((json.dumps({'base': os.environ['BIRD_API_BASE'], 'key': os.environ['BIRD_API_KEY']}) + '\n').encode())
    process.stdin.close()
    log.close()
    for _ in range(60):
        if healthy(port):
            return process
        if process.poll() is not None:
            raise RuntimeError('Official service failed; inspect service log ' + str(worker))
        time.sleep(1)
    raise TimeoutError('Official service did not become healthy.')


def start_native_simulator(output, worker, config):
    port = config['simulator_service_ports'][worker - 1]
    if healthy(port):
        with requests.Session() as session:
            session.trust_env = False
            info = session.get(f'http://127.0.0.1:{port}/health', timeout=2).json()
        if info.get('run_root') != str(output.resolve()) or info.get('worker') != worker:
            raise ValueError('Native simulator port belongs to another run.')
        return
    log = (output / f'native-simulator-{worker:02}.log').open('a', encoding='utf-8')
    process = subprocess.Popen([sys.executable, str(output / 'runtime/native_simulator_host.py'),
        '--run-root', str(output), '--adk-root', str(ADK), '--worker', str(worker), '--port', str(port)],
        cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.PIPE,
        env={**os.environ, 'PYTHONUTF8': '1'}, creationflags=subprocess.CREATE_NO_WINDOW)
    process.stdin.write((json.dumps({'base': os.environ['BIRD_API_BASE'], 'key': os.environ['BIRD_API_KEY']}) + '\n').encode())
    process.stdin.close()
    log.close()
    for _ in range(60):
        if healthy(port):
            return
        if process.poll() is not None:
            raise RuntimeError('Native official simulator startup failed; inspect its log.')
        time.sleep(0.5)
    raise TimeoutError('Native official simulator did not become healthy.')


def canonical(output):
    result = {}
    retained = events(output / 'retained-records.jsonl')
    for item in retained:
        if item['record'].get('error_class') in {'infra_failure', 'cleanup_failure'}:
            raise ValueError('Only valid previous outcomes may be retained.')
        identity = item['arm'], item['task_id']
        if identity in result:
            raise ValueError('Duplicate retained task outcomes.')
        result[identity] = item
    retained_ids = set(result)
    for item in events(output / 'records.jsonl'):
        identity = item['arm'], item['task_id']
        if identity in retained_ids:
            raise ValueError('A retained valid task was incorrectly dispatched again.')
        if identity not in result or result[identity]['record'].get('error_class') in {'infra_failure', 'cleanup_failure'}:
            result[identity] = item
    return result


def pending_arms(task, records, attempts, retry_limit, extra_retries=None, arms=('control52', 'current')):
    extras = extra_retries or {}
    if any(type(value) is not int or value not in {0, 1} for value in extras.values()):
        raise ValueError('Only one explicitly identified additional infrastructure retry is supported')
    return [arm for arm in arms
            if (arm, task) not in records or
            (records[(arm, task)]['record'].get('error_class') in {'infra_failure', 'cleanup_failure'}
             and attempts.get((arm, task), 0) <= retry_limit + extras.get(arm + '/' + task, 0))]


def observed_spend(config, latest_quota):
    if config.get('model_budget_evidence'):
        from eval_model_windows import observed_plan_spend
        plan = {**config, 'opening_quota': {key: config['opening_quota'][key]
                for key in ('total_available', 'total_granted', 'total_used')}}
        return observed_plan_spend(plan, latest_quota)
    return (config['opening_quota']['available_units'] - latest_quota['available_units']) / 500000


def publish(output, config, slots, state, latest_quota):
    records = canonical(output)
    values = {arm: [x['record'] for (a, _), x in records.items() if a == arm] for arm in config.get('arms', ('control52', 'current'))}
    arms = {arm: {'completed': len(items), 'valid': sum(x.get('error_class') not in {'infra_failure', 'cleanup_failure'} for x in items),
                  'p1': sum(bool(x.get('phase1_passed')) for x in items),
                  'p2': sum(bool(x.get('phase2_passed')) for x in items),
                  'reward': sum(float(x.get('total_reward') or 0) for x in items),
                  'infra': sum(x.get('error_class') in {'infra_failure', 'cleanup_failure'} for x in items)}
            for arm, items in values.items()}
    write(output / 'progress.json', {'time_utc': now(), 'state': state, 'completed': len(records), 'total': len(config.get('arms', ('control52', 'current'))) * len(config['task_ids']),
        'arms': arms, 'workers': [{'worker': slot['worker'], 'task_id': slot.get('task_id'),
            'arm': slot.get('arm'), 'pid': slot['process'].pid if slot.get('process') else None,
            'started_at': slot.get('started_at')} for slot in slots],
        'accounting': audit(output / 'trials'), 'quota': latest_quota,
        'observed_cost_usd': round(observed_spend(config, latest_quota), 6)})


def run(output, config):
    if (output / 'scorer-maintenance.json').exists():
        raise ValueError('Scorer maintenance is not committed; no new task or model dispatch is permitted')
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    import hashlib
    for name, expected in read(output / 'runtime_hashes.json').items():
        if hashlib.sha256((output / name).read_bytes()).hexdigest() != expected:
            raise ValueError('Frozen runtime changed: ' + name)
    # The atomic admission lock is never automatically bypassed after a crash.
    lock = output / 'coordinator.lock'
    with lock.open('x') as handle:
        handle.write(str(os.getpid()))
    slots = [{'worker': i + 1, 'port': port, 'process': None} for i, port in enumerate(config['service_ports'])]
    latest = quota()
    queue = list(enumerate(config['task_ids']))
    records = canonical(output)
    arms = tuple(config.get('arms', ('control52', 'current')))
    attempts = {}
    for entry in events(output / 'records.jsonl'):
        identity = entry['arm'], entry['task_id']
        attempts[identity] = max(attempts.get(identity, 0), entry['attempt'])
    queue = [(index, task) for index, task in queue if pending_arms(task, records, attempts, config['finite_infra_retries'], config.get('extra_infra_retries'), arms)]
    smoke_passed = not config.get('continuation_startup_gate', False) and any(all((arm, task) in records and records[(arm, task)]['record'].get('error_class')
                          not in {'infra_failure', 'cleanup_failure'} for arm in arms)
                       for task in config['task_ids'])
    quota_failures, admissions_paused, consecutive_infra = 0, False, 0
    try:
        for slot in slots:
            start_service(output, slot['worker'], slot['port'])
        last_quota, last_publish = time.monotonic(), 0
        while queue or any(slot['process'] for slot in slots):
            if time.monotonic() - last_quota >= 120:
                try:
                    latest = quota()
                    quota_failures, admissions_paused = 0, False
                    last_quota = time.monotonic()
                    if observed_spend(config, latest) >= config['observed_stop_usd'] or latest['available_usd'] <= config['reserve_usd']:
                        write(output / 'dispatch-stop.json', {'reason': 'account_spend_or_reserve_guard', 'quota': latest})
                except Exception as error:
                    append(output / 'quota_errors.jsonl', {'time_utc': now(), 'type': type(error).__name__})
                    # Pause new admissions while draining active work; bounded read-only retry.
                    last_quota = time.monotonic() if getattr(error, 'shared_quota_pending', False) else time.monotonic() - 60
                    if not getattr(error, 'shared_quota_pending', False):
                        quota_failures += 1
                    admissions_paused = True
                    if quota_failures >= 3:
                        write(output / 'dispatch-stop.json', {'reason': 'account_query_unavailable'})
            stop = (output / 'dispatch-stop.json').exists()
            for slot in slots:
                process = slot['process']
                if process is not None:
                    if process.poll() is None and time.monotonic() - slot['started'] < config['infra_watchdog_seconds']:
                        continue
                    if process.poll() is None:
                        subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
                    path = Path(slot['output']) / 'record.json'
                    if path.exists():
                        record = read(path)
                    else:
                        record = {'task_id': slot['task_id'], 'error_class': 'infra_failure',
                                  'error': 'Interrupted process or infrastructure watchdog; see request journal.',
                                  'phase1_passed': False, 'phase2_passed': False, 'total_reward': 0,
                                  'elapsed_seconds': time.monotonic() - slot['started']}
                    entry = {'time_utc': now(), 'arm': slot['arm'], 'task_id': slot['task_id'],
                             'attempt': slot['attempt'], 'output': slot['output'], 'record': record}
                    append(output / 'records.jsonl', entry)
                    records[(slot['arm'], slot['task_id'])] = entry
                    attempts[(slot['arm'], slot['task_id'])] = slot['attempt']
                    consecutive_infra = consecutive_infra + 1 if record.get('error_class') in {'infra_failure', 'cleanup_failure'} else 0
                    if consecutive_infra >= 3:
                        write(output / 'dispatch-stop.json', {'reason': 'three_consecutive_infrastructure_failures'})
                        stop = True
                    print(json.dumps({'worker': slot['worker'], 'arm': slot['arm'], 'task': slot['task_id'],
                        'p1': record.get('phase1_passed'), 'p2': record.get('phase2_passed'),
                        'error': record.get('error_class')}), flush=True)
                    slot['process'] = None
                if stop or admissions_paused or (not smoke_passed and slot['worker'] != 1):
                    continue
                remaining = slot.get('remaining', [])
                if not remaining and slot.get('task_id'):
                    task = slot['task_id']
                    retry = pending_arms(task, records, attempts, config['finite_infra_retries'], config.get('extra_infra_retries'), arms)
                    if retry:
                        queue.append((config['task_ids'].index(task), task))
                    elif not smoke_passed:
                        smoke_passed = all(records[(arm, task)]['record'].get('error_class') not in
                                           {'infra_failure', 'cleanup_failure'} for arm in arms)
                        if not smoke_passed:
                            write(output / 'dispatch-stop.json', {'reason': 'initial_pair_failed_preflight'})
                            stop = True
                            continue
                    slot['task_id'] = None
                if not remaining and queue:
                    index, task = queue.pop(0)
                    order = list(arms) if index % 2 == 0 else list(reversed(arms))
                    eligible = pending_arms(task, records, attempts, config['finite_infra_retries'], config.get('extra_infra_retries'), arms)
                    slot.update(task_id=task, remaining=[arm for arm in order if arm in eligible])
                    remaining = slot['remaining']
                if not remaining:
                    continue
                arm = remaining.pop(0)
                task = slot['task_id']
                attempt = attempts.get((arm, task), 0) + 1
                job = output / 'trials' / arm / task / f'attempt-{attempt:02}'
                if job.exists():
                    raise ValueError('A started task is missing from the journal; explicit recovery required.')
                job.mkdir(parents=True)
                start_service(output, slot['worker'], slot['port'])
                write(output / f'active-worker-{slot["worker"]:02}.json',
                    {'arm': arm, 'task_id': task, 'wsl_output': linux(job), 'windows_output': str(job.resolve())})
                log = (job / 'worker.log').open('w', encoding='utf-8')
                args = [sys.executable, str(output / 'runtime/agent_job.py'), '--run-root', str(output),
                        '--output', str(job), '--arm', arm, '--task-id', task, '--worker', str(slot['worker'])]
                process = subprocess.Popen(args, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                           env={**os.environ, 'PYTHONPATH': str(ROOT / 'src'), 'PYTHONUTF8': '1'},
                                           creationflags=subprocess.CREATE_NO_WINDOW)
                log.close()
                slot.update(process=process, arm=arm, output=str(job), attempt=attempt,
                            started=time.monotonic(), started_at=now())
            if stop and not any(slot['process'] for slot in slots):
                break
            if time.monotonic() - last_publish > 5:
                publish(output, config, slots, 'draining_after_stop' if stop else
                        ('account_query_paused' if admissions_paused else ('running' if smoke_passed else 'initial_pair_validation')), latest)
                last_publish = time.monotonic()
            time.sleep(0.5)
        try:
            latest = quota()
        except Exception:
            pass
        publish(output, config, slots, 'stopped' if (output / 'dispatch-stop.json').exists() else 'completed', latest)
    except BaseException:
        write(output / 'dispatch-stop.json', {'reason': 'coordinator_interrupted', 'time_utc': now()})
        for slot in slots:
            if slot['process'] is not None and slot['process'].poll() is None:
                subprocess.run(['taskkill.exe', '/PID', str(slot['process'].pid), '/T', '/F'], capture_output=True)
        publish(output, config, slots, 'coordinator_interrupted', latest)
        raise
    finally:
        lock.unlink(missing_ok=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--prepare-only', action='store_true')
    p.add_argument('--resume', action='store_true')
    args = p.parse_args()
    output = args.output.resolve()
    config = read(output / 'runtime.json') if args.resume else prepare(output)
    if not args.prepare_only:
        run(output, config)
