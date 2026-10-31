"""Compare account-GET network paths without inference or OS routing changes."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection


def observe(base, key, device=None):
    class BoundAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
            if device:
                kwargs['socket_options'] = [*HTTPConnection.default_socket_options,
                    (socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode() + b'\0')]
            return super().init_poolmanager(connections, maxsize, block=block, **kwargs)
    parsed = urlsplit(base)
    result = {'method': 'GET', 'path': '/api/usage/token/', 'device_binding': device,
              'real_model_calls': 0, 'os_routing_changed': False}
    started = time.monotonic()
    with requests.Session() as session:
        session.trust_env = False
        session.mount(parsed.scheme + '://', BoundAdapter(max_retries=0))
        try:
            response = session.get(parsed.scheme + '://' + parsed.netloc + '/api/usage/token/',
                headers={'Authorization': 'Bearer ' + key}, timeout=(5, 12), allow_redirects=False)
            result.update(http_status=response.status_code, content_type=response.headers.get('content-type'),
                          request_id=response.headers.get('x-request-id'))
            value = (response.json().get('data') or {}).get('total_available')
            if type(value) is int:
                result['available_usd'] = value / 500000
        except Exception as error:
            result['error_type'] = type(error).__name__
    result['seconds'] = time.monotonic() - started
    return result


def main(output):
    if output.exists():
        raise ValueError('Fresh read-only diagnostic output required')
    root = Path(__file__).resolve().parents[2]
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(root / 'config.local.py'))
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    rows = [{'environment': 'windows_default', **observe(base, key)}]
    script = str(Path(__file__).resolve()).replace('\\', '/')
    linux_script = '/mnt/' + script[0].lower() + script[2:]
    python = subprocess.check_output(['wsl.exe', '-d', 'Ubuntu-24.04', '--', 'sh', '-c',
        'printf %s "$HOME/.venvs/bird-interact-adk/bin/python"'], text=True).strip()
    for environment, device in (('wsl_default', None), ('wsl_physical_eth3', 'eth3')):
        command = ['wsl.exe', '-d', 'Ubuntu-24.04', '-u', 'root', '--', python, '-u', linux_script, '--child']
        if device:
            command += ['--device', device]
        try:
            process = subprocess.run(command, input=json.dumps({'base': base, 'key': key}),
                capture_output=True, text=True, encoding='utf-8', timeout=25)
            if process.returncode:
                rows.append({'environment': environment, 'error_type': 'child_process_failed',
                             'returncode': process.returncode})
            else:
                rows.append({'environment': environment, **json.loads(process.stdout)})
        except subprocess.TimeoutExpired:
            rows.append({'environment': environment, 'error_type': 'child_observation_timeout'})
    output.mkdir(parents=True)
    report = {'kind': 'readonly_network_path_diagnostic', 'real_model_calls': 0,
              'os_routing_changed': False, 'gateway_host': urlsplit(base).netloc,
              'observations': rows, 'limitation': 'Account GET success does not prove model POST stability.'}
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--child', action='store_true')
    parser.add_argument('--device')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.child:
        credential = json.load(sys.stdin)
        print(json.dumps(observe(credential['base'], credential['key'], args.device)))
    else:
        main(args.output.resolve())
