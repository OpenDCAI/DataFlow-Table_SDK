"""Reconstruct a stalled second request offline; require exact wire-hash identity."""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import requests

from runtime_common import AccountedTransport, read, write


class Captured(BaseException):
    pass


def main(run, trial, output):
    if output.exists():
        raise ValueError('Fresh diagnostic output required')
    config = read(run / 'runtime.json')
    record = read(trial / 'record.json')
    starts = [json.loads(line) for line in (trial / 'agent/starts.jsonl').read_text().splitlines()]
    receipts = [json.loads(line) for line in (trial / 'agent/receipts.jsonl').read_text().splitlines()]
    if len(starts) != 2 or len(record['actions']) != 1 or record['actions'][0]['action'] != 'get_schema':
        raise ValueError('This diagnostic requires exactly one captured schema action and two model requests')
    first = record['actions'][0]
    output.mkdir(parents=True)
    report = {'kind': 'offline_exact_payload_reconstruction', 'real_model_calls': 0,
              'original_trial': str(trial), 'task_id': record['task_id'], 'checks': []}
    sys.path.insert(0, str(Path(config['source_root']) / 'harness'))
    import bird_interact.services as services
    class ReplayClient:
        def __init__(self, urls): self.urls = urls
        def initialize(self, **kwargs): pass
        def cleanup(self, task_id): pass
        def schema(self, task_id): return first['response']['schema']

    class ReplayTransport(AccountedTransport):
        def call(self, payload, timeout=600):
            self.used += 1
            body = json.loads(json.dumps(payload))
            if body.get('max_tokens') == 1200: body['max_tokens'] = 4000
            actual = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            expected = starts[self.used - 1]['payload_sha256']
            matched = actual == expected
            report['checks'].append({'request_number': self.used, 'expected_sha256': expected,
                                     'actual_sha256': actual, 'matched': matched})
            if not matched or self.used == 2:
                report['exact_second_request_recovered'] = matched and self.used == 2 and all(x['matched'] for x in report['checks'])
                write(output / 'payload.json', body)
                raise Captured()
            response = requests.Response()
            response.status_code = 200
            response.encoding = 'utf-8'
            response._content = json.dumps({'model': config['model'], 'choices': [{'message': {'content': json.dumps({
                'action': first['action'], 'arguments': first['arguments']})}}], 'usage': receipts[0]['usage']}).encode()
            return response
    spec = importlib.util.spec_from_file_location('captured_bird_agent_job', run / 'runtime/agent_job.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.AccountedTransport = ReplayTransport
    with (patch.object(services, 'BirdServiceClient', ReplayClient),
          patch('requests.sessions.Session.send', side_effect=AssertionError('Offline replay forbids HTTP'))):
        try:
            module.main(SimpleNamespace(run_root=str(run), output=str(output / 'scripted_worker'),
                task_id=record['task_id'], arm=record['metadata']['arm'], worker=1, offline=False))
        except Captured:
            pass
    write(output / 'recovery.json', report)
    if not report.get('exact_second_request_recovered'):
        raise ValueError('No byte-identity evidence: do not dispatch this reconstructed request')
    print(json.dumps(report), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('run', 'trial', 'output'): p.add_argument('--' + name, type=Path, required=True)
    args = p.parse_args()
    main(args.run.resolve(), args.trial.resolve(), args.output.resolve())
