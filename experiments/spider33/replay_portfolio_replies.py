"""Decode saved one-shot judge replies offline; do not generate or rejudge."""

import argparse
import json
from pathlib import Path
import sys
import types
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from tableflow.extraction.core.judge_reply import decode_judge_reply
import run_portfolio_selection as experiment


def replay(output, legs):
    last = legs[-1]
    if output.exists() or not output.resolve().is_relative_to(ROOT / 'runs'):
        raise ValueError('Fresh owned diagnostic output required.')
    if any(not (leg / 'terminal_audit.json').is_file() for leg in legs):
        raise ValueError('Wait for all one-shot selections to be terminal; do not duplicate live work.')
    manifest = experiment.read(last / 'experiment_manifest.json')
    with zipfile.ZipFile(last / 'frozen_runtime.zip') as archive:
        for path, sha in manifest['runtime_hashes'].items():
            payload = archive.read(Path(path).relative_to(ROOT).as_posix())
            if experiment.hashlib.sha256(payload).hexdigest() != sha:
                raise ValueError('Frozen selector archive does not match its manifest.')
        source = archive.read('src/tableflow/extraction/core/portfolio_selection.py')
        decoder_name = 'src/tableflow/extraction/core/judge_reply.py'
        decoder = archive.read(decoder_name) if decoder_name in archive.namelist() else None
    package = types.ModuleType('_frozen_portfolio_package')
    package.__path__ = []
    sys.modules[package.__name__] = package
    if decoder is not None:
        module = types.ModuleType(package.__name__ + '.judge_reply')
        sys.modules[module.__name__] = module
        exec(compile(decoder, '<verified frozen reply decoder>', 'exec'), module.__dict__)
    frozen = types.ModuleType(package.__name__ + '.portfolio_selection')
    frozen.__package__ = package.__name__
    sys.modules[frozen.__name__] = frozen
    exec(compile(source, '<verified frozen portfolio selector>', 'exec'), frozen.__dict__)
    output.mkdir(parents=True)
    proof = {'model_requests': 0, 'kind': 'cached_response_transport_decoding_only',
             'no_new_judgements': True, 'raw_choices_preserved': True, 'rows': [],
             'replay_runtime_hashes': {str(path): experiment.digest(path) for path in (
                 Path(__file__), ROOT / 'src/tableflow/extraction/core/judge_reply.py')}}
    for job in manifest['jobs']:
        task = job['task_id']
        packet_path = Path(job['packet'])
        if experiment.digest(packet_path) != job['packet_sha256']:
            raise ValueError('Candidate packet changed.')
        packet = experiment.read(packet_path)
        original = last / 'decisions' / (task + '.json')
        if not original.is_file():
            continue
        value = experiment.read(original)
        replies = [leg / 'completions' / (task + '.json') for leg in legs]
        replies = [path for path in replies if path.is_file()]
        if len(replies) > 1:
            raise ValueError('More than one response for a task would violate one-shot selection.')
        if replies:
            raw = experiment.read(replies[0])
            if raw['finish_reason'] != 'length':
                def cached(_messages):
                    return decode_judge_reply(raw['content'])
                value = {**frozen.select_extraction_candidate(packet['question'], packet['documentation'],
                    [frozen.ExtractionCandidate(**c) for c in packet['candidates']],
                    preferred_id=packet['preferred_id'], judge=cached,
                    maximum_characters=manifest['max_message_characters']),
                    'task_id': task, 'cached_response_validation': True, 'new_model_requests': 0,
                    'raw_response_sha256': experiment.digest(replies[0])}
        experiment.write(output / 'decisions' / (task + '.json'), value)
        mapping = experiment.read(last / 'private_route_maps' / (task + '.json'))
        experiment.write(output / 'private_route_maps' / (task + '.json'), mapping)
        proof['rows'].append({'task_id': task, 'original_decision_sha256': experiment.digest(original),
                              'replayed_decision_sha256': experiment.digest(output / 'decisions' / (task + '.json'))})
    experiment.write(output / 'transport_replay_proof.json', proof)
    experiment.write(output / 'experiment_manifest.json', manifest)
    # Only after every repaired decoding choice is frozen do we join labels.
    return experiment.score_frozen_choices(output, manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--legs', nargs='+', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline decoding forbids network')):
        report = replay(args.output.resolve(), [p.resolve() for p in args.legs])
    print(json.dumps({k: report[k] for k in ('completed', 'correct_selected', 'correct_default_same_tasks',
                                            'rescued', 'regressions', 'candidate_oracle_coverage')}))


if __name__ == '__main__':
    main()
