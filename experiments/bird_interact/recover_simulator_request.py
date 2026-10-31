"""Recover the official simulator parser prompt offline, never a solver input."""

import argparse
import ast
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch

from runtime_common import read, write, completion_body


class Captured(BaseException):
    pass


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(run, trial, output):
    if output.exists():
        raise ValueError('Fresh offline reconstruction required')
    config, record = read(run / 'runtime.json'), read(trial / 'record.json')
    expected = json.loads((trial / 'simulator/starts.jsonl').read_text().splitlines()[0])
    if expected['request_number'] != 1 or record['error_class'] != 'infra_failure':
        raise ValueError('A closed failed initial simulator request required')
    row = next(json.loads(line) for line in Path(config['scoring_data']).read_text(encoding='utf-8').splitlines()
               if json.loads(line)['instance_id'] == record['task_id'])
    schemas = [action['response']['schema'] for action in record['actions'] if action['action'] == 'get_schema']
    if not schemas or any(action['action'] == 'ask_user' for action in record['actions']):
        raise ValueError('Initial simulator phase and exact observed schema required')
    question = None
    for receipt in (json.loads(line) for line in (trial / 'agent/receipts.jsonl').read_text().splitlines()):
        if not receipt.get('response_snapshot'):
            continue
        snapshot = trial / 'agent' / receipt['response_snapshot']
        if hashlib.sha256(snapshot.read_bytes()).hexdigest() != receipt['response_snapshot_sha256']:
            raise ValueError('Response evidence changed')
        raw_text = read(snapshot)['redacted_wire_text']
        try:
            body = json.loads(raw_text)
        except ValueError:
            import requests
            response = requests.Response()
            response._content = raw_text.encode('utf-8')
            response.encoding = 'utf-8'
            body = completion_body(response)
        content = body['choices'][0]['message'].get('content')
        try:
            decision = json.loads(content)
        except (TypeError, ValueError):
            continue
        arguments = decision.get('arguments') or {}
        if decision.get('action') == 'ask_user' and isinstance(arguments.get('text'), str):
            question = arguments['text']
            break
    if question is None:
        raise ValueError('No recorded initial clarification action found')
    official = Path(config['repo']) / 'external/BIRD-Interact/BIRD-Interact-ADK/user_simulator'
    prompts = load('recovery_official_prompts', official / 'prompts.py')
    segmenter = load('recovery_official_segmenter', official / 'sql_parser.py')
    tree = ast.parse((official / 'server.py').read_text(encoding='utf-8'))
    nodes = [node for node in tree.body if isinstance(node, (ast.ClassDef, ast.FunctionDef))
             and node.name in {'TaskSimState', '_parse_action'}]
    if len(nodes) != 2:
        raise ValueError('Expected the original pure official simulator helpers')
    captured = {}
    def capture(prompt, max_tokens):
        captured.update(model=config['model'], messages=[{'role': 'user', 'content': prompt}],
                        temperature=0, max_tokens=max_tokens, stream=False)
        raise Captured()
    namespace = {'Dict': Dict, 'Any': Any, 'json': json, 'segment_sql': segmenter.segment_sql,
        'USER_SIMULATOR_ACTION_PARSER': prompts.USER_SIMULATOR_ACTION_PARSER,
        'PROMPT_VERSION': 'v2', '_call_llm': capture}
    with patch('requests.sessions.Session.send', side_effect=AssertionError('Offline reconstruction forbids HTTP')):
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(official / 'server.py'), 'exec'), namespace)
        state = namespace['TaskSimState'](row)
        state.db_schema = schemas[0]
        try:
            namespace['_parse_action'](state, question)
        except Captured:
            pass
    if config.get('stream_model_requests'):
        captured.update(stream=True, stream_options={'include_usage': True})
    actual = hashlib.sha256(json.dumps(captured, sort_keys=True).encode()).hexdigest()
    output.mkdir(parents=True)
    write(output / 'payload.json', captured)
    report = {'kind': 'offline_exact_official_simulator_request', 'real_model_calls': 0,
        'task_id': record['task_id'], 'original_trial': str(trial),
        'expected_payload_sha256': expected['payload_sha256'], 'actual_payload_sha256': actual,
        'canonical_payload_exact_match': actual == expected['payload_sha256'],
        'context_is_official_privileged_simulator_context': True,
        'forbidden_as_solver_generation_input': True, 'historical_scores_changed': False,
        'official_source_hashes': {name: hashlib.sha256((official / name).read_bytes()).hexdigest()
                                   for name in ('prompts.py', 'sql_parser.py', 'server.py')}}
    write(output / 'recovery.json', report)
    if not report['canonical_payload_exact_match']:
        raise ValueError('Payload mismatch; do not dispatch the reconstructed request')
    print(json.dumps({key: report[key] for key in ('task_id', 'real_model_calls', 'canonical_payload_exact_match')}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for name in ('run', 'trial', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    main(args.run.resolve(), args.trial.resolve(), args.output.resolve())
