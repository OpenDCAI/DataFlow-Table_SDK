"""Validate/whitelist a small public task file; never restore simulator/scorer fields."""

import argparse
import hashlib
import json
from pathlib import Path
import zipfile

import prepare_worklist_validation as prep

ROOT = prep.ROOT
SOURCE_URL = 'https://huggingface.co/datasets/birdsql/bird-interact-lite/resolve/7435794/bird_interact_data.jsonl'


def public_question(payload):
    result = {key: payload.get(key) for key in ('instance_id', 'selected_database', 'amb_user_query')}
    if any(not isinstance(value, str) or not value.strip() for value in result.values()):
        raise ValueError('Nonempty public identity, database and ambiguous user query are required.')
    return result


def restore(source, output):
    if output.exists():
        raise ValueError('Fresh sanitized output required.')
    raw = source.read_bytes()
    if len(raw) > 2000000:
        raise ValueError('This operation restores only the bounded task JSONL, not databases.')
    tasks = [public_question(json.loads(line)) for line in raw.splitlines() if line.strip()]
    indexed = {row['instance_id']: row for row in tasks}
    if len(tasks) != len(indexed):
        raise ValueError('Duplicate public task identity.')
    archive = ROOT / 'runs/spider33_20261025/bird_crossbench_sources_r1.zip'
    with zipfile.ZipFile(archive) as handle:
        manifest = json.loads(handle.read(next(name for name in handle.namelist() if name.endswith('seed20260823.json'))))
        records = [json.loads(line) for line in handle.read(next(name for name in handle.namelist() if name.endswith('/our.jsonl'))).splitlines()]
    if len(tasks) != 300 or set(indexed) != set(manifest['task_ids']):
        raise ValueError('All original fixed300 identities must match before joining archive traces.')
    if any(indexed[row['task_id']]['selected_database'] != row['database'] for row in records):
        raise ValueError('Public database identity differs from the archived evaluation.')
    output.mkdir(parents=True)
    questions = output / 'public_questions.jsonl'
    questions.write_text(''.join(json.dumps(indexed[name], ensure_ascii=False) + '\n' for name in manifest['task_ids']), encoding='utf-8')
    report = {'model_calls': 0, 'tasks': 300, 'source_url': SOURCE_URL,
        'source_sha256': hashlib.sha256(raw).hexdigest(), 'source_bytes': len(raw),
        'historical_sampling_sha256': manifest['dataset_sha256'],
        'ids_and_databases_match_archived_trace': True,
        'historical_question_text_exact_version_verified': hashlib.sha256(raw).hexdigest() == manifest['dataset_sha256'],
        'allowed_fields': ['instance_id', 'selected_database', 'amb_user_query'],
        'sanitized_file_sha256': prep.digest(questions),
        'scope': 'Public objectives for offline error hypotheses only. Different source hash does not prove identical historical wording. No official BIRD execution/score restored.'}
    prep.write(output / 'provenance.json', report)
    print(json.dumps(report))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT / 'runs/spider33_20261026/bird_public_tasks_7435794.jsonl')
    parser.add_argument('--output', type=Path, default=ROOT / 'runs/spider33_20261026/bird_public_questions_r1')
    args = parser.parse_args()
    restore(args.source, args.output)
