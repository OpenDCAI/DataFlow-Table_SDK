"""Fresh old/new adaptive-policy pairs with frozen sources and a shared spend ceiling."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time
from types import SimpleNamespace

import run_upgrade_crossbench as common

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'experiments/bird_sql'))
from report_pair import audit_task
from eval_file_io import write_json_atomic

read, write = common.read, write_json_atomic
VARIANTS = ('control', 'candidate')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare(output, control_source=None):
    output.mkdir(parents=True, exist_ok=False)
    previous = ROOT / 'runs/upgrade_crossbench_20261029_r6'
    baseline = control_source.resolve() if control_source else previous / 'source'
    bird = read(ROOT / 'runs/upgrade_bird_sql_20261029_r1/manifest.json')
    if not (previous / 'closed.json').exists() or not read(ROOT / 'runs/upgrade_bird_sql_20261029_r1/closed.json')['complete']:
        raise ValueError('Prior paid controllers must be closed; do not duplicate their work.')
    jobs = []
    for variant in VARIANTS:
        folder = output / (variant + '_r1')
        manifest = common.prepare(folder)
        if variant == 'control':
            before = {path.relative_to(baseline) for path in baseline.rglob('*.py')}
            after = {path.relative_to(folder / 'source') for path in (folder / 'source').rglob('*.py')}
            if before != after:
                raise ValueError('Source inventory differs; explicitly define new-file handling before comparison.')
            shutil.copytree(baseline, folder / 'source', dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        selected = [job for job in manifest['jobs'] if job['arm'] == 'adaptive_evidence'
                    and (job['kind'] == 'light' or job['task'] in ('airport001', 'f1001'))]
        selected += [{'kind': 'bird', 'task': str(identity), 'arm': 'adaptive_evidence',
                      'id': 'bird__' + str(identity) + '__adaptive_evidence'} for identity in bird['question_ids']]
        manifest.update(jobs=selected, variant=variant, comparison='Old versus upgraded adaptive_evidence, same profile and budgets.',
            spider_tasks=['airport001', 'f1001'], bird_state='BIRD-SQL, never BIRD-Interact', bird_data_root=bird['data_root'])
        manifest['source_sha256'] = {path.relative_to(folder).as_posix(): digest(path)
            for directory in (folder / 'source', folder / 'harness', folder / 'runtime') for path in directory.rglob('*.py')}
        write(folder / 'manifest.json', manifest)
        jobs.extend({**job, 'variant': variant} for job in selected)
    # Pair outcomes on a fixed cohort; never select tasks by whether the new code passes.
    jobs.sort(key=lambda job: (('light', 'bird', 'spider').index(job['kind']), job['task'], job['variant']))
    plan = {'jobs': jobs, 'maximum_workers': 4, 'maximum_workers_per_kind': 2,
        'actual_request_cap_per_job': 20, 'automatic_retry': False, 'model': common.MODEL,
        'same_policy_mode_both_variants': 'adaptive_evidence',
        'shared_observed_stop_usd': 5, 'shared_initial_quota_path': str(ROOT / 'runs/upgrade_crossbench_20261029_r2/initial_quota.json'),
        'prior_valid_answers_reused': False, 'public_inputs_only': True,
        'data_quality_notes': 'Existing BIRD1023 public-evidence conflict and lightweight mountain-photo question/gold discrepancy remain scored unchanged; never injected into generation.',
        'bird_worker_sha256': digest(ROOT / 'experiments/bird_sql/worker.py'),
        'controller_sha256': digest(Path(__file__)), 'control_source_origin': str(baseline),
        'controlled_probe_root': str(output / 'pilot')}
    shutil.copy2(__file__, output / 'controller_snapshot.py')
    write(output / 'manifest.json', plan)
    return plan


def paths(output, job):
    variant = Path(job['result_root']) if job.get('result_root') else output / (job['variant'] + '_r1')
    folder = variant / 'jobs' / job['id']
    return variant, folder


def reuse_fixed_control(output, previous):
    """Import every finished control outcome, including failures, without selecting answers."""
    if read(output / 'progress.json')['state'] != 'prepared' or (output / 'finished.json').exists():
        raise ValueError('Import only into a fresh, prepared experiment.')
    old, plan = read(previous / 'manifest.json'), read(output / 'manifest.json')
    if read(previous / 'progress.json')['state'] not in ('stopped', 'completed'):
        raise ValueError('The source controller must be closed.')
    fields = ('model', 'actual_request_cap_per_job', 'same_policy_mode_both_variants',
              'light_comparison_mode', 'shared_initial_seed_root', 'shared_initial_worker_sha256', 'bird_worker_sha256')
    if any(old.get(key) != plan.get(key) for key in fields):
        raise ValueError('Control comparison protocols differ.')
    before = read(previous / 'control_r1/manifest.json')
    after = read(output / 'control_r1/manifest.json')
    if (before['source_sha256'] != after['source_sha256'] or before['jobs'] != after['jobs']
            or before['light_data_sha256'] != after['light_data_sha256']):
        raise ValueError('Fixed control source, runtime, harness or cohort differs.')
    for name, expected in before['source_sha256'].items():
        if digest(previous / 'control_r1' / name) != expected:
            raise ValueError('Imported control snapshot changed.')
    records = [row for row in read(previous / 'finished.json') if row['variant'] == 'control']
    ids = [row['id'] for row in records]
    if len(ids) != len(set(ids)) or not set(ids) <= {job['id'] for job in before['jobs']}:
        raise ValueError('Imported outcomes are duplicated or outside the fixed cohort.')
    for row in records:
        row['result_root'] = str(previous / 'control_r1')
        row['reused_fixed_control'] = True
    for job in plan['jobs']:
        if job['variant'] == 'control' and job['id'] in ids:
            job['result_root'] = str(previous / 'control_r1')
    write(output / 'fixed_control_reuse.json', {'source': str(previous), 'count': len(records),
        'finished_sha256': digest(previous / 'finished.json'),
        'control_manifest_sha256': digest(previous / 'control_r1/manifest.json'),
        'selection': 'All finished control records, including invalid and wrong outcomes; no retries or best-of.',
        'new_model_calls': 0})
    plan['fixed_control_reuse'] = str(previous)
    write(output / 'manifest.json', plan)
    write(output / 'finished.json', records)


def launch(output, job, phase, plan):
    variant, folder = paths(output, job)
    if digest(Path(__file__)) != plan['controller_sha256']:
        raise ValueError('Controller changed after freeze.')
    if job['kind'] == 'light' and plan.get('light_comparison_mode') == 'shared_initial_response_repair_ablation':
        worker = ROOT / 'experiments/shared_initial_light_worker.py'
        if digest(worker) != plan['shared_initial_worker_sha256']:
            raise ValueError('Shared-response worker changed after freeze.')
        args = [sys.executable, str(worker), '--output', str(variant), '--job', job['id'],
                '--seed-root', plan['shared_initial_seed_root'], '--phase', phase]
    elif job['kind'] == 'bird':
        worker = ROOT / 'experiments/bird_sql/worker.py'
        if digest(worker) != plan['bird_worker_sha256']:
            raise ValueError('BIRD worker changed after freeze.')
        manifest = read(variant / 'manifest.json')
        for name, expected in manifest['source_sha256'].items():
            if digest(variant / name) != expected:
                raise ValueError('Frozen source or harness changed.')
        args = [sys.executable, str(worker), '--data-root', manifest['bird_data_root'],
                '--source', str(variant / 'source'), '--output', str(folder / job.get('paid_directory', phase) if phase == 'paid' else folder / phase),
                '--question-id', job['task'], '--repair-policy-mode', 'adaptive_evidence']
        if phase == 'preflight':
            args.append('--offline')
    else:
        args = [sys.executable, str(ROOT / 'experiments/run_upgrade_crossbench.py'), 'worker',
                '--output', str(variant), '--job', job['id'], '--phase', phase]
    folder.mkdir(parents=True, exist_ok=True)
    log = (folder / (phase + '.log')).open('wb')
    process = subprocess.Popen(args, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    return {'job': job, 'phase': phase, 'process': process, 'log': log, 'started': time.monotonic()}


def collect(output, item):
    job = item['job']
    _, folder = paths(output, job)
    if item['phase'] == 'preflight':
        proof = folder / 'preflight' / ('record.json' if job['kind'] == 'bird' else 'preflight.json')
        ready = read(proof).get('ready' if job['kind'] == 'bird' else 'ready_for_model') if proof.exists() else False
        if item['process'].returncode == 0 and ready:
            return None
        return {**job, 'valid': False, 'correct': False, 'failure': 'offline_preflight_failed'}
    if job['kind'] == 'bird':
        paid = folder / job.get('paid_directory', 'paid')
        record_file = paid / 'record.json'
        record = read(record_file) if record_file.exists() else None
        audit = audit_task(paid)
        valid = (item['process'].returncode in (0, None) and record is not None and record['score']['ex'] is not None
                 and audit['starts'] == audit['terminals'] and 0 < audit['starts'] <= 20
                 and not any(audit[name] for name in ('unknown_usage', 'http_errors', 'unmatched_start_ids',
                    'unmatched_terminal_ids', 'duplicate_ids', 'missing_ids', 'malformed')))
        return {**job, 'valid': bool(valid), 'correct': bool(record and record['score']['ex'] == 1),
                'returned_table_match': record.get('returned_table_match') if record else None,
                'seconds': record.get('seconds') if record else None, 'record': record, 'audit': audit,
                'process_exit_unobserved': item['process'].returncode is None}
    path = folder / 'outcome.json'
    return {**read(path), 'variant': job['variant']} if path.exists() else {
        **job, 'valid': False, 'correct': False, 'failure': 'worker_failed', 'returncode': item['process'].returncode}


def report(output, finished):
    result = {}
    for kind in ('light', 'bird', 'spider'):
        arms = {variant: {row['task']: row for row in finished if row['variant'] == variant
                         and row['kind'] == kind and row['valid']} for variant in VARIANTS}
        common_tasks = sorted(set(arms['control']) & set(arms['candidate']))
        result[kind] = {'common_valid_pairs': len(common_tasks), 'common_task_ids': common_tasks,
            'variants': {variant: {'valid': len(records), 'common_correct': sum(records[task]['correct'] for task in common_tasks),
                'common_mean_seconds': statistics.mean(records[task]['seconds'] for task in common_tasks) if common_tasks and kind != 'spider' else None,
                'common_returned_table_correct': sum(records[task].get('returned_table_match') == 1 for task in common_tasks) if kind == 'bird' else None}
                for variant, records in arms.items()}}
    write(output / 'readout.json', result)
    return result


def recovery(output):
    if (output / 'recovery01_manifest.json').exists():
        raise ValueError('A recovery was already launched; inspect its state before another continuation.')
    old_closed = read(output / 'closed.json')
    if old_closed['complete']:
        raise ValueError('A complete experiment must not be resumed.')
    shutil.copy2(output / 'closed.json', output / 'interrupted_controller_closed.json')
    plan = read(output / 'manifest.json')
    plan['controller_sha256'] = digest(Path(__file__))
    shutil.copy2(__file__, output / 'recovery01_controller_snapshot.py')
    shutil.copy2(ROOT / 'experiments/eval_file_io.py', output / 'recovery01_file_io_snapshot.py')
    finished = read(output / 'finished.json')
    seen = {(row['variant'], row['id']) for row in finished}
    pending = []
    for job in plan['jobs']:
        if (job['variant'], job['id']) in seen:
            continue
        _, folder = paths(output, job)
        paid = folder / 'paid' if job['kind'] != 'light' else folder
        started = any(file.stat().st_size for file in (paid / 'attempt-starts').glob('*.jsonl'))
        if started:
            row = collect(output, {'job': job, 'phase': 'paid', 'process': SimpleNamespace(returncode=None)})
            row['reconciled_after_controller_interruption'] = True
            finished.append(row)
            continue
        next_job = dict(job)
        proof = folder / 'preflight' / ('record.json' if job['kind'] == 'bird' else 'preflight.json')
        if proof.exists() and read(proof).get('ready' if job['kind'] == 'bird' else 'ready_for_model'):
            next_job['next_phase'] = 'paid'
        if job['kind'] == 'bird' and paid.exists():
            # Preserve the old stop marker; use a fresh destination ONLY when
            # the write-ahead journal proves no model attempt ever started.
            next_job['paid_directory'] = 'paid_resume01'
        if job['kind'] == 'light' and (folder / 'stop-requested').exists():
            raise ValueError('Unstarted light job has a stop marker; explicit recovery layout needed.')
        pending.append(next_job)
    write(output / 'recovery01_manifest.json', {'controller_sha256': plan['controller_sha256'],
        'pending_jobs': pending, 'already_started_not_retried': True,
        'reconciled_outcomes': len(finished), 'paid_source_snapshots_unchanged': True})
    write(output / 'finished.json', finished)
    report(output, finished)
    return plan, pending, finished


def controller(output, resume=False, control_source=None, prepared=False):
    if resume:
        plan, pending, finished = recovery(output)
    elif prepared:
        plan = read(output / 'manifest.json')
        if read(output / 'progress.json')['state'] != 'prepared':
            raise ValueError('Only a fresh prepared main queue may start here.')
        finished = []
        if (output / 'finished.json').exists():
            receipt = read(output / 'fixed_control_reuse.json')
            origin = Path(receipt['source'])
            if (digest(origin / 'finished.json') != receipt['finished_sha256']
                    or digest(origin / 'control_r1/manifest.json') != receipt['control_manifest_sha256']):
                raise ValueError('Reused control provenance changed.')
            finished = read(output / 'finished.json')
            if len(finished) != receipt['count'] or any(not row.get('reused_fixed_control') for row in finished):
                raise ValueError('Only declared fixed control records may already exist.')
        seen = {(row['variant'], row['id']) for row in finished}
        pending = [job for job in plan['jobs'] if (job['variant'], job['id']) not in seen]
    else:
        plan = prepare(output, control_source)
        pending, finished = list(plan['jobs']), []
    common.credentials()
    quota = common.load('repair_gap_quota', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
    initial = read(Path(plan['shared_initial_quota_path']))
    active = []
    latest, iteration_start, checked, interval, failures, paused, stopped = None, None, 0, 120, 0, True, None
    if prepared and (output / 'last_quota.json').exists():
        saved = read(output / 'last_quota.json')
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(saved['checked_utc'])).total_seconds()
        if 0 <= age < 120:
            latest, iteration_start, checked, paused = saved['quota'], read(output / 'iteration_initial_quota.json'), time.monotonic() - age, False
    try:
        while pending or active:
            if time.monotonic() - checked >= interval:
                try:
                    latest = quota.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
                    if iteration_start is None:
                        saved = output / 'iteration_initial_quota.json'
                        iteration_start = read(saved) if saved.exists() else latest
                        if not saved.exists():
                            write(saved, latest)
                    paused, failures, interval = False, 0, 120
                    write(output / 'last_quota.json', {'quota': latest, 'checked_utc': datetime.now(timezone.utc).isoformat()})
                except Exception as error:
                    response = getattr(error, 'response', None)
                    paused, failures = True, failures + 1
                    try:
                        interval = max(120, int(response.headers.get('retry-after', '120'))) if response is not None else 120
                    except ValueError:
                        interval = 120
                    write(output / 'quota_error.json', {'http_status': getattr(response, 'status_code', None),
                        'retry_after_seconds': interval, 'failures': failures, 'in_flight_cancelled': False})
                    if failures >= 3:
                        stopped = 'quota_unverified'
                checked = time.monotonic()
            shared_delta = (initial['total_available'] - latest['total_available']) / 500000 if latest else None
            if shared_delta is not None and shared_delta >= 5:
                stopped = 'shared_observed_usd5_stop'
            if latest and latest['total_available'] < 25000000:
                stopped = 'account_reserve'
            if (output / 'stop-requested').exists():
                stopped = 'external_stop'
            if stopped:
                pending.clear()
                if stopped in ('shared_observed_usd5_stop', 'account_reserve', 'external_stop'):
                    for item in active:
                        _, folder = paths(output, item['job'])
                        write((folder if item['job']['kind'] == 'light' else folder / item['job'].get('paid_directory', 'paid')) / 'stop-requested', {'reason': stopped})
            while pending and not paused and not stopped and len(active) < 4:
                job = next((job for job in pending if sum(item['job']['kind'] == job['kind'] for item in active) < 2), None)
                if job is None:
                    break
                pending.remove(job)
                phase = job.pop('next_phase', 'preflight')
                active.append(launch(output, job, phase, plan))
            for item in list(active):
                process = item['process']
                if process.poll() is None and time.monotonic() - item['started'] > 1800:
                    subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
                if process.poll() is None:
                    continue
                active.remove(item)
                item['log'].close()
                row = collect(output, item)
                if row is None:
                    pending.insert(0, {**item['job'], 'next_phase': 'paid'})
                    continue
                finished.append(row)
                write(output / 'finished.json', finished)
                report(output, finished)
                print(json.dumps({key: row[key] for key in ('kind', 'task', 'variant', 'valid', 'correct')}), flush=True)
                if not row['valid']:
                    stopped = 'infrastructure_or_accounting_failure'
            write(output / 'progress.json', {'state': 'stopping' if stopped else 'quota_paused' if paused else 'running',
                'completed': len(finished), 'planned': len(plan['jobs']), 'stop_reason': stopped,
                'active': [{**item['job'], 'phase': item['phase'], 'pid': item['process'].pid} for item in active],
                'observed_shared_delta_usd': shared_delta,
                'observed_iteration_delta_usd': (iteration_start['total_available'] - latest['total_available']) / 500000 if iteration_start and latest else None,
                'updated_utc': datetime.now(timezone.utc).isoformat()})
            time.sleep(1)
    finally:
        for item in active:
            _, folder = paths(output, item['job'])
            write((folder if item['job']['kind'] == 'light' else folder / item['job'].get('paid_directory', 'paid')) / 'stop-requested', {'reason': 'controller_interrupted'})
        write(output / 'closed.json', {'complete': len(finished) == len(plan['jobs']), 'stop_reason': stopped,
            'finished': finished, 'last_quota': latest, 'quota_age_seconds': time.monotonic() - checked})
        write(output / 'progress.json', {'state': 'completed' if len(finished) == len(plan['jobs']) and not stopped else 'stopped',
            'completed': len(finished), 'planned': len(plan['jobs']), 'active': [], 'stop_reason': stopped,
            'updated_utc': datetime.now(timezone.utc).isoformat()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report-only', action='store_true')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--control-source', type=Path)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--start-prepared', action='store_true')
    parser.add_argument('--shared-initial-seed-root', type=Path)
    parser.add_argument('--reuse-fixed-control-from', type=Path)
    args = parser.parse_args()
    if args.shared_initial_seed_root:
        output = args.output.resolve()
        if read(output / 'progress.json')['state'] != 'prepared' or any(
                path for name in VARIANTS for path in (output / (name + '_r1')).rglob('attempt-starts')):
            raise ValueError('Shared-response protocol must be set before any main task starts.')
        shutil.copy2(output / 'manifest.json', output / 'manifest_before_shared_response_protocol.json')
        plan = read(output / 'manifest.json')
        plan.update(controller_sha256=digest(Path(__file__)), light_comparison_mode='shared_initial_response_repair_ablation',
            shared_initial_seed_root=str(args.shared_initial_seed_root.resolve()),
            shared_initial_worker_sha256=digest(ROOT / 'experiments/shared_initial_light_worker.py'))
        write(output / 'manifest.json', plan)
        shutil.copy2(__file__, output / 'shared_response_controller_snapshot.py')
        shutil.copy2(ROOT / 'experiments/shared_initial_light_worker.py', output / 'shared_initial_worker_snapshot.py')
    if args.reuse_fixed_control_from:
        reuse_fixed_control(args.output.resolve(), args.reuse_fixed_control_from.resolve())
    elif args.prepare_only:
        output = args.output.resolve()
        plan = prepare(output, args.control_source)
        common.credentials()
        quota = common.load('role_evidence_prepare_quota', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
        current = quota.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
        write(output / 'iteration_initial_quota.json', current)
        write(output / 'last_quota.json', {'quota': current, 'checked_utc': datetime.now(timezone.utc).isoformat()})
        write(output / 'progress.json', {'state': 'prepared', 'planned': len(plan['jobs']), 'main_model_calls': 0})
        print(json.dumps({'prepared': len(plan['jobs']), 'model_calls': 0, 'available_usd': current['total_available'] / 500000}))
    elif args.report_only:
        print(json.dumps(report(args.output.resolve(), read(args.output / 'finished.json'))))
    else:
        controller(args.output.resolve(), args.resume, args.control_source, args.start_prepared)
