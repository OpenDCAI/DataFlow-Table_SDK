"""Independent same-task CLI deadline diagnostic; never rewrites old benchmark scores."""

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'experiments'))
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))

import run_bird_protocol_probe as common
from runtime_common import AccountedTransport, audit, diagnostic_transport_options, read, write

formal = common.formal
MODULES = ('adapters.py', 'runner.py', 'step_budget.py', 'claude_messages_bridge.py', 'codex_responses_bridge.py')
CODEX_PLUGIN_FLAGS = ('--disable', 'plugins', '--disable', 'remote_plugin')


def policies():
    return {'legacy': {'decision_seconds': 90, 'task_seconds': 180},
            'steps': {'decision_seconds': 600, 'task_seconds': None}}


def scoring_task(path, task_id):
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.strip():
            task = json.loads(line)
            if task['instance_id'] == task_id:
                return task
    raise ValueError('The task is absent from the frozen scoring input.')


def cli_home(output):
    home = output / 'cli-static-cache'
    if not home.resolve().is_relative_to(output.resolve()):
        raise ValueError('CLI runtime cache must stay inside this diagnostic.')
    home.mkdir(parents=True, exist_ok=True)
    return home


def fingerprints():
    source = ROOT / 'packages/tableflow-bench/extraction/src/extraction/bird_interact'
    return {str(path.relative_to(ROOT)): formal.digest(path)
            for path in [Path(__file__), *[source / name for name in MODULES],
                         ROOT / 'experiments/bird_interact/runtime_common.py']}


def prepare(output, origin, task, backend, executable):
    from extraction.bird_interact.adapters import _platform_command
    executable = executable.resolve(strict=True)
    version = subprocess.run(_platform_command([str(executable), '--version']), capture_output=True, text=True,
                             timeout=30, check=True).stdout.strip()
    config = common.prepare(output, origin, task, recorded_profile_only=True)
    plan = read(output / 'manifest.json')
    plan.update(kind='independent_cli_deadline_diagnostic_not_formal', backend=backend,
                executable=str(executable), cli_version=version,
                executable_sha256=formal.digest(executable), policies=policies(),
                common_solver_limit=20, maximum_solver_calls=40, historical_results_changed=False,
                inference_runtime_sha256=fingerprints(),
                differences='Only decision/total wall-clock policy differs between the two new arms. '
                            'Both use the same CLI/bridge, 20 actual solver requests and 4000-token output policy. '
                            'This is not a replay of the historical gateway or necessarily its original CLI build.')
    config['arms'] = list(policies())
    write(output / 'bird/runtime.json', config)
    write(output / 'manifest.json', plan)
    write(output / 'progress.json', {'state': 'prepared', 'model_calls': 0})
    print(json.dumps({'state': 'prepared', 'backend': backend, 'cli_version': version, 'policies': policies()}))


def admitted(plan, snapshot):
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(snapshot['checked_utc'])).total_seconds()
    if (not snapshot.get('verified') or not 0 <= age <= 180
            or common.campaign_spend(plan, snapshot['quota']) >= 350
            or snapshot['quota']['total_available'] <= 20 * 500000
            or (snapshot['quota']['total_used'] - plan['opening_quota']['total_used']) / 500000
            >= plan['probe_observed_shared_stop_usd']):
        raise RuntimeError('Original cumulative budget, physical reserve or fresh quota verification prevents dispatch.')


def bridge_response(response, url):
    import httpx
    # Forward a non-JSON error unchanged so the production bridge, not this
    # accounting adapter, owns protocol validation and its explicit 502 response.
    return httpx.Response(response.status_code, content=response.content,
                          headers={'content-type': response.headers.get('content-type', 'application/json')},
                          request=httpx.Request('POST', str(url)))


