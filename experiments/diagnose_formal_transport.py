"""At most three serial, accounted transport probes; never execute or score replies."""

import argparse
import copy
import json
import os
from pathlib import Path
import sys
import time

import run_upgrade_crossbench as common
from eval_file_io import write_json_atomic as write

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'experiments/bird_interact'))
from runtime_common import AccountedTransport, audit


def run(root):
    if common.read(root / 'progress.json')['state'] != 'controllers_closed':
        raise ValueError('Drain formal model work before serial diagnostics.')
    recovery = common.read(root / 'diagnostics/recovered_alien1_second/recovery.json')
    if not recovery['exact_second_request_recovered']:
        raise ValueError('A verified original request is required.')
    payload = common.read(root / 'diagnostics/recovered_alien1_second/payload.json')
    output = root / 'diagnostics/serial_protocol_three'
    output.mkdir(exist_ok=False)
    common.credentials()
    write(output / 'plan.json', {'maximum_requests': 3, 'parallelism': 1, 'scored': False,
        'replies_executed': False, 'automatic_retry': False, 'timeout_seconds': 90,
        'exact_request_sha256': recovery['checks'][-1]['expected_sha256'],
        'comparison': 'Exact failed JSON-mode request; same messages without response_format; tiny JSON-mode control.'})
    variants = [('exact_json', payload), ('without_response_format', {k: v for k, v in payload.items() if k != 'response_format'}),
        ('tiny_json_control', {'model': common.MODEL, 'messages': [{'role': 'user', 'content': 'Return only the JSON object {"ok":true}.'}],
                               'max_tokens': 128, 'temperature': 0, 'response_format': {'type': 'json_object'}})]
    results = []
    for label, body in variants:
        transport = AccountedTransport(output / label, output, os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'],
            'agent', 1, 'protocol_diagnostic', label, capture_responses=True, detect_incomplete_responses=True)
        before = time.monotonic()
        result = {'variant': label, 'scored': False}
        try:
            response = transport.call(copy.deepcopy(body), timeout=90)
            parsed = response.json()
            content = ((parsed.get('choices') or [{}])[0].get('message') or {}).get('content')
            result.update(http_status=response.status_code, error=parsed.get('error'),
                returned_model=parsed.get('model'), content_chars=len(content or ''), usage_known=bool(parsed.get('usage')))
        except Exception as error:
            result.update(error_type=type(error).__name__)
        result['seconds'] = time.monotonic() - before
        results.append(result)
        write(output / 'results.json', {'results': results, 'audit': audit(output)})
        print(json.dumps(result), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    run(parser.parse_args().output.resolve())
