"""Freeze the fixed cohort and runtime; never launch paid requests."""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
from run_portfolio_selection import read, write, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if (not output.is_relative_to(ROOT / 'runs') or (output / 'preparation.json').exists()
            or not (output / 'frozen_source/tableflow/extraction/extraction_entry.py').is_file()):
        raise SystemExit('Fresh owned validation with its source snapshot required.')
    original = ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'
    rows = [row for row in read(original)['rows'] if row['profile'] == 'enhanced']
    ids = [row['task_id'] for row in rows]
    if len(ids) != 62 or len(set(ids)) != 62:
        raise SystemExit('Keep the fixed62; no exclusions based on performance.')
    jobs = [{'task_id': identity, 'profile': 'enhanced'} for identity in sorted(ids)]
    write(output / 'jobs.json', jobs)
    snapshot = output / 'frozen_source/tableflow'
    source_hashes = {str(file.relative_to(ROOT)): digest(file) for file in sorted(snapshot.rglob('*.py'))}
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    harness = [scripts / name for name in ('run_spider2_module_trial.py', 'run_spider2_module_paired.py',
                                          'run_extraction_baseline.py')]
    harness.extend((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').glob('*.py'))
    harness_hashes = {str(file.relative_to(ROOT)): digest(file) for file in sorted(harness)}
    write(output / 'runtime_lock.json', {**source_hashes, **harness_hashes})
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples'
    inputs, differences = {}, []
    for row in rows:
        trial = Path(row['trial_directory']).resolve()
        if not trial.is_relative_to(ROOT / 'runs'):
            raise ValueError('Archived trial escaped owner.')
        config = read(trial / 'trial_config.json')
        inputs[row['task_id']] = config['public_input_hashes']
        for name, expected in config['public_input_hashes'].items():
            file = (public / row['task_id'] / name).resolve()
            if not file.is_relative_to((public / row['task_id']).resolve()) or not file.is_file() or digest(file) != expected:
                differences.append({'task_id': row['task_id'], 'file': name})
    write(output / 'public_input_lock.json', inputs)
    result = {'task_count': 62, 'model_calls': 0, 'paid_dispatch_authorized_here': False,
        'source_snapshot_files': len(source_hashes), 'harness_snapshot_files': len(harness_hashes),
        'original_cohort_sha256': digest(original), 'input_differences': differences,
        'ready_for_offline_preflight': not differences,
        'proposed_policy': {'workers': 4, 'max_model_steps': 20, 'completion_grace': 0,
            'provided_completion_mode': 'all_missing', 'module_provided_relation_mode': 'initial_snapshot',
            'module_context_mode': 'prefix', 'module_input_mode': 'all', 'automatic_retries': False,
            'separate_provided_input_baseline_from_sql_reasoning': True},
        'budget': 'Await explicit full-cohort authorization; observed USD20 stop-dispatch is not an in-flight hard cap.'}
    write(output / 'preparation.json', result)
    print({key: result[key] for key in ('task_count', 'model_calls', 'ready_for_offline_preflight', 'input_differences')})


if __name__ == '__main__':
    main()
