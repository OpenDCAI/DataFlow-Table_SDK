"""Recover a pinned public GT mirror as scorer-only data, without paid calls."""

import argparse
import copy
import hashlib
import json
from pathlib import Path

from audit_public_downloads import fetch, inspect_jsonl
from prepare_comparison import MANIFEST, ROOT, validate_public, validate_scoring
import requests


REVISION = '715285aea9222c38cafcb3dd2e7acf70118d9cb8'
BASE = 'https://raw.githubusercontent.com/DeHsc0/QueryAI/' + REVISION + '/packages/evals/dataset/'
HISTORICAL_GT_SHA256 = '92ead9c644d73d381f5b354bc11d7b6f59fcfa91e1baec3ea0fd1e3f26915762'


def merge(public_rows, gt_rows):
    index = {row['instance_id']: row for row in gt_rows}
    if len(index) != len(gt_rows) or set(index) != {row['instance_id'] for row in public_rows}:
        raise ValueError('The GT mirror must have precisely the 300 public identities, without duplicates.')
    result = []
    for original in public_rows:
        row = copy.deepcopy(original)
        gt = index[row['instance_id']]
        for name in ('sol_sql', 'external_knowledge', 'test_cases'):
            if name not in gt:
                raise ValueError('Missing controlled GT field: ' + name)
            row[name] = gt[name]
        if row.get('follow_up'):
            for name in ('sol_sql', 'external_knowledge', 'test_cases'):
                row['follow_up'][name] = (gt.get('follow_up') or {}).get(name, [])
        result.append(row)
    return result


def historical_bytes(raw):
    if hashlib.sha256(raw).hexdigest() == HISTORICAL_GT_SHA256:
        return raw, 'downloaded_bytes'
    data = [json.loads(line) for line in raw.splitlines() if line.strip()]
    restored = ''.join(json.dumps(row, ensure_ascii=True) + '\n' for row in data).encode('utf-8')
    if hashlib.sha256(restored).hexdigest() != HISTORICAL_GT_SHA256:
        raise ValueError('The mirror does not reproduce the independently recorded historical GT hash.')
    return restored, 'lossless_json_ascii_escaping_and_original_line_format'


def restore(output):
    if output.exists():
        raise ValueError('Use a fresh restoration directory.')
    public_path = ROOT / 'external/bird-interact-lite/bird_interact_data.jsonl'
    manifest = json.loads(MANIFEST.read_text())
    public_index = validate_public(manifest, public_path)
    public_rows = list(public_index.values())
    session = requests.Session()
    session.headers['User-Agent'] = 'TableFlow-BIRD-data-restoration'
    raw_gt = fetch(session, BASE + 'bird_interact_gt_kg_testcases_1008.txt')
    original_gt, serialization = historical_bytes(raw_gt)
    raw_combined = fetch(session, BASE + 'bird_interact_data_with_gt.txt')
    gt_rows = [json.loads(line) for line in raw_gt.splitlines() if line.strip()]
    mirror_rows = [json.loads(line) for line in raw_combined.splitlines() if line.strip()]
    merged = merge(public_rows, gt_rows)
    mirror_index = {row['instance_id']: row for row in mirror_rows}
    if len(mirror_index) != len(mirror_rows) or mirror_index != {row['instance_id']: row for row in merged}:
        raise ValueError('Independent GT merge differs from the published combined mirror.')
    output.mkdir(parents=True)
    (output / 'downloaded_gt_1008.txt').write_bytes(raw_gt)
    (output / 'bird_interact_gt_kg_testcases_1008.jsonl').write_bytes(original_gt)
    combined = output / 'bird_interact_with_gt.jsonl'
    combined.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in merged), encoding='utf-8')
    scoring = validate_scoring(public_index, combined)
    report = {
        'model_calls': 0, 'downloaded_code_or_sql_executed': False,
        'source_repo': 'DeHsc0/QueryAI', 'source_revision': REVISION,
        'gt_url': BASE + 'bird_interact_gt_kg_testcases_1008.txt',
        'combined_url': BASE + 'bird_interact_data_with_gt.txt',
        'gt': inspect_jsonl(raw_gt, set(public_index)),
        'combined_mirror_sha256': hashlib.sha256(raw_combined).hexdigest(),
        'independent_merge_semantically_matches_mirror': True,
        'public_input_matches_original_manifest': True,
        'scoring_validation': scoring,
        'historical_gt_sha256': HISTORICAL_GT_SHA256,
        'historical_gt_bytes_match': hashlib.sha256(original_gt).hexdigest() == HISTORICAL_GT_SHA256,
        'restored_gt_sha256': hashlib.sha256(original_gt).hexdigest(),
        'serialization': serialization,
        'historical_hash_evidence': 'Original conversation, 2026-08-10T09:22:35.684Z, local integrity-check tool output.',
        'source_scope': 'Public third-party mirror, restored to the exact independently archived original GT SHA-256.',
        'generation_boundary': 'Controlled fields are scorer/simulator-only; never supplied directly to the evaluated agent.',
        'evaluation_running': False,
    }
    (output / 'restoration.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'scoring_ready': scoring['ready'], 'valid_tasks': scoring['valid_tasks'],
                      'historical_gt_bytes_match': report['historical_gt_bytes_match'],
                      'evaluation_running': False, 'model_calls': 0, 'output': str(output)}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    restore(args.output.resolve())
