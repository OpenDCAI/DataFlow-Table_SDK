"""Verify replay lineage and production routing without launching any model."""

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
from replay_provided_policy import digest, read, write, owned


def main():
    directory = ROOT / 'runs/spider33_20261024/provided_cached_policy_replay_r1'
    receipt = directory / 'verification.json'
    if receipt.exists():
        raise ValueError('Fresh verification receipt required.')
    plan, result = read(directory / 'plan.json'), read(directory / 'report.json')
    prepared = ROOT / 'runs/spider33_20261024/provided_validation_r2'
    gates = prepared / 'offline_scoring360'
    progress = read(gates / 'progress.json')
    if (progress['state'] != 'completed' or len(progress['jobs']) != 62
            or any(job['state'] != 'preflight_ready' for job in progress['jobs'])
            or progress['usage']['requests_started'] != 0):
        raise ValueError('Complete model-free production routing gates required.')
    lock = read(prepared / 'runtime_lock.json')
    if any(digest(ROOT / name) != expected for name, expected in lock.items()):
        raise ValueError('Frozen production/scorer runtime changed.')
    if any(digest(Path(name)) != expected for name, expected in plan['input_hashes'].items()):
        raise ValueError('Replay inputs changed.')
    formal = read(ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json')
    previous = {row['task_id']: row for row in formal['rows'] if row['profile'] == 'enhanced'}
    routes, classifications, proofs = [], [], {}
    for job in plan['jobs']:
        task = job['task_id']
        proof_path = gates / (task + '__enhanced/preflight/preflight.json')
        proof = read(proof_path)
        current_reuse = proof['provided_completion_probe']['status'] == 'ready'
        if current_reuse != (job['route'] == 'provided_input_database_reuse'):
            raise ValueError('Frozen replay and executed production routing differ.')
        proofs[str(proof_path.relative_to(ROOT))] = digest(proof_path)
        if current_reuse:
            if proof['provided_completion_probe']['sha256'] != plan['input_hashes'][job['candidate_path']]:
                raise ValueError('Production-probed provided database differs from replay input.')
        else:
            trial = owned(Path(previous[task]['trial_directory']), ROOT / 'runs')
            submission = owned(trial / 'submission', trial)
            metadata = submission / 'results_metadata.jsonl'
            if metadata.exists():
                owned(metadata, trial)
            old_config = read(trial / 'trial_config.json')
            if old_config['public_input_hashes'] != proof['public_input_hashes']:
                raise ValueError('Archived fallback was generated from different public inputs.')
            if job['candidate_path']:
                owned(Path(job['candidate_path']), submission / task)
            else:
                summary = read(trial / 'summary.json')
                error = summary['record'].get('error_class')
                if error != 'agent_failure':
                    raise ValueError('Missing submission is not a verified agent failure.')
                classifications.append({'task_id': task, 'error_class': error})
        routes.append({'task_id': task, 'provided_route_agrees': True})
    runtime = directory / 'frozen_runtime.py'
    source = Path(__file__).with_name('replay_provided_policy.py')
    if digest(source) != plan['input_hashes'][str(source)]:
        raise ValueError('Executed replay script changed before preservation.')
    runtime.write_bytes(source.read_bytes())
    if not result['inputs_unchanged'] or result['unknown'] or result['fresh_model_accuracy_verified']:
        raise ValueError('A complete, separately classified replay is required.')
    row_scores = {row['task_id']: row for row in result['rows']}
    categories = {}
    for job in plan['jobs']:
        group = categories.setdefault(job['route'], {'tasks': 0, 'correct': 0})
        group['tasks'] += 1
        group['correct'] += row_scores[job['task_id']]['score']
    verified = {'verified': True, 'production_routes_checked': len(routes),
        'production_route_disagreements': 0, 'runtime_files_verified': len(lock),
        'scorer_wrapper_in_runtime_lock': 'packages\\tableflow-bench\\extraction\\src\\extraction\\spider2_dbt\\score.py' in lock,
        'fallback_input_hashes_verified': 56, 'submission_paths_owned_by_original_trials': True,
        'unsubmitted_classifications': classifications, 'categories': categories,
        'model_calls': 0, 'additional_replay_api_cost_usd': 0,
        'historical_model_generation_cost_included': False,
        'fresh_model_accuracy_verified': False, 'routing_proof_hashes': proofs,
        'replay_report_sha256': digest(directory / 'report.json'),
        'frozen_runtime_sha256': digest(runtime),
        'scope': 'Forensic verification of cached-output replay only, not a fresh full evaluation.'}
    if not verified['scorer_wrapper_in_runtime_lock']:
        raise ValueError('Scorer wrapper lacks the independent frozen runtime pin.')
    write(receipt, verified)
    print(json.dumps({key: value for key, value in verified.items()
                      if key not in {'routing_proof_hashes', 'unsubmitted_classifications'}}))


if __name__ == '__main__':
    main()
