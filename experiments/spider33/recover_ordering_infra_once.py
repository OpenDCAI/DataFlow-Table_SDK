"""One declared infra-only pass after the closed fixed62 scan; no valid retries."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import time
import zipfile

import launch_worklist_validation as launch
import prepare_worklist_validation as prep
import report_ordering_progress_audited as audit
import resume_ordering_unstarted as recovery
from resume_worklist_unstarted import active_original_processes

ROOT = prep.ROOT
MAIN = ROOT / 'runs/spider33_20261026/ordering_fixed62_r3_unstarted_r2'
PAIR = ROOT / 'runs/spider33_20261027/f1001_metric_index_pair_r1'
OUTPUT = ROOT / 'runs/spider33_20261027/ordering_fixed62_infra_once_r1'


def eligible(row):
    if row['valid_outcome']:
        return False
    if row.get('scorer_error'):
        return False
    if row['audit_reason'] in {'infra_or_scorer_error', 'explicit_local_resource_or_dependency_failure'}:
        return True
    return row['state'] in {'running', 'worker_error'} and row['audit_reason'] == 'not_completed'


def merged_report(base, current, output=OUTPUT):
    rows = {row['id']: dict(row) for row in base['jobs']}
    selected = prep.read(output / 'jobs.json')
    identities = {r['task_id'] + '__' + r['profile'] for r in selected}
    if {r['id'] for r in current['jobs']} != identities or len(rows) != 62:
        raise ValueError('The fixed62 set or infra-only selection changed.')
    for job in current['jobs']:
        previous = rows[job['id']]
        if not eligible(previous):
            raise ValueError('Never replace an existing valid outcome, including a wrong answer.')
        audited = audit.audit_job(job, output)
        audited['prior_unscored_attempt'] = {'segment': previous['segment'], 'state': previous['state'],
                                            'audit_reason': previous['audit_reason']}
        rows[job['id']] = audited
    valid = [r for r in rows.values() if r['valid_outcome']]
    mechanisms = {}
    for row in valid:
        bucket = mechanisms.setdefault(row.get('delivery_mechanism', 'unknown'), {'valid_tasks': 0, 'correct': 0})
        bucket['valid_tasks'] += 1
        bucket['correct'] += row.get('score', 0)
    baseline = prep.read(ROOT / 'runs/spider33_20261026/worklist_closed_audited_r1.json')
    old = {r['task_id']: r for r in baseline['jobs'] if r['state'] == 'completed'
           and r.get('error_class') != 'infra_failure' and not r.get('scorer_error')}
    paired = [r for r in valid if r['task_id'] in old]
    return {'checked_utc': recovery.now(), 'fixed_denominator': 62, 'valid_outcomes': len(valid),
        'official_correct': sum(r.get('score', 0) for r in valid),
        'submitted_valid': sum(r.get('submitted', 0) for r in valid),
        'pending_or_unscored': 62 - len(valid), 'recovery_state': current['state'],
        'recovery_workers': current['workers_active'],
        'common_valid': len(paired), 'baseline_common_correct': sum(old[r['task_id']].get('score', 0) for r in paired),
        'current_common_correct': sum(r.get('score', 0) for r in paired),
        'mechanism_breakdown': mechanisms, 'jobs': list(rows.values()),
        'historical_answers_merged': False, 'valid_wrong_answers_retried': False,
        'scope': 'One same-source infrastructure recovery attempt, not best-of answer selection.'}


def check_closed():
    for segment in (recovery.ORIGINAL, recovery.OUTPUT, MAIN):
        if active_original_processes(segment):
            raise ValueError('A main evaluation process is still live.')
    if prep.read(MAIN / 'exit.json')['returncode'] != 0:
        raise ValueError('The main scan did not close normally.')
    # Both paired task workers finished normally. Its parent only failed on a
    # read-only closing quota GET; this is not a model error or another retry.
    report = prep.read(PAIR / 'paid_execution/report.json')
    accounting = prep.read(PAIR / 'terminal_accounting_audit.json')
    if (not report.get('finished_utc') or not report.get('runtime_unchanged')
            or len(report['jobs']) != 2 or any(r['state'] != 'completed' for r in report['jobs'])
            or not accounting['all_started_have_terminal_receipts']
            or any(r['http_errors'] or r['unknown_usage'] for r in accounting['arms'])):
        raise ValueError('The last real requests do not demonstrate a closed known-usage transport window.')


def prepare():
    if OUTPUT.exists():
        raise ValueError('One fresh finite recovery directory required.')
    check_closed()
    base = audit.collect()
    if base['not_started'] or base['running']:
        raise ValueError('Finish the initial full scan first.')
    selected = [row for row in base['jobs'] if eligible(row)]
    if not selected or base['usage']['requests_started'] + 20 * len(selected) > 1240:
        raise ValueError('No infra work or the original aggregate request ceiling would be exceeded.')
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples'
    for row in selected:
        proof = prep.read(Path(row['segment']) / 'paid_controller' / row['id'] / 'preflight/preflight.json')
        for relative, expected in proof['public_input_hashes'].items():
            file = (public / row['task_id'] / relative).resolve()
            if not file.is_relative_to((public / row['task_id']).resolve()) or prep.digest(file) != expected:
                raise ValueError('Original public input changed: ' + row['task_id'] + '/' + relative)
    queue = launch.load('infra_once_queue_lock', prep.SCRIPTS / 'run_spider2_module_paired.py')
    runtime = prep.read(MAIN / 'runtime_lock.json')
    if queue.runtime_lock_errors(ROOT, runtime):
        raise ValueError('The original frozen candidate changed.')
    prep.write(OUTPUT / 'jobs.json', [{'task_id': r['task_id'], 'profile': 'enhanced'} for r in selected])
    prep.write(OUTPUT / 'base_cohort.json', base)
    prep.write(OUTPUT / 'runtime_lock.json', runtime)
    with zipfile.ZipFile(OUTPUT / 'recovery_supervisor.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        archive.write(Path(__file__), str(Path(__file__).relative_to(ROOT)))
        archive.write(Path(audit.__file__), str(Path(audit.__file__).relative_to(ROOT)))
    argv = list(prep.read(recovery.ORIGINAL / 'paid_launch.json')['argv_without_credentials'])
    for flag, value in (('--output', str(OUTPUT / 'paid_controller')), ('--job-selection-json', str(OUTPUT / 'jobs.json')),
                        ('--runtime-lock-json', str(OUTPUT / 'runtime_lock.json')), ('--workers', '2'),
                        ('--minimum-remaining-quota', '25000000'), ('--maximum-spend-quota', '2500000')):
        argv[argv.index(flag) + 1] = value
    prep.write(OUTPUT / 'plan.json', {'created_utc': recovery.now(), 'selected_tasks': [r['task_id'] for r in selected],
        'maximum_new_requests': 20 * len(selected), 'maximum_observed_recovery_spend_usd': 5,
        'original_scan_spend_usd': base['account']['observed_account_movement_usd'],
        'spending_window': 'Separate finite infra-recovery window under standing goal permission; not a reset of the original USD20 scan.',
        'automatic_retries_within_pass': False, 'automatic_expansion': False,
        'valid_wrong_answers_retried': False, 'metric_index_enabled': False,
        'cpu_retry_prototype_enabled': False, 'model_request_limit_per_attempt': 20,
        'script_sha256': prep.digest(Path(__file__)), 'jobs_sha256': prep.digest(OUTPUT / 'jobs.json'),
        'base_cohort_sha256': prep.digest(OUTPUT / 'base_cohort.json'),
        'runtime_lock_sha256': prep.digest(OUTPUT / 'runtime_lock.json'), 'argv_without_credentials': argv})
    print(json.dumps({'selected_infra_tasks': len(selected), 'new_model_calls': 0, 'maximum_recovery_spend_usd': 5}), flush=True)


def run():
    check_closed()
    plan = prep.read(OUTPUT / 'plan.json')
    if (OUTPUT / 'launch.json').exists():
        raise ValueError('One recovery pass only, never automatic restart.')
    for file, key in (('jobs.json', 'jobs_sha256'), ('base_cohort.json', 'base_cohort_sha256'),
                      ('runtime_lock.json', 'runtime_lock_sha256')):
        if prep.digest(OUTPUT / file) != plan[key]:
            raise ValueError('Recovery preparation changed.')
    if prep.digest(Path(__file__)) != plan['script_sha256']:
        raise ValueError('Recovery supervisor changed.')
    queue = launch.load('infra_once_runtime', prep.SCRIPTS / 'run_spider2_module_paired.py')
    if queue.runtime_lock_errors(ROOT, prep.read(OUTPUT / 'runtime_lock.json')):
        raise ValueError('Frozen model/harness changed.')
    memory = recovery.memory_status()
    if memory['free_physical'] < 4 * 1024 ** 3 or memory['free_commit'] < 8 * 1024 ** 3:
        raise ValueError('Local memory headroom unavailable.')
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    with (OUTPUT / 'launch.json').open('x', encoding='utf-8') as handle:
        json.dump({'supervisor_pid': os.getpid(), 'started_utc': recovery.now(), 'memory': memory}, handle)
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'}
    base = prep.read(OUTPUT / 'base_cohort.json')
    with (OUTPUT / 'controller.stdout.log').open('w', encoding='utf-8') as log:
        child = subprocess.Popen(plan['argv_without_credentials'], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        prep.write(OUTPUT / 'processes.json', {'supervisor_pid': os.getpid(), 'controller_pid': child.pid})
        next_report = 0
        try:
            while child.poll() is None:
                launch.stop_dispatch_on_observed_budget(OUTPUT)
                if time.monotonic() >= next_report:
                    path = OUTPUT / 'paid_controller/progress.json'
                    if path.is_file():
                        current = prep.read(path)
                        report = merged_report(base, current)
                        report['prior_usage'] = base['usage']
                        report['recovery_usage'] = current['usage']
                        report['cost_scope'] = 'Read stage quota receipts; do not mix the intervening paired diagnostic into recovery cost.'
                        prep.write(OUTPUT / 'combined_report.json', report)
                    memory = recovery.memory_status()
                    if memory['free_physical'] < 1024 ** 3 or memory['free_commit'] < 2 * 1024 ** 3:
                        prep.write(OUTPUT / 'resource_stop.json', memory)
                        queue.terminate_tree(child)
                        break
                    next_report = time.monotonic() + 30
                time.sleep(1)
        finally:
            if child.poll() is None:
                queue.terminate_tree(child)
            prep.write(OUTPUT / 'exit.json', {'finished_utc': recovery.now(), 'returncode': child.poll(),
                                             'automatic_restart': False})
    launch.close_accounting(OUTPUT)
    if (OUTPUT / 'paid_controller/progress.json').is_file():
        current = prep.read(OUTPUT / 'paid_controller/progress.json')
        report = merged_report(base, current)
        report['prior_usage'] = base['usage']
        report['recovery_usage'] = current['usage']
        report['recovery_account'] = prep.read(OUTPUT / 'paid_controller/pilot_accounting.json')
        prep.write(OUTPUT / 'combined_report.json', report)
    return child.returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    raise SystemExit(run() if args.run_models else prepare())
