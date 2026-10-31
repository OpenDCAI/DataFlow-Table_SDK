"""At most two same-payload path probes; never rerun or score a BIRD task."""

import argparse
import ast
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
import sys
import time

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection

from runtime_common import AccountedTransport, audit, incomplete_generation_placeholder, now, read, write


def recognizable_action(content):
    action = content.split('</s>')[0].strip() if '</s>' in content else content.split('\n')[0].strip()
    if '<s>' in action:
        action = action[action.find('<s>'):].replace('<s>', '').strip()
    try:
        node = ast.parse(action, mode='eval').body
    except SyntaxError:
        return False
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.keywords:
        return False
    if node.func.id == 'unanswerable':
        return not node.args
    return (node.func.id in {'labeled', 'unlabeled'} and len(node.args) == 1
            and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str))


def probe(output, body, base, key, *, device=None):
    if output.exists():
        raise ValueError('One fresh arm, no retry')
    output.mkdir(parents=True)
    transport = AccountedTransport(output / 'simulator', output, base, key, 'simulator', 1,
        'isolated_official_parser_probe', 'network_diagnostic', capture_responses=True,
        detect_incomplete_responses=True)
    original = transport.original_request
    if device:
        class BoundAdapter(HTTPAdapter):
            def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
                kwargs['socket_options'] = [*HTTPConnection.default_socket_options,
                    (socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode() + b'\0')]
                return super().init_poolmanager(connections, maxsize, block=block, **kwargs)
        def bound(session, *args, **kwargs):
            session.mount('http://', BoundAdapter(max_retries=0))
            session.mount('https://', BoundAdapter(max_retries=0))
            return original(session, *args, **kwargs)
        transport.original_request = bound
    result = {'device_binding': device, 'real_requests_limit': 1, 'automatic_retry': False,
              'scored_task': False, 'model_output_executed': False, 'simulator_action_recognized': False}
    started = time.monotonic()
    try:
        response = transport.call(body, timeout=90)
        parsed = response.json()
        content = str(((parsed.get('choices') or [{}])[0].get('message') or {}).get('content') or '')
        result.update(http_status=response.status_code,
            incomplete_placeholder=incomplete_generation_placeholder(parsed),
            simulator_action_recognized=recognizable_action(content))
    except Exception as error:
        result['error_type'] = type(error).__name__
    result.update(seconds=time.monotonic() - started, accounting=audit(output))
    write(output / 'result.json', result)
    return result


def physical_probe(output, body, base, key):
    script = str(Path(__file__).resolve()).replace('\\', '/')
    linux_script = '/mnt/' + script[0].lower() + script[2:]
    target = str(output / 'wsl_physical').replace('\\', '/')
    linux_target = '/mnt/' + target[0].lower() + target[2:]
    python = subprocess.check_output(['wsl.exe', '-d', 'Ubuntu-24.04', '--', 'sh', '-c',
        'printf %s "$HOME/.venvs/bird-interact-adk/bin/python"'], text=True).strip()
    process = subprocess.run(['wsl.exe', '-d', 'Ubuntu-24.04', '-u', 'root', '--', python, '-u', linux_script,
        '--child-output', linux_target], input=json.dumps({'body': body, 'base': base, 'key': key}),
        capture_output=True, text=True, encoding='utf-8', timeout=115)
    return {'environment': 'wsl_physical_eth3', **json.loads(process.stdout)}


