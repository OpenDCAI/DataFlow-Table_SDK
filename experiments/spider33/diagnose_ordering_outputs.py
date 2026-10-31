"""Bounded posthoc diagnostics; reference data never becomes generation input."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

import prepare_worklist_validation as prep
import profile_fresh_failures as profile
import report_ordering_progress_audited as audit

OUTPUT = prep.ROOT / 'runs/spider33_20261026/ordering_wrong_diagnostics_r1'


def run_one(task):
    report = audit.collect()
    job = next(row for row in report['jobs'] if row['task_id'] == task)
    if not job['valid_outcome'] or not job.get('submitted') or job.get('score'):
        raise ValueError('Only valid submitted wrong answers may be diagnosed.')
    segment = Path(job['segment'])
    # Reuse the established read-only per-table official-comparison diagnostic.
    profile.SOURCE = segment / 'diagnostic_source_identity.json'
    result = profile.profile({'task_id': task, 'success': 0,
        'trial_directory': str(segment / 'paid_controller' / job['id'] / 'trial'),
        'submission_count': job['submitted'], 'error_class': job.get('error_class')})
    result.update(summary_sha256=job['summary_sha256'], official_score_changed=False,
                  generation_inputs_changed=False)
    prep.write(OUTPUT / (task + '.json'), result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main(tasks):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for task in tasks:
        path = OUTPUT / (task + '.json')
        if path.exists():
            raise ValueError('Do not overwrite a closed diagnostic: ' + task)
        try:
            child = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--worker', task],
                cwd=prep.ROOT, capture_output=True, text=True, encoding='utf-8', timeout=90)
            if child.returncode:
                raise RuntimeError(child.stderr[-1500:])
            print(child.stdout, flush=True)
        except Exception as error:
            prep.write(OUTPUT / (task + '.json'), {'task_id': task,
                'classification': 'diagnostic_unverified', 'error': str(error), 'model_calls': 0})
            print(json.dumps({'task_id': task, 'error_type': type(error).__name__}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker')
    parser.add_argument('--tasks', nargs='+', default=['analytics_engineering001', 'asset001'])
    args = parser.parse_args()
    if args.worker:
        run_one(args.worker)
    else:
        main(args.tasks)
