"""Restore a missing summary from preserved records and an offline official score."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def restore(trial, score_file):
    destination = trial / 'summary.json'
    if destination.exists():
        raise ValueError('Never replace an existing summary')
    config = read(trial / 'trial_config.json')
    records = jsonl(trial / 'records.jsonl')
    score = read(score_file)
    if len(records) != 1 or records[0]['task_id'] != config['task_id']:
        raise ValueError('One preserved record for the configured task is required')
    record = records[0]
    if record.get('error_class') is not None:
        raise ValueError('Recovery requires a completed generation record')
    if (score.get('scorer') != 'official_eval_utils.duckdb_match_isolated'
            or score.get('submitted') != 1 or len(score.get('rows', [])) != 1
            or score['rows'][0].get('instance_id') != config['task_id']
            or score['rows'][0].get('error') or score['rows'][0].get('score') not in (0, 1)
            or score.get('correct') != score['rows'][0]['score']):
        raise ValueError('A completed official score without scorer errors is required')
    metadata = record['metadata']
    source = Path(config['source_root'])
    expected_entry = source / 'tableflow/extraction/extraction_entry.py'
    if (metadata.get('module_entry_file') != str(expected_entry)
            or metadata.get('module_source_hashes') != config['sources']
            or any(digest(source / relative) != expected for relative, expected in config['sources'].items())):
        raise ValueError('Frozen source provenance mismatch')
    candidates = jsonl(trial / 'submission/results_metadata.jsonl')
    if len(candidates) != 1 or candidates[0].get('instance_id') != config['task_id']:
        raise ValueError('One original submission is required')
    candidate = candidates[0]
    root = (trial / 'submission' / config['task_id']).resolve()
    database = (root / candidate['answer_or_path']).resolve()
    if candidate.get('answer_type') != 'file' or not database.is_relative_to(root) or not database.is_file():
        raise ValueError('Original candidate is missing or outside its task directory')
    events, starts = {}, set()
    for file in (trial / 'usage-ledger').glob('*.jsonl'):
        for event in jsonl(file):
            if event['attempt_id'] in events:
                raise ValueError('Duplicate attempt completion')
            events[event['attempt_id']] = event
    for file in (trial / 'attempt-starts').glob('*.jsonl'):
        starts.update(event['attempt_id'] for event in jsonl(file))
    if (not starts or starts != events.keys() or len(starts) > config['shared_model_request_limit']
            or any(event.get('requested_model') != config['model'] for event in events.values())):
        raise ValueError('Model attempt accounting is incomplete or violates the budget')
    usage = Counter()
    for event in events.values():
        values = event.get('usage') or {}
        usage['input'] += int(values.get('prompt_tokens') or values.get('input_tokens') or 0)
        usage['output'] += int(values.get('completion_tokens') or values.get('output_tokens') or 0)
        usage['cached_input'] += int((values.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
    proof = {'reason': 'preserved generation and candidate; interrupted offline scoring', 'model_calls': 0,
             'recovered_utc': datetime.now(timezone.utc).isoformat(),
             'original_record_sha256': digest(trial / 'records.jsonl'), 'candidate_sha256': digest(database),
             'official_score_file': str(score_file.resolve()), 'official_score_sha256': digest(score_file)}
    payload = {'profile': config['profile'], 'task_id': config['task_id'], 'score': score,
               'request_budget': {'used': len(starts), 'limit': config['shared_model_request_limit']},
               'requests': len(events), 'errors': sum(e.get('http_status') != 200 for e in events.values()),
               'usage': dict(usage), 'unknown_usage': sum(not e.get('usage_known') for e in events.values()),
               'module_calls': len(metadata.get('extraction_module_calls') or []), 'record': record,
               'estimated_cost_usd': None, 'offline_summary_recovery': proof}
    # Exclusive creation protects both correct and incorrect existing outcomes.
    with destination.open('x', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
    return proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trial', type=Path, required=True)
    parser.add_argument('--official-score', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(restore(args.trial.resolve(), args.official_score.resolve())))


if __name__ == '__main__':
    main()
