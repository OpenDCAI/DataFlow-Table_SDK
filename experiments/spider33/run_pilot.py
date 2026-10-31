"""One bounded pilot only. Never retries or expands into a full paid run."""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/spider33_20261022'
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding='utf-8')


def main():
    global OUTPUT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--task-ids', default='movie_recomm001,playbook002,tickit002')
    args = parser.parse_args()
    OUTPUT = args.output.resolve()
    tasks = args.task_ids.split(',')
    if not tasks or len(tasks) > 6 or len(set(tasks)) != len(tasks):
        raise SystemExit('Use one to six distinct pilot tasks; no full-run expansion.')
    if (OUTPUT / 'pilot').exists():
        raise SystemExit('Pilot already exists: no automatic retry or duplicate paid work.')
    source = OUTPUT / 'frozen_source'
    if source.exists():
        raise SystemExit('Source snapshot already exists; inspect previous launch rather than overwrite.')
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    report = json.loads((ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json').read_text(encoding='utf-8'))
    cohort = sorted({row['task_id'] for row in report['rows'] if row['profile'] == 'enhanced'})
    assert len(cohort) == 62
    if set(tasks) - set(cohort):
        raise SystemExit('Pilot tasks must belong to the declared valid cohort.')
    write(OUTPUT / 'experiment_manifest.json', {
        'created_utc': datetime.now(timezone.utc).isoformat(), 'fixed_cohort': cohort,
        'target_correct': 21, 'denominator': 62, 'pilot_tasks': tasks,
        'control': 'enhanced52 flags, candidate mode off',
        'treatment': 'same source and flags, candidate mode adaptive',
        'shared_request_limit': 20, 'grace': 0, 'paid_retries': 0,
        'maximum_pilot_account_quota_delta': 5000000,
        'quota_guard_scope': 'Observed dispatch guard; in-flight jobs finish and may overshoot. Not an exact invoice.',
        'cost_per_quota_unit_usd': 1 / 500000,
        'cost_conversion_basis': 'Previously observed account quota mapping, not verified token prices.',
        'source_hashes': {file.relative_to(source).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
                          for file in sorted(source.rglob('*.py'))},
        'automatic_expansion': False})
    runpy.run_path(str(ROOT / 'config.local.py'))
    command = [sys.executable, str(SCRIPTS / 'run_spider2_module_paired.py'),
        '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'),
        '--output', str(OUTPUT / 'pilot'), '--control-source', str(source), '--enhanced-source', str(source),
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), '--workers', str(min(3, 2 * len(tasks))),
        '--task-ids', ','.join(tasks), '--run-models',
        '--module-quality-preset', 'enhanced', '--module-candidate-mode', 'adaptive',
        '--max-model-steps', '20', '--module-max-output-tokens', '8192',
        '--module-request-timeout-seconds', '180', '--project-request-timeout-seconds', '180',
        '--scorer-timeout-seconds', '600', '--watchdog-seconds', '1800',
        '--minimum-remaining-quota', '25000000', '--maximum-spend-quota', '5000000']
    result = subprocess.run(command, cwd=ROOT, env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1'})
    write(OUTPUT / 'pilot_exit.json', {'returncode': result.returncode,
                                     'finished_utc': datetime.now(timezone.utc).isoformat()})
    snapshot_path = OUTPUT / 'pilot/quota_snapshot.json'
    if snapshot_path.exists():
        snapshot = json.loads(snapshot_path.read_text(encoding='utf-8'))
        spec = importlib.util.spec_from_file_location('candidate_pilot_queue', SCRIPTS / 'run_spider2_module_paired.py')
        queue = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(queue)
        accounting = {'initial': snapshot.get('initial_quota'), 'conversion_quota_per_usd': 500000,
                      'checked_utc': datetime.now(timezone.utc).isoformat(),
                      'scope': 'Account-level observed delta; failed/unknown requests also remain in HTTP ledger.'}
        try:
            accounting['final'] = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
            if accounting['initial']:
                delta = accounting['initial']['total_available'] - accounting['final']['total_available']
                accounting.update(observed_spend_quota=delta, observed_spend_usd=delta / 500000)
        except Exception as exc:
            accounting.update(final_snapshot_error=type(exc).__name__, retry_policy=queue.quota_failure_policy(exc))
        write(OUTPUT / 'pilot_accounting.json', accounting)
    spec = importlib.util.spec_from_file_location('candidate_pilot_report', Path(__file__).with_name('pilot_report.py'))
    reporting = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reporting)
    print(json.dumps({'pilot_complete': reporting.build(OUTPUT)['complete']}))
    return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
