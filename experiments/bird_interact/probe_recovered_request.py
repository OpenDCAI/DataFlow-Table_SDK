"""One accounted serial transport probe; never scores or retries a BIRD task."""

import argparse
import contextlib
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import time

from runtime_common import AccountedTransport, append, audit, now, read, write
from run_comparison import quota


def live(pid):
    if not pid:
        return False
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x100000 | 0x1000, False, int(pid))
    if not handle:
        if ctypes.get_last_error() == 87: return False
        raise PermissionError('Cannot verify prior coordinator liveness')
    try:
        status = kernel.WaitForSingleObject(handle, 0)
        if status not in {0, 258}: raise RuntimeError('Unknown process wait status')
        return status == 258
    finally:
        kernel.CloseHandle(handle)


def main(run, recovered, output, old_coordinator):
    if output.exists(): raise ValueError('Fresh diagnostic required; no retry')
    state = read(run / 'progress.json')
    if state['state'] != 'stopped' or live(old_coordinator) or any(live(w.get('pid')) for w in state['workers']):
        raise ValueError('Serial diagnostic requires a verified stopped evaluation')
    if audit(run / 'trials')['unclosed']:
        raise ValueError('Prior requests still lack terminal receipts')
    proof, body = read(recovered / 'recovery.json'), read(recovered / 'payload.json')
    identity = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    if not proof['exact_second_request_recovered'] or identity != proof['checks'][-1]['expected_sha256']:
        raise ValueError('Recovered payload does not match the failed request')
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(Path(read(run / 'runtime.json')['repo']) / 'config.local.py'))
    opening = quota()
    if opening['available_usd'] < 20: raise ValueError('Account reserve unavailable')
    output.mkdir(parents=True)
    write(output / 'plan.json', {'kind': 'serial_same_payload_transport_diagnostic_not_accuracy',
        'maximum_real_requests': 1, 'automatic_retry': False, 'scored_task': False,
        'canonical_payload_sha256': identity, 'source_failed_trial': proof['original_trial'],
        'diagnostic_network_read_timeout_seconds': 180, 'original_timeout_seconds': 600,
        'opening_quota': opening, 'concurrency_causality_not_proven_by_one_sequential_probe': True})
    transport = AccountedTransport(output / 'agent', output, os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'],
        'agent', 1, proof['task_id'], 'serial_transport_probe')
    original = transport.original_request
    started = time.monotonic()
    def request(*args, **kwargs):
        def headers(response, *unused, **ignored):
            append(output / 'headers.jsonl', {'time_utc': now(), 'seconds_to_headers': time.monotonic() - started,
                'http_status': response.status_code, 'content_type': response.headers.get('content-type'),
                'transfer_encoding': response.headers.get('transfer-encoding'),
                'content_length': response.headers.get('content-length'),
                'request_id': response.headers.get('x-request-id')})
        return original(*args, **kwargs, hooks={'response': headers})
    transport.original_request = request
    result = {'real_requests': 1, 'scored_task': False, 'model_output_executed': False}
    try:
        response = transport.call(body, timeout=180)
        result.update(http_status=response.status_code, response_model=response.json().get('model'))
    except Exception as error:
        result.update(error_type=type(error).__name__)
    result.update(seconds=time.monotonic() - started, accounting=audit(output))
    try:
        closing = quota()
        result.update(closing_quota=closing,
            observed_account_delta_usd=(opening['available_units']-closing['available_units'])/500000,
            cost_interpretation='Observed movement may include delayed billing of prior unknown-usage requests.')
    except Exception as error:
        result['closing_account_error'] = type(error).__name__
    write(output / 'result.json', result)
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('run', 'recovered', 'output'): p.add_argument('--' + name, type=Path, required=True)
    p.add_argument('--old-coordinator', type=int, required=True)
    args = p.parse_args()
    main(args.run.resolve(), args.recovered.resolve(), args.output.resolve(), args.old_coordinator)
