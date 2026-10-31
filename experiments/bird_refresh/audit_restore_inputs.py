"""Audit remote BIRD resource names and prepare a public-only diagnostic manifest."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import subprocess
import zipfile


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/bird_refresh_20261026/restoration_audit_r1'


def git(*arguments, cwd=ROOT):
    return subprocess.run(['git', *arguments], cwd=cwd, capture_output=True, text=True,
                          encoding='utf-8', errors='strict', check=True, timeout=120).stdout


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def run():
    if OUTPUT.exists():
        raise ValueError('Fresh audit destination required.')
    OUTPUT.mkdir(parents=True)
    refs = git('for-each-ref', '--format=%(refname:short) %(objectname)', 'refs/remotes/origin').splitlines()
    branches = []
    for ref in refs:
        name, commit = ref.split(' ', 1)
        if name == 'origin/HEAD':
            continue
        paths = git('ls-tree', '-r', '--name-only', commit).splitlines()
        candidates = [path for path in paths if re.search(r'(?i)(bird|interact)', path)
            and re.search(r'(?i)(with[_-]?gt|gt[_-]?kg|ground[_-]?truth|test[_-]?cases|bird_interact_data)', path)
            and Path(path).suffix.lower() in {'.jsonl', '.json', '.zip', '.gz', '.7z'}
            and '/results/' not in path]
        branches.append({'branch': name, 'commit': commit, 'tree_paths_checked': len(paths),
                         'identifiable_scoring_data_paths': candidates})
    public_path = ROOT / 'external/bird-interact-lite/bird_interact_data.jsonl'
    public = [json.loads(line) for line in public_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    identities = {row['instance_id']: row for row in public}
    original_manifest = ROOT / 'packages/tableflow-bench/extraction/manifests/bird_interact_lite_exp_a300_seed20260823.json'
    original = json.loads(original_manifest.read_text(encoding='utf-8'))
    if len(public) != 300 or len(identities) != 300 or set(identities) != set(original['task_ids']):
        raise ValueError('The original fixed300 identity set must match.')
    selected, seen = [], set()
    for task_id in original['task_ids']:
        database = identities[task_id]['selected_database']
        if database not in seen:
            seen.add(database)
            selected.append(task_id)
    if len(seen) != 18:
        raise ValueError('All18 official Lite databases must be represented.')
    manifest = {**original, 'requested_count': len(selected), 'dataset_sha256': digest(public_path),
        'task_ids': selected, 'selection': 'First task per database in the original locked manifest order; no score labels used.',
        'purpose': 'Initial paired diagnostic, not a completed300-task benchmark.',
        'original_manifest_sha256': digest(original_manifest)}
    save(OUTPUT / 'pilot_manifest_a18.json', manifest)
    archive = ROOT / 'runs/spider33_20261025/bird_crossbench_sources_r1.zip'
    with zipfile.ZipFile(archive) as zipped:
        records = [json.loads(line) for line in zipped.read(next(name for name in zipped.namelist()
            if name.endswith('/our.jsonl'))).splitlines() if line.strip()]
    latest = {}
    for record in records:
        if record['task_id'] in selected and record.get('error_class') != 'infra_failure':
            latest[record['task_id']] = record
    if set(latest) != set(selected):
        raise ValueError('Historical same-task subset is incomplete.')
    known = {'tasks': 18, 'p1_passed': sum(bool(row['phase1_passed']) for row in latest.values()),
             'p2_passed': sum(bool(row['phase2_passed']) for row in latest.values()),
             'scope': 'Historical subset only; provider, simulator and source versions may differ. Not a fresh paired control.'}
    control = ROOT / 'runs/extraction_goal52_20261019/relational_grain_src/tableflow/extraction'
    current = ROOT / 'src/tableflow/extraction'
    source_hashes = {label: {path.relative_to(folder).as_posix(): digest(path) for path in folder.rglob('*.py')}
                     for label, folder in [('control52', control), ('current', current)]}
    report = {'actual_model_calls': 0, 'paid_spend_usd': 0,
        'remote_branches_checked': len(branches), 'remote_resource_audit': branches,
        'identified_remote_scoring_files': sum(len(row['identifiable_scoring_data_paths']) for row in branches),
        'resource_search_limit': 'File-name/tree audit, not a proof that arbitrary opaque archives contain no dataset.',
        'public_commit': git('rev-parse', 'HEAD', cwd=public_path.parent).strip(),
        'official_adk_commit': git('rev-parse', 'HEAD', cwd=ROOT / 'external/bird-interact-upstream').strip(),
        'public_tasks': len(public), 'public_with_sol_sql': sum(bool(row.get('sol_sql')) for row in public),
        'public_with_test_cases': sum(bool(row.get('test_cases')) for row in public),
        'public_jsonl_sha256': digest(public_path), 'historical_subset': known,
        'pilot_database_counts': dict(Counter(identities[name]['selected_database'] for name in selected)),
        'product_source_hashes': source_hashes,
        'remaining_requirements': ['Official controlled GT/testcases', 'Reachable PostgreSQL with official databases',
                                   'Official services and source-isolated old/new smoke before paid dispatch'],
        'fresh_bird_accuracy': None}
    save(OUTPUT / 'report.json', report)
    print(json.dumps({key: value for key, value in report.items()
                      if key not in {'remote_resource_audit', 'product_source_hashes', 'pilot_database_counts'}}))


if __name__ == '__main__':
    run()
