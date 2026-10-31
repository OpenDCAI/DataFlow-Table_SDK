"""Run exactly the separately authorized, frozen two-arm diagnostic once."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import time

import diagnose_four_calls as helpers


ROOT = helpers.ROOT
ARMS = ['without_partial_feedback', 'with_partial_feedback']


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def events(output, kind):
    result = []
    for file in (output / kind).glob('*.jsonl'):
        for line in file.read_text(encoding='utf-8').splitlines():
            try:
                result.append(json.loads(line))
            except ValueError:
                continue  # In-progress writers can have a partial final line.
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preparation', type=Path, required=True)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--authorized-model-requests', type=int)
    args = parser.parse_args()
    if not args.run_models:
        raise SystemExit('This runner requires fresh explicit40-request consent and --run-models.')
    preparation = args.preparation.resolve()
    if not preparation.is_relative_to(ROOT):
        raise SystemExit('Preparation must be inside the workspace.')
    gate = read(preparation / 'offline_gate_report.json')
    plan = read(preparation / 'future_dispatch_plan.json')
    manifest = read(preparation / 'experiment_manifest.json')
    configuration = helpers.load('pair_preparation_policy', Path(__file__).with_name('prepare_feedback_pair.py'))
    kind = manifest.get('comparison_kind', 'partial_feedback')
    policy = configuration.comparison_config(kind)
    arms, task_id = policy['arms'], policy['task_id']
    spending_guard = 3 if kind == 'scope_binding' else 2
    if kind == 'scope_binding' and args.authorized_model_requests != 40:
        raise SystemExit('Fresh explicit40-request authorization is required before credentials or dispatch.')
    if not gate.get('offline_pair_ready') or [job['arm'] for job in plan] != arms:
        raise SystemExit('The exact complete two-arm offline gate is required.')
    queue = helpers.load('feedback_queue', helpers.SCRIPTS / 'run_spider2_module_paired.py')
    journal = helpers.load('feedback_journal', helpers.SCRIPTS / 'run_extraction_baseline.py')
    hashes = read(preparation / 'runtime_lock.json')
    if queue.runtime_lock_errors(ROOT, hashes):
        raise SystemExit('Frozen runtime changed; no paid request permitted.')
    for job in plan:
        argv = job['argv']
        if (argv[argv.index('--profile') + 1] != 'enhanced'
                or argv[argv.index('--task-id') + 1] != task_id
                or argv[argv.index('--max-model-steps') + 1] != '20'):
            raise SystemExit('Unexpected task/profile/request policy.')
        output = Path(argv[argv.index('--output') + 1]).resolve()
        if output != preparation / 'trials' / job['arm'] or output.exists():
            raise SystemExit('Trial path is not fresh; never resume or retry paid work.')
        expected = configuration.command(preparation, job['arm'], task_id) + [
            '--preflight-proof', str(preparation / 'preflight' / job['arm'] / 'preflight.json')]
        if argv != expected:
            raise SystemExit('Dispatch plan differs from the exact frozen same-policy command.')
    paid = preparation / 'paid_execution'
    paid.mkdir(exist_ok=False)
    shutil.copy2(__file__, paid / 'runner.py')
    write = queue.write
    report = {'started_utc': datetime.now(timezone.utc).isoformat(), 'state': 'starting',
        'explicit_user_authorized_requests': 40, 'per_arm_hard_request_limit': 20,
        'task_id': task_id, 'comparison_kind': kind,
        'historical_answers_merged': False, 'automatic_expansion': False,
        'paid_retries': 0, 'grace': 0, 'watchdog_seconds_per_arm': 1800,
        'runner_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'preparation_manifest_sha256': hashlib.sha256((preparation / 'experiment_manifest.json').read_bytes()).hexdigest(),
        'financial_guard': f'Observed USD{spending_guard} stops later dispatch, not an in-flight server billing cap.',
        'jobs': []}
    write(paid / 'report.json', report)
    runpy.run_path(str(ROOT / 'config.local.py'))

    last_quota, last_quota_time, last_dispatch_time = None, None, None

    def snapshot(label, *, fresh=False):
        nonlocal last_quota, last_quota_time
        if last_quota_time is not None:
            remaining = 60 - (time.monotonic() - last_quota_time)
            if remaining > 0:
                if not fresh:
                    return last_quota
                time.sleep(remaining)
        quota = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
        journal.append_json(preparation / 'quota_checks.jsonl', {
            'checked_utc': datetime.now(timezone.utc).isoformat(), 'label': label, 'quota': quota})
        last_quota, last_quota_time = quota, time.monotonic()
        return quota

    initial = None
    process = None
    try:
        initial = snapshot('before_pair')
        if initial['total_available'] < 25000000:
            raise RuntimeError('Account reserve reached; no model call launched.')
        report['initial_balance_usd'] = initial['total_available'] / 500000
        for job in plan:
            errors = queue.runtime_lock_errors(ROOT, hashes)
            if errors:
                raise RuntimeError('Runtime changed before dispatch.')
            output = preparation / 'trials' / job['arm']
            output.mkdir(parents=True)
            record = {'arm': job['arm'], 'state': 'running', 'started_utc': datetime.now(timezone.utc).isoformat()}
            report['jobs'].append(record)
            report['state'] = 'running'
            write(paid / 'report.json', report)
            env = {**os.environ, **job['required_environment'], 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1'}
            start = time.monotonic()
            with (output / 'worker.stdout.log').open('w', encoding='utf-8') as stdout, \
                    (output / 'worker.stderr.log').open('w', encoding='utf-8') as stderr:
                process = subprocess.Popen(job['argv'], cwd=ROOT, env=env, stdout=stdout, stderr=stderr)
                last_dispatch_time = time.monotonic()
                record['pid'] = process.pid
                write(paid / 'report.json', report)
                last_notice = 0
                while process.poll() is None:
                    completed = events(output, 'usage-ledger')
                    if any(row.get('http_status') != 200 or not row.get('usage_known') for row in completed):
                        write(output / 'stop-requested', {'reason': 'upstream_error_or_unknown_usage'})
                    elapsed = time.monotonic() - start
                    if elapsed > 1800:
                        queue.terminate_tree(process)
                        record['watchdog_triggered'] = True
                        break
                    if elapsed - last_notice >= 30:
                        print(json.dumps({'arm': job['arm'], 'seconds': round(elapsed),
                            'starts': len(events(output, 'attempt-starts')), 'completed': len(completed)}), flush=True)
                        last_notice = elapsed
                    time.sleep(1)
            record.update(returncode=process.returncode, seconds=time.monotonic() - start)
            starts, ends = events(output, 'attempt-starts'), events(output, 'usage-ledger')
            record.update(requests_started=len(starts), requests_completed=len(ends),
                unfinished_attempt_ids=sorted({row['attempt_id'] for row in starts} - {row['attempt_id'] for row in ends}),
                http_errors=sum(row.get('http_status') != 200 for row in ends),
                unknown_usage_responses=sum(not row.get('usage_known') for row in ends),
                requests_with_body_snapshot=sum(bool(row.get('request_snapshot')) for row in starts))
            if (output / 'summary.json').exists():
                summary = read(output / 'summary.json')
                record.update(score=summary['score'], module_calls=summary['module_calls'],
                    usage=summary['usage'], error_class=summary['record'].get('error_class'))
            valid = (process.returncode == 0 and record.get('score') is not None and len(starts) == len(ends) <= 20
                and not record['unfinished_attempt_ids'] and not record['http_errors']
                and not record['unknown_usage_responses'] and record['requests_with_body_snapshot'] == len(starts)
                and record.get('error_class') != 'infra_failure'
                and not record['score'].get('error') and not any(row.get('error') for row in record['score'].get('rows', [])))
            record['state'] = 'completed' if valid else 'stopped_with_evidence'
            after = snapshot('after_' + job['arm'], fresh=True)
            report['latest_balance_usd'] = after['total_available'] / 500000
            report['observed_account_delta_usd'] = (initial['total_available'] - after['total_available']) / 500000
            write(paid / 'report.json', report)
            print(json.dumps(record), flush=True)
            if not valid or after['total_available'] < 25000000 or report['observed_account_delta_usd'] >= spending_guard:
                break
        report['state'] = ('completed' if len(report['jobs']) == 2
            and all(job['state'] == 'completed' for job in report['jobs']) else 'stopped_without_expansion')
    except Exception as exc:
        report.update(state='stopped_with_error', error_type=type(exc).__name__, error=str(exc)[:300])
        raise
    finally:
        if process is not None and process.poll() is None:
            queue.terminate_tree(process)
        report['finished_utc'] = datetime.now(timezone.utc).isoformat()
        report['runtime_unchanged'] = not queue.runtime_lock_errors(ROOT, hashes)
        report['total_requests_started'] = sum(len(events(preparation / 'trials' / arm, 'attempt-starts')) for arm in arms)
        report['total_requests_completed'] = sum(len(events(preparation / 'trials' / arm, 'usage-ledger')) for arm in arms)
        if initial is not None:
            try:
                final = snapshot('final_pair', fresh=(last_dispatch_time is not None
                    and (last_quota_time is None or last_quota_time < last_dispatch_time)))
                report.update(observed_account_delta_usd=(initial['total_available'] - final['total_available']) / 500000,
                              latest_balance_usd=final['total_available'] / 500000)
            except Exception as exc:
                report['final_quota_error'] = type(exc).__name__
        write(paid / 'report.json', report)
        print(json.dumps({key: report.get(key) for key in ('state', 'total_requests_started',
            'total_requests_completed', 'observed_account_delta_usd', 'latest_balance_usd')}), flush=True)


if __name__ == '__main__':
    main()
