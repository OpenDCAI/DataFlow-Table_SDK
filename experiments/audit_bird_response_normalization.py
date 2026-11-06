"""Replay saved replies through the exact recorded local normalizer, offline."""

import argparse
from collections import Counter
import importlib.util
import io
import json
from pathlib import Path

import requests

import resume_bird_formal as recovery

formal = recovery.formal
auditor = recovery.auditor


def frames_and_text(wire):
    streamed = wire.lstrip().startswith('data:')
    frames = [json.loads(line[5:]) for line in wire.splitlines()
              if line.startswith('data:') and line[5:].strip() != '[DONE]'] if streamed else [json.loads(wire)]
    pieces = []
    for frame in frames:
        for choice in frame.get('choices') or []:
            value = (choice.get('delta') or choice.get('message') or {}).get('content')
            if isinstance(value, str):
                pieces.append(value)
    return frames, ''.join(pieces), streamed


def replay(snapshot, runtime):
    if snapshot.get('saved_text_truncated'):
        raise ValueError('A truncated saved snapshot cannot prove complete local replay.')
    wire = snapshot['redacted_wire_text']
    frames, original, streamed = frames_and_text(wire)
    response = requests.Response()
    response.status_code = snapshot['http_status']
    if streamed:
        response.headers['content-type'] = 'text/event-stream'
        response.raw = io.BytesIO(wire.encode('utf-8'))
        response._content = False
        runtime.buffer_sse_until_done(response)
    else:
        response._content = wire.encode('utf-8')
        response.headers['content-type'] = 'application/json'
    try:
        body = runtime.completion_body(response)
        choices = body.get('choices') or [{}]
        normalized = (choices[0].get('message') or {}).get('content') or ''
    finally:
        response.close()
    try:
        json.loads(original)
        valid_json = True
    except ValueError:
        valid_json = False
    return {'streamed': streamed,
            'done_marker_present': any(line.startswith('data:') and line[5:].strip() == '[DONE]'
                                       for line in wire.splitlines()) if streamed else None,
            'content_characters': len(original),
            'normalization_preserved_content': original == normalized,
            'raw_assistant_body_is_complete_json': valid_json,
            'finish_reason': choices[0].get('finish_reason'),
            'noncontent_delta_fields': sorted({key for frame in frames for choice in frame.get('choices') or []
                for key in (choice.get('delta') or {}) if key != 'content'})}


def load_runtime(root):
    path = root / 'bird/runtime/runtime_common.py'
    hashes = formal.read(root / 'bird/runtime_hashes.json')
    normalized = {name.replace('\\', '/'): value for name, value in hashes.items()}
    if len(normalized) != len(hashes) or 'runtime/runtime_common.py' not in normalized:
        raise ValueError('Ambiguous or missing recorded normalizer fingerprint.')
    expected = normalized['runtime/runtime_common.py']
    if formal.digest(path) != expected:
        raise ValueError('Recorded normalizer source changed.')
    name = '_offline_bird_runtime_' + expected[:12]
    spec = importlib.util.spec_from_file_location(name, path)
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    return runtime, expected


def audit(root, probe, output):
    if output.exists():
        raise ValueError('Use a new offline audit artifact, not an overwritten result.')
    config = formal.read(root / 'bird/runtime.json')
    records = recovery.retained_records(root, set(config['task_ids']))
    linked = auditor.linked_roots(root)
    selected = []
    for task, row in records.items():
        if 'valid JSON action object' not in str(row['record'].get('error')):
            continue
        trial = Path(row['output'])
        segment = next((segment for segment in linked if trial.is_relative_to(segment)), None)
        if segment is None:
            raise ValueError('Trial is outside its documented lineage.')
        selected.append((segment, trial / 'agent', task, -1))
    probe_trial = probe / 'bird/trials/current/alien_5/attempt-01/agent'
    selected += [(probe, probe_trial, 'alien_5', index) for index in (-3, -2, -1)]
    runtimes, evidence, counts = {}, [], Counter()
    for segment, directory, task, index in selected:
        if segment not in runtimes:
            runtimes[segment] = load_runtime(segment)
        runtime, digest = runtimes[segment]
        malformed = []
        receipts = auditor.events(directory / 'receipts.jsonl', malformed)
        if malformed:
            raise ValueError('Malformed source ledger.')
        receipt = receipts[index]
        path = (directory / receipt['response_snapshot']).resolve()
        if (not path.is_relative_to(directory.resolve())
                or formal.digest(path) != receipt['response_snapshot_sha256']):
            raise ValueError('Response snapshot location or hash changed.')
        result = replay(formal.read(path), runtime)
        counts['responses'] += 1
        counts['content_preserved'] += result['normalization_preserved_content']
        counts['done_marker_present'] += result['done_marker_present'] is True
        counts['invalid_json_in_saved_raw_body'] += not result['raw_assistant_body_is_complete_json']
        counts['finish_' + str(result['finish_reason'])] += 1
        evidence.append({'task_id': task, 'request_number': receipt['request_number'],
            'max_tokens': receipt['max_tokens'], 'response_sha256': formal.digest(path),
            'normalizer_sha256': digest, **result})
    if counts['responses'] != counts['content_preserved']:
        raise ValueError('The local normalizer changed saved content; investigate before attributing failure.')
    formal.write(output, {'model_calls_by_audit': 0, 'network_requests_by_audit': 0,
        'formal_results_changed': False, 'counts': dict(counts), 'evidence': evidence,
        'scope': 'Saved response to local buffer/normalizer only. This does not prove that the saved '
                 'response is identical to an upstream provider log, identify an upstream cause, '
                 'or establish a counterfactual quality gain. No response content or SQL is exported.'})
    print(dict(counts))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--formal-root', required=True, type=Path)
    parser.add_argument('--probe-root', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    audit(args.formal_root.resolve(), args.probe_root.resolve(), args.output.resolve())
