"""Freeze the original BIRD-Interact 300-task source comparison without API calls."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil


ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / 'packages/tableflow-bench/extraction/manifests/bird_interact_lite_exp_a300_seed20260823.json'
CONTROL = ROOT / 'runs/extraction_goal52_20261019/relational_grain_src/tableflow/extraction'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8-sig').splitlines() if line.strip()]


def validate_public(manifest, path):
    tasks = rows(path)
    ids = [row['instance_id'] for row in tasks]
    expected = manifest['task_ids']
    if manifest.get('mode') != 'a-interact' or len(expected) != 300 or len(set(expected)) != 300:
        raise ValueError('The original fixed 300-task a-interact manifest is required.')
    if len(ids) != len(set(ids)) or set(ids) != set(expected):
        raise ValueError('Public data must contain all 300 unique manifest identities.')
    if digest(path) != manifest['dataset_sha256']:
        raise ValueError('Public bytes differ from the original manifest; do not silently relock it.')
    return {row['instance_id']: row for row in tasks}


def validate_scoring(public, path):
    if path is None or not path.is_file():
        return {'ready': False, 'reason': 'missing_official_gt_and_test_cases', 'valid_tasks': 0}
    tasks = rows(path)
    index = {row['instance_id']: row for row in tasks}
    if len(index) != len(tasks) or set(index) != set(public):
        raise ValueError('Scoring data must contain the same 300 unique task identities.')
    missing = []
    for identity, original in public.items():
        row = index[identity]
        for name in ('selected_database', 'amb_user_query'):
            if row.get(name) != original.get(name):
                raise ValueError(f'Scoring data changes public task field: {identity}/{name}')
        if (row.get('follow_up') or {}).get('query') != (original.get('follow_up') or {}).get('query'):
            raise ValueError(f'Scoring data changes public task field: {identity}/follow_up.query')
        custom_tests_required = row.get('category', 'Query') != 'Query'
        follow_up = row.get('follow_up') or {}
        if (not row.get('sol_sql') or 'test_cases' not in row
                or (custom_tests_required and not row.get('test_cases'))
                or (follow_up.get('query') and not follow_up.get('sol_sql'))):
            missing.append(identity)
    return {'ready': not missing, 'reason': 'incomplete_official_gt_and_test_cases' if missing else None,
            'valid_tasks': len(public) - len(missing), 'missing_task_ids': missing,
            'path': str(path.resolve()), 'sha256': digest(path)}


def freeze_source(source, destination):
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    return {path.relative_to(destination).as_posix(): digest(path)
            for path in sorted(destination.rglob('*.py'))}


def prepare(output, public_path, scoring_path=None, arms=('control52', 'current')):
    if output.exists():
        raise ValueError('Use a fresh directory; never overwrite a frozen comparison.')
    manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    public = validate_public(manifest, public_path)
    scoring = validate_scoring(public, scoring_path)
    if not arms or len(set(arms)) != len(arms) or set(arms) - {'control52', 'current'}:
        raise ValueError('Explicit distinct supported source arms required.')
    if 'control52' in arms and not (CONTROL / 'agents/interactive_sql_agent.py').is_file():
        raise ValueError('The prior 52-profile interactive source is missing.')
    output.mkdir(parents=True)
    shutil.copyfile(MANIFEST, output / 'manifest.json')
    shutil.copyfile(public_path, output / 'public_tasks.jsonl')
    hashes = {}
    for arm, source in [('control52', CONTROL), ('current', ROOT / 'src/tableflow/extraction')]:
        if arm not in arms:
            continue
        hashes[arm] = freeze_source(source, output / 'sources' / arm / 'tableflow/extraction')
        freeze_source(ROOT / 'src/tableflow/core', output / 'sources' / arm / 'tableflow/core')
    freeze_source(ROOT / 'packages/tableflow-bench/extraction/src/extraction/bird_interact', output / 'harness/bird_interact')
    changed = [name for name in sorted(set(hashes.get('control52', {})) | set(hashes.get('current', {})))
               if len(arms) == 2 and hashes['control52'].get(name) != hashes['current'].get(name)]
    jobs = [{'task_id': identity, 'arm': arm} for i, identity in enumerate(manifest['task_ids'])
            for arm in (arms if i % 2 == 0 else tuple(reversed(arms)))]
    plan = {
        'benchmark': 'BIRD-INTERACT', 'mode': 'a-interact', 'tasks_per_arm': 300,
        'arms': list(arms), 'jobs': jobs, 'job_count': len(jobs),
        'model': 'claude-sonnet-5', 'workers': 4, 'version': 'one full paired run, not three replicates',
        'public_sha256': digest(public_path), 'historical_manifest_exact_match': True,
        'scoring_data': scoring, 'model_calls_started': 0,
        'state': 'prepared_not_launched',
        'control_origin': str(CONTROL), 'changed_extraction_files': changed,
        'metrics': ['official_P1', 'official_P2', 'average_reward', 'mean_p50_p90_latency',
                    'input_output_cached_tokens', 'all_attempts_and_unknown_usage', 'observed_account_movement'],
        'required_runtime_gates': ['official_gt_and_test_cases', 'all_18_database_contents',
                                   'official_scorer_oracle_check', 'source_isolated_offline_tests',
                                   'journaled_simulator_and_agent_requests', 'current_account_and_budget_check'],
        'historical_answers_merged': False, 'retry_valid_outcomes': False,
        'public_only_agent_inputs': True,
        'note': 'A prepared plan is not a running evaluation. No model calls are made by this script.',
    }
    for name, content in [('plan.json', plan), ('source_hashes.json', hashes)]:
        (output / name).write_text(json.dumps(content, indent=2) + '\n', encoding='utf-8')
    all_hashes = {str(path.relative_to(output).as_posix()): digest(path)
                  for path in sorted(output.rglob('*')) if path.is_file()}
    (output / 'freeze_hashes.json').write_text(json.dumps(all_hashes, indent=2) + '\n', encoding='utf-8')
    return plan


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--public-data', type=Path, default=ROOT / 'external/bird-interact-lite/bird_interact_data.jsonl')
    parser.add_argument('--scoring-data', type=Path)
    args = parser.parse_args()
    result = prepare(args.output.resolve(), args.public_data.resolve(), args.scoring_data)
    print(json.dumps({key: result[key] for key in ('state', 'job_count', 'scoring_data', 'model_calls_started')}))
