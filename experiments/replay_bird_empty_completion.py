"""Replay a complete saved response; never turn reasoning into an answer or spend tokens."""

import argparse
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import requests

import audit_bird_response_normalization as normalization
import run_bird_protocol_probe as probe


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def normalized(snapshot, module):
    response = requests.Response()
    response.status_code = snapshot['http_status']
    response._content = snapshot['redacted_wire_text'].encode('utf-8')
    response.headers['content-type'] = snapshot['content_type']
    return module.completion_body(response)


def replay(root, output, revision):
    if output.exists():
        raise ValueError('Preserve earlier forensic evidence.')
    candidates = []
    for path in (root / 'bird/trials').rglob('agent/receipts.jsonl'):
        for row in probe.auto.auditor.events(path, []):
            if not row['usage_known'] and row.get('response_snapshot'):
                candidates.append((path.parent, row))
    if len(candidates) != 1:
        raise ValueError('This exact-response replay requires one explicitly selected unknown-usage receipt.')
    agent, receipt = candidates[0]
    snapshot_path = agent / receipt['response_snapshot']
    if probe.formal.digest(snapshot_path) != receipt['response_snapshot_sha256']:
        raise ValueError('The retained snapshot changed.')
    snapshot = probe.formal.read(snapshot_path)
    if snapshot['saved_text_truncated']:
        raise ValueError('A partial capture cannot establish missing visible text or final usage.')
    original_path = root / 'bird/runtime/runtime_common.py'
    original_text = original_path.read_text(encoding='utf-8')
    reviewed = probe.subprocess.check_output(['git', 'show', revision + ':experiments/bird_interact/runtime_common.py'],
        cwd=probe.formal.ROOT).decode('utf-8')
    replacement, change = probe.replace_completion_normalizer(original_text, reviewed)
    old = load(original_path, '_recorded_empty_completion_runtime')
    namespace = {'__file__': str(original_path), '__name__': '_amended_empty_completion_runtime'}
    exec(compile(replacement, str(original_path), 'exec'), namespace)
    class Amended:
        completion_body = staticmethod(namespace['completion_body'])
    product = load(root / 'source/sources/control52/tableflow/extraction/core/model_output.py',
                   '_recorded_empty_completion_product')
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay cannot use network')):
        before, after = normalized(snapshot, old), normalized(snapshot, Amended)
        old_usage, new_usage = product.completion_usage(before), product.completion_usage(after)
        reply = product.completion_response(after)
        if (old_usage['usage_known'] or not new_usage['usage_known'] or reply['content']
                or reply['finish_reason'] != 'length'):
            raise ValueError('The retained empty-visible/length/known-usage mechanism was not reproduced.')
        limits = []
        def synthetic_request(messages, maximum):
            limits.append(maximum)
            if len(limits) == 1:
                return after
            return {'choices': [{'message': {'content': '{"action":"get_schema","arguments":{}}'},
                                 'finish_reason': 'stop'}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}
        payload, recovered = product.request_json_completion(synthetic_request, [], max_tokens=500,
                                                             retry_max_tokens=4000)
        if limits != [500, 4000] or recovered['protocol_attempts'] != 2:
            raise ValueError('The unchanged bounded format-retry policy was not reached.')
    result = {'kind': 'exact_saved_empty_completion_replay_not_task_score', 'model_calls': 0,
        'original_receipt_sha256': probe.formal.digest(agent / 'receipts.jsonl'),
        'response_snapshot_sha256': receipt['response_snapshot_sha256'],
        'recorded_runtime_sha256': probe.formal.digest(original_path), **change,
        'reviewed_revision': revision, 'wire_capture_complete': True,
        'before': {'usage_known': old_usage['usage_known'], 'choices': len(before.get('choices', []))},
        'after': {'usage_known': new_usage['usage_known'], 'visible_characters': len(reply['content']),
                  'finish_reason': reply['finish_reason'], 'usage': new_usage['raw']},
        'synthetic_retry_validation': {'limits': limits, 'attempts': recovered['protocol_attempts'],
            'second_reply_is_synthetic_not_a_real_answer': True, 'model_calls': 0},
        'historical_receipt_changed': False,
        'interpretation': 'The complete upstream SSE contains final usage and a length finish, but only '
            'reasoning text. The recorded normalizer loses the envelope when visible content is empty. '
            'The amendment retains accounting/finish without exposing reasoning as an answer, allowing '
            'the original bounded format retry. This is not an accuracy gain or a repaired live task.'}
    probe.formal.write(output, result)
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--revision', required=True)
    args = parser.parse_args()
    replay(args.root.resolve(), args.output.resolve(), args.revision)