def worker(output, policy):
    import httpx
    import uvicorn
    from extraction.bird_interact import adapters, claude_messages_bridge, codex_responses_bridge
    from extraction.bird_interact.models import BirdTask
    from extraction.bird_interact.runner import BirdRunner
    from extraction.bird_interact.services import BirdServiceClient, BirdServiceUrls

    plan, config = read(output / 'manifest.json'), read(output / 'bird/runtime.json')
    if fingerprints() != plan['inference_runtime_sha256'] or formal.digest(Path(plan['executable'])) != plan['executable_sha256']:
        raise ValueError('Pinned diagnostic source or CLI executable changed.')
    formal.common.credentials()
    directory = output / 'bird/trials' / policy / plan['task_ids'][0] / 'attempt-01'
    if directory.exists():
        raise ValueError('An already admitted task is never restarted.')
    directory.mkdir(parents=True)
    transport = AccountedTransport(directory / 'agent', output / 'bird', os.environ['BIRD_API_BASE'],
        os.environ['BIRD_API_KEY'], 'agent', 20, plan['task_ids'][0], policy, guidance=True,
        **diagnostic_transport_options(config))

    class AccountedClient(httpx.AsyncClient):
        async def post(self, url, *args, **kwargs):
            expected = os.environ['BIRD_API_BASE'].rstrip('/') + '/chat/completions'
            if str(url) != expected:
                raise ValueError('A diagnostic bridge may contact only its configured completion endpoint.')
            admitted(plan, read(output / 'shared_quota.json'))
            response = await asyncio.to_thread(transport.call, kwargs['json'], timeout=600)
            return bridge_response(response, url)

    # The bridge uses the same production conversion, with a write-ahead,
    # task-scoped transport injected only into this isolated diagnostic process.
    backend = plan['backend']
    bridge = codex_responses_bridge if backend == 'codex' else claude_messages_bridge
    bridge.httpx.AsyncClient = AccountedClient
    options = {'inject_bird_functions': False} if backend == 'codex' else {}
    app = bridge.create_app(upstream_base=os.environ['BIRD_API_BASE'], api_key=os.environ['BIRD_API_KEY'],
                            allowed_models=[config['model']], finalization_kind='response', **options)
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        if not thread.is_alive():
            raise RuntimeError('Local protocol bridge did not start.')
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError('Local protocol bridge startup guard expired.')
    base = f'http://127.0.0.1:{port}/v1'
    token = 'tf-eval-v1-20-' + uuid.uuid4().hex
    os.environ.update(BIRD_HEADLESS_TIMEOUT_SECONDS=str(plan['policies'][policy]['decision_seconds']),
                      BIRD_CLI_ACTION_MAX_TOKENS='4000', BIRD_DISABLE_MODEL_REASONING='1',
                      BIRD_CODEX_MINIMAL_TOOLS='1', BIRD_CODEX_ACTION_OUTPUT_SCHEMA='1',
                      BIRD_CLAUDE_ACTION_OUTPUT_SCHEMA='0', BIRD_CLAUDE_BARE_MODE='1',
                      BIRD_CLAUDE_EXECUTABLE=plan['executable'], BIRD_CODEX_EXECUTABLE=plan['executable'],
                      BIRD_CLAUDE_API_BASE=base, BIRD_CODEX_API_BASE=base, BIRD_CODEX_DEEPSEEK_API_BASE=base,
                      NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost',
                      CODEX_HOME=str(cli_home(output)))
    os.environ.pop('TABLEFLOW_USAGE_LEDGER', None)
    factory = adapters.CodexAdapter if backend == 'codex' else adapters.ClaudeCodeAdapter
    agent = factory(model=config['model'], api_base=base, api_key=token)
    if backend == 'codex':
        agent.command_args = (*agent.command_args, *CODEX_PLUGIN_FLAGS)
    raw = scoring_task(Path(config['scoring_data']), plan['task_ids'][0])
    client = BirdServiceClient(BirdServiceUrls(database=f'http://127.0.0.1:{config["service_ports"][0]}/db',
                         user_simulator=f'http://127.0.0.1:{config["simulator_service_ports"][0]}/user'))
    try:
        record = BirdRunner(client, max_actions=40, task_timeout_seconds=plan['policies'][policy]['task_seconds']).run(
            task=BirdTask.from_mapping(raw), mode='a-interact', agent=agent).to_dict()
    finally:
        server.should_exit = True
        thread.join(620)  # Preserve receipts for a request still billed after a CLI deadline.
        listener.close()
    accounting = audit(directory)
    record['metadata'].update(actual_solver_requests=transport.used, accounting=accounting,
                              independent_diagnostic=True, historical_results_changed=False,
                              budget_policy=plan['policies'][policy], cli_version=plan['cli_version'])
    if thread.is_alive() or accounting['unknown_usage'] or accounting['unclosed'] or accounting['http_errors']:
        record['error_class'] = 'infra_failure'
    write(directory / 'record.json', record)
    print(json.dumps({'policy': policy, 'p1': record['phase1_passed'], 'p2': record['phase2_passed'],
                      'error_class': record['error_class'], 'solver_calls': transport.used}), flush=True)


