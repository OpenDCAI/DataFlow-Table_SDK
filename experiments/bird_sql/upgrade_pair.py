"""Small fresh BIRD-SQL policy comparison; never BIRD-Interact or a historical union."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import statistics
import subprocess
import sys
import time

from worker import load
from report_pair import audit_task
from extraction.bird_sql.data import load_cases, database_paths, sha256
from extraction.bird_sql.score import compare

ROOT = Path(__file__).resolve().parents[2]
ARMS = ('legacy', 'adaptive_evidence')
PRIOR = ROOT / 'runs/upgrade_crossbench_20261029_r6'
INITIAL = ROOT / 'runs/upgrade_crossbench_20261029_r2/initial_quota.json'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str), encoding='utf-8')
    temporary.replace(path)


def fixed_sample(rows):
    """Two tasks per difficulty, six databases; select by public identity, not SQL/results."""
    levels = ('simple', 'moderate', 'challenging')
    selected = []
    for index, name in enumerate(sorted({row['db_id'] for row in rows})[:6]):
        eligible = [row for row in rows if row['db_id'] == name and row['difficulty'] == levels[index % 3]]
        selected.append(min(eligible, key=lambda row: int(row['question_id'])))
    if len(selected) != 6:
        raise ValueError('Six fixed database/difficulty cells required.')
    return selected


def prepare(output, data):
    if output.exists():
        raise ValueError('Fresh experiment directory required; no implicit retry.')
    if not (PRIOR / 'closed.json').is_file():
        raise ValueError('Previous controller must close before taking over its cost window.')
    if shutil.disk_usage(ROOT).free < 8 * 1024**3:
        raise ValueError('Less than 8GiB free; no dispatch.')
    rows = fixed_sample(load_cases(data))
    databases = database_paths(data)
    # Reference SQL is only used here by the scorer, never in generation inputs.
    gates = [{'question_id': row['question_id'], 'score': compare(databases[row['db_id']], row['SQL'], row['SQL'])}
             for row in rows]
    if any(gate['score']['ex'] != 1 for gate in gates):
        raise ValueError('Reference self-match failed; no paid trial permitted.')
    ignore = shutil.ignore_patterns('__pycache__', '*.pyc')
    shutil.copytree(PRIOR / 'source', output / 'source', ignore=ignore)
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    watched = [Path(__file__), Path(__file__).with_name('worker.py'),
               Path(__file__).with_name('report_pair.py'),
               scripts / 'run_extraction_baseline.py', scripts / 'run_spider2_module_trial.py',
               scripts / 'run_spider2_module_paired.py',
               ROOT / 'packages/tableflow-bench/extraction/src/extraction/bird_sql/data.py',
               ROOT / 'packages/tableflow-bench/extraction/src/extraction/bird_sql/score.py']
    jobs = [{'question_id': row['question_id'], 'arm': arm}
            for index, row in enumerate(rows) for arm in (ARMS if index % 2 == 0 else ARMS[::-1])]
    plan = {'benchmark': 'BIRD-SQL dev20240627; NOT BIRD-Interact',
        'data_root': str(data), 'question_ids': [row['question_id'] for row in rows],
        'tasks': [{key: row[key] for key in ('question_id', 'db_id', 'difficulty')} for row in rows],
        'selection': 'First six sorted DB names; simple/moderate/challenging cyclically; lowest public question ID per cell.',
        'jobs': jobs, 'workers': 2, 'tasks_per_arm': 6, 'max_actual_model_calls_per_job': 20,
        'common_native_output_limit': 8192, 'common_evidence_calls': 2, 'common_submissions': 2,
        'model': 'claude-sonnet-5', 'source_origin': str(PRIOR / 'source'),
        'comparison': 'Same current source, hybrid profile and budgets; repair policy off/on only.',
        'observed_shared_window_stop_usd': 5, 'reserve_usd': 50,
        'shared_initial_quota_path': str(INITIAL), 'automatic_retry': False,
        'historical_answers_merged': False, 'reference_sql_exposed_to_generation': False,
        'scoring': 'Existing read-only SQLite EX; exact values/column positions, row set comparison.',
        'dev_sha256': sha256(data / 'dev.json'),
        'database_sha256': {row['db_id']: sha256(databases[row['db_id']]) for row in rows},
        'source_sha256': {str(path.relative_to(output)): sha256(path) for path in (output / 'source').rglob('*.py')},
        'harness_sha256': {str(path.relative_to(ROOT)): sha256(path) for path in watched}}
    write(output / 'manifest.json', plan)
    write(output / 'reference_self_match.json', gates)
    return plan


def verify(plan, output):
    for relative, digest in plan['source_sha256'].items():
        if sha256(output / relative) != digest:
            raise ValueError('Frozen product changed.')
    for relative, digest in plan['harness_sha256'].items():
        if sha256(ROOT / relative) != digest:
            raise ValueError('Harness changed after freeze.')


def command(plan, output, job, phase):
    destination = output / ('preflight' if phase == 'offline' else 'trials') / job['arm'] / str(job['question_id'])
    args = [sys.executable, str(Path(__file__).with_name('worker.py')), '--data-root', plan['data_root'],
            '--source', str(output / 'source'), '--output', str(destination),
            '--question-id', str(job['question_id']), '--repair-policy-mode', job['arm']]
    return args + (['--offline'] if phase == 'offline' else []), destination


def outcome(job, destination, returncode):
    audit = audit_task(destination)
    record = read(destination / 'record.json') if (destination / 'record.json').exists() else None
    bad = (returncode != 0 or not record or record.get('score', {}).get('ex') is None
           or audit['starts'] != audit['terminals'] or not 0 < audit['starts'] <= 20
           or any(audit[key] for key in ('unmatched_start_ids', 'unmatched_terminal_ids', 'duplicate_ids',
                                        'missing_ids', 'unknown_usage', 'http_errors', 'malformed')))
    return {**job, 'valid': not bad, 'correct': bool(record and record['score']['ex'] == 1),
            'returncode': returncode, 'record': record, 'audit': audit}


def summarize(finished):
    grouped = {arm: {row['question_id']: row for row in finished if row['arm'] == arm and row['valid']}
               for arm in ARMS}
    common = sorted(set(grouped[ARMS[0]]) & set(grouped[ARMS[1]]))
    return {'benchmark': 'BIRD-SQL, not BIRD-Interact', 'common_valid_pairs': len(common),
        'common_question_ids': common, 'arms': {arm: {
            'valid': len(records), 'correct': sum(row['correct'] for row in records.values()),
            'common_correct': sum(records[identity]['correct'] for identity in common),
            'common_accuracy': sum(records[identity]['correct'] for identity in common) / len(common) if common else None,
            'common_mean_seconds': statistics.mean(records[identity]['record']['seconds'] for identity in common) if common else None,
            'common_returned_table_correct': sum(records[identity]['record'].get('returned_table_match') == 1 for identity in common),
            'all_attempts': {key: sum(row['audit'][key] for row in finished if row['arm'] == arm)
                             for key in ('starts', 'terminals', 'unknown_usage', 'http_errors',
                                         'input_tokens', 'output_tokens', 'cached_tokens')}
        } for arm, records in grouped.items()}}


def run(output, data, offline_only):
    plan = prepare(output, data)
    for job in plan['jobs']:
        verify(plan, output)
        args, destination = command(plan, output, job, 'offline')
        destination.parent.mkdir(parents=True, exist_ok=True)
        with (destination.parent / (destination.name + '.log')).open('wb') as log:
            result = subprocess.run(args, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=180)
        proof = read(destination / 'record.json') if (destination / 'record.json').exists() else {}
        if result.returncode or not proof.get('ready') or proof.get('actual_requests') != 0 or proof.get('repair_policy_mode') != job['arm']:
            raise ValueError('Offline Entry preflight failed; inspect saved logs. No paid dispatch.')
    write(output / 'preflight.json', {'ready': True, 'jobs': len(plan['jobs']), 'actual_requests': 0})
    if offline_only:
        return
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    quota = load('upgrade_bird_quota', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
    initial = read(INITIAL)
    pending, active, finished = list(plan['jobs']), [], []
    latest, checked, interval, failures, paused, stopped = None, 0, 120, 0, True, None
    try:
        while pending or active:
            if time.monotonic() - checked >= interval or latest is None and failures == 0:
                try:
                    latest = quota.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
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
                        'retry_after_seconds': interval, 'consecutive_failures': failures,
                        'model_requests_retried': False, 'in_flight_cancelled': False})
                    if failures >= 3:
                        stopped = 'quota_unverified'
                checked = time.monotonic()
            delta = (initial['total_available'] - latest['total_available']) / 500000 if latest else None
            if delta is not None and delta >= 5:
                stopped = 'shared_usd5_stop'
            if latest and latest['total_available'] < 25000000:
                stopped = 'reserve_usd50'
            if (output / 'stop-requested').exists():
                stopped = 'external_stop'
            if stopped:
                pending.clear()
                if stopped in ('shared_usd5_stop', 'reserve_usd50', 'external_stop'):
                    for item in active:
                        write(item['destination'] / 'stop-requested', {'reason': stopped})
            while pending and not paused and not stopped and len(active) < plan['workers']:
                verify(plan, output)
                job = pending.pop(0)
                args, destination = command(plan, output, job, 'paid')
                destination.parent.mkdir(parents=True, exist_ok=True)
                log = (destination.parent / (destination.name + '.log')).open('wb')
                process = subprocess.Popen(args, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                active.append({'job': job, 'destination': destination, 'process': process,
                               'log': log, 'started': time.monotonic()})
            for item in list(active):
                process = item['process']
                if process.poll() is None and time.monotonic() - item['started'] >= 1800:
                    write(item['destination'] / 'watchdog.json', {'seconds': 1800, 'retry': False})
                    subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
                if process.poll() is None:
                    continue
                item['log'].close()
                active.remove(item)
                row = outcome(item['job'], item['destination'], process.returncode)
                finished.append(row)
                write(output / 'finished.json', finished)
                write(output / 'readout.json', summarize(finished))
                print(json.dumps({key: row[key] for key in ('question_id', 'arm', 'valid', 'correct')}), flush=True)
                if not row['valid']:
                    stopped = 'infrastructure_or_accounting_failure'
            write(output / 'progress.json', {'state': 'stopping' if stopped else 'quota_paused' if paused else 'running',
                'benchmark': plan['benchmark'], 'completed': len(finished), 'planned': len(plan['jobs']),
                'active': [{**item['job'], 'pid': item['process'].pid} for item in active],
                'stop_reason': stopped, 'observed_shared_delta_usd': delta,
                'balance_usd': latest['total_available'] / 500000 if latest else None,
                'quota_age_seconds': time.monotonic() - checked,
                'updated_utc': datetime.now(timezone.utc).isoformat()})
            time.sleep(1)
    finally:
        # Do not make an extra quota GET here: short runs can finish inside its rate limit.
        for item in active:
            write(item['destination'] / 'stop-requested', {'reason': 'controller_interrupted'})
        write(output / 'closed.json', {'finished': finished, 'stop_reason': stopped,
            'complete': len(finished) == len(plan['jobs']), 'last_quota': latest,
            'observed_shared_delta_usd': (initial['total_available'] - latest['total_available']) / 500000 if latest else None,
            'quota_age_seconds': time.monotonic() - checked, 'fresh_final_invoice': False})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--data-root', type=Path, default=Path(r'C:\Users\Zhu_yehang\Downloads\dev_20240627'))
    parser.add_argument('--offline-only', action='store_true')
    args = parser.parse_args()
    run(args.output.resolve(), args.data_root.resolve(), args.offline_only)