def continue_physical(recovered, output):
    proof, body, plan = read(recovered / 'recovery.json'), read(recovered / 'payload.json'), read(output / 'plan.json')
    old = read(output / 'report.json')
    if (old['real_requests'] != 1 or plan['maximum_real_requests'] != 2
            or (output / 'continued_report.json').exists() or (output / 'wsl_physical').exists()
            or audit(output)['starts'] != 1 or audit(output)['unknown_usage']):
        raise ValueError('Only the unused second arm of the original two-call diagnostic is eligible')
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    if digest != proof['expected_payload_sha256'] or digest != plan['original_payload_sha256']:
        raise ValueError('The exact original simulator payload must remain unchanged')
    receipt = json.loads((output / 'windows/simulator/receipts.jsonl').read_text().splitlines()[0])
    snapshot = output / 'windows/simulator' / receipt['response_snapshot']
    if hashlib.sha256(snapshot.read_bytes()).hexdigest() != receipt['response_snapshot_sha256']:
        raise ValueError('Prior response changed')
    content = json.loads(read(snapshot)['redacted_wire_text'])['choices'][0]['message']['content']
    if not recognizable_action(content):
        raise ValueError('Windows did not return an official parser function; do not spend the second call')
    write(output / 'offline_reinterpretation.json', {'time_utc': now(), 'real_model_calls': 0,
        'prior_report_sha256': hashlib.sha256((output / 'report.json').read_bytes()).hexdigest(),
        'response_snapshot_sha256': receipt['response_snapshot_sha256'],
        'simulator_action_recognized': True,
        'diagnostic_bug': 'The diagnostic used obsolete AMB/LOC/UNA labels instead of actual labeled/unlabeled/unanswerable function output.',
        'formal_simulator_unchanged': True, 'historical_scores_changed': False})
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(Path(__file__).resolve().parents[2] / 'config.local.py'))
    from run_comparison import quota
    if quota()['available_usd'] < 50:
        raise ValueError('Diagnostic reserve unavailable')
    second = physical_probe(output, body, os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
    closing = quota()
    report = {'time_utc': now(), 'observations': [{**old['observations'][0], 'simulator_action_recognized': True}, second],
        'real_requests': audit(output)['starts'], 'closing_quota': closing,
        'observed_shared_account_movement_usd': (plan['opening_quota']['available_units'] - closing['available_units']) / 500000,
        'request_limit_not_reset': True, 'no_task_scores_changed': True, 'no_os_routes_changed': True,
        'original_report_preserved': True, 'causality_limitation': plan['confounders']}
    write(output / 'continued_report.json', report)
    print(json.dumps(report), flush=True)


def main(recovered, output):
    if output.exists():
        raise ValueError('Fresh diagnostic required')
    proof, body = read(recovered / 'recovery.json'), read(recovered / 'payload.json')
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    if not proof['canonical_payload_exact_match'] or digest != proof['expected_payload_sha256']:
        raise ValueError('Exact simulator payload identity required')
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(Path(__file__).parent))
    from run_comparison import quota
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(root / 'config.local.py'))
    opening = quota()
    if opening['available_usd'] < 50:
        raise ValueError('Diagnostic reserve unavailable')
    output.mkdir(parents=True)
    write(output / 'plan.json', {'time_utc': now(), 'maximum_real_requests': 2,
        'automatic_retry': False, 'automatic_expansion': False, 'original_payload_sha256': digest,
        'original_failed_trial': proof['original_trial'], 'opening_quota': opening,
        'historical_scores_changed': False, 'solver_never_receives_simulator_privileged_context': True,
        'second_arm_condition': 'Windows returns a recognizable official parser action; otherwise stop at one request',
        'confounders': 'Previous WSL-default failure and current Windows/physical probes differ in time and cache state.',
        'spending_scope': 'Small diagnostic under active goal; overlapping account window, not added to the main observed deduction.'})
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    rows = [{'environment': 'windows_default', **probe(output / 'windows', body, base, key)}]
    if rows[0]['simulator_action_recognized'] and not rows[0]['accounting']['unknown_usage']:
        rows.append(physical_probe(output, body, base, key))
    report = {'time_utc': now(), 'observations': rows, 'real_requests': sum(row['accounting']['starts'] for row in rows),
              'no_task_scores_changed': True, 'no_os_routes_changed': True}
    try:
        closing = quota()
        report.update(closing_quota=closing,
            observed_shared_account_movement_usd=(opening['available_units'] - closing['available_units']) / 500000)
    except Exception as error:
        report['closing_account_error'] = type(error).__name__
    write(output / 'report.json', report)
    print(json.dumps(report), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--recovered', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--child-output', type=Path)
    parser.add_argument('--continue-physical', action='store_true')
    args = parser.parse_args()
    if args.child_output:
        credential = json.load(sys.stdin)
        print(json.dumps(probe(args.child_output, credential['body'], credential['base'], credential['key'], device='eth3')))
    elif args.continue_physical:
        continue_physical(args.recovered.resolve(), args.output.resolve())
    else:
        main(args.recovered.resolve(), args.output.resolve())