def run(output):
    if (output / 'owner.json').exists():
        raise ValueError('A started diagnostic is not automatically restarted.')
    plan, config = read(output / 'manifest.json'), read(output / 'bird/runtime.json')
    if fingerprints() != plan['inference_runtime_sha256']:
        raise ValueError('Diagnostic source changed before admission.')
    formal.common.credentials()
    write(output / 'owner.json', {'pid': os.getpid(), 'started_utc': formal.now()})

    def refresh():
        snapshot = {'verified': True, 'checked_utc': formal.now(), 'quota': formal.query_quota()}
        admitted(plan, snapshot)
        write(output / 'shared_quota.json', snapshot)
        return snapshot

    refresh()
    runtime = formal.common.load('cli_probe_service_runtime', output / 'bird/runtime/run_comparison.py')
    runtime.start_service(output / 'bird', 1, config['service_ports'][0])
    subprocess.run([sys.executable, str(output / 'bird/runtime/preflight_official.py'),
                    '--output', str(output / 'bird')], check=True, cwd=ROOT)
    records = []
    for policy in plan['policies']:
        directory = output / 'bird/trials' / policy / plan['task_ids'][0] / 'attempt-01'
        write(output / 'bird/active-worker-01.json', {'arm': policy, 'task_id': plan['task_ids'][0],
              'windows_output': str(directory), 'wsl_output': runtime.linux(directory)})
        with (output / (policy + '.log')).open('wb') as log:
            process = subprocess.Popen([sys.executable, str(ROOT / 'experiments/windows_memory_guard.py'),
                '--result', str(output / (policy + '-memory.json')), '--limit-mib', '8192', '--',
                sys.executable, str(Path(__file__).resolve()), '--output', str(output), '--worker', policy],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        started, checked = time.monotonic(), time.monotonic()
        while process.poll() is None:
            if time.monotonic() - started >= 1800:
                subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
                break
            if time.monotonic() - checked >= 120:
                try:
                    refresh()
                except Exception:
                    write(output / 'bird/dispatch-stop.json', {'reason': 'original_budget_or_quota_unverified'})
                checked = time.monotonic()
            write(output / 'progress.json', {'state': 'running', 'policy': policy, 'pid': process.pid,
                                             'checked_utc': formal.now(), 'finished_arms': len(records)})
            time.sleep(1)
        path = directory / 'record.json'
        if not path.is_file():
            write(output / 'progress.json', {'state': 'worker_failed', 'policy': policy, 'exit_code': process.poll()})
            return
        record = read(path)
        records.append({'policy': policy, 'record_sha256': formal.digest(path),
                        **{key: record[key] for key in ('phase1_passed', 'phase2_passed', 'elapsed_seconds', 'error_class')},
                        'solver_calls': record['metadata']['actual_solver_requests'],
                        'accounting': record['metadata']['accounting']})
        if record['error_class'] == 'infra_failure' or (output / 'bird/dispatch-stop.json').exists():
            break
    closing = formal.query_quota()
    write(output / 'summary.json', {'kind': plan['kind'], 'backend': plan['backend'], 'model': plan['model'],
        'cli_version': plan['cli_version'], 'records': records, 'model_step_limit': 20,
        'observed_station_units': (closing['total_used'] - plan['opening_quota']['total_used']) / 500000,
        'original_model_cycle_station_units': common.campaign_spend(plan, closing),
        'closing_quota': closing, 'historical_results_changed': False,
        'limitation': 'Same-task mechanism check, not a benchmark accuracy estimate or recovery of original R3.'})
    write(output / 'progress.json', {'state': 'closed', 'finished_arms': len(records), 'checked_utc': formal.now()})
    print(json.dumps({'state': 'closed', 'records': records}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--origin', type=Path)
    parser.add_argument('--task-id', default='alien_1')
    parser.add_argument('--backend', choices=('codex', 'claude-code'))
    parser.add_argument('--executable', type=Path)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--worker', choices=('legacy', 'steps'))
    args = parser.parse_args()
    if args.prepare_only:
        prepare(args.output.resolve(), args.origin.resolve(), args.task_id, args.backend, args.executable)
    elif args.worker:
        worker(args.output.resolve(), args.worker)
    else:
        run(args.output.resolve())
