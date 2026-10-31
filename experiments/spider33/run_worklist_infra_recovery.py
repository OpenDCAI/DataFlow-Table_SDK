"""One explicitly approved infrastructure-only recovery after the current queue closes."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import time
import zipfile

import launch_worklist_validation as launch
import plan_worklist_infra_recovery as eligibility
import prepare_worklist_validation as prep
import resume_worklist_unstarted as resume
import summarize_worklist_continuation as combined

ROOT = prep.ROOT
MAIN = ROOT / 'runs/spider33_20261025/worklist_validation_unstarted_continuation_r2'
OUTPUT = ROOT / 'runs/spider33_20261026/worklist_infra_recovery_r1'
APPROVAL = 'call_5c5dd76a5f194f14a38b29da691b4325'


def main_processes():
    escaped = str(MAIN).replace("'", "''")
    script = "$p=Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.Name -match 'python' -and $_.CommandLine -like '*" + escaped + "*' }; @($p | Select-Object -ExpandProperty ProcessId) | ConvertTo-Json -Compress"
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                            capture_output=True, text=True, check=True)
    return json.loads(result.stdout or '[]')


def command(output, jobs):
    original = prep.read(resume.ORIGINAL / 'paid_launch.json')['argv_without_credentials']
    args = list(original)
    initial = prep.read(resume.ORIGINAL / 'paid_controller/progress.json')['initial_gateway_quota']
    for flag, value in (
        ('--output', str(output / 'paid_controller')), ('--job-selection-json', str(output / 'jobs.json')),
        ('--preflight-proof-lock-json', str(output / 'proof_lock.json')),
        ('--minimum-remaining-quota', str(max(25000000, initial['total_available'] - 10000000))),
    ):
        args[args.index(flag) + 1] = value
    # The queue is the only balance reader. Honor the previous owner's final
    # query and any declared server backoff before asking again.
    return args + ['--initial-quota-delay-seconds', str(initial_delay())]


def initial_delay():
    snapshot = prep.read(MAIN / 'paid_controller/quota_snapshot.json')
    last = datetime.fromisoformat(snapshot['checked_utc'])
    interval = max(65, (snapshot.get('status') or {}).get('retry_after_seconds', 0))
    final = MAIN / 'paid_controller/pilot_accounting.json'
    if final.exists():
        receipt = prep.read(final)
        if receipt.get('checked_utc'):
            last = max(last, datetime.fromisoformat(receipt['checked_utc']))
        if receipt.get('final_snapshot_error'):
            interval = max(interval, (receipt.get('quota_failure_policy') or {}).get('retry_after_seconds', 0))
    return max(0, int(interval - (datetime.now(timezone.utc) - last).total_seconds()) + 1)


def merge(base, recovered, selected):
    jobs = {row['task_id']: {**row} for row in base['jobs']}
    if (len(jobs) != 62 or len(recovered['jobs']) != len(set(selected))
            or {row['task_id'] for row in recovered['jobs']} != set(selected)):
        raise ValueError('Fixed cohort and exact declared recovery set required.')
    for row in recovered['jobs']:
        previous = jobs[row['task_id']]
        if combined.valid_completed_outcome(previous):
            raise ValueError('Never overwrite an existing valid outcome, even an incorrect one.')
        if not (previous['state'] == 'interrupted_unscored'
                or previous['state'] == 'completed' and previous.get('error_class') == 'infra_failure'):
            raise ValueError('Only approved infrastructure outcomes may be replaced.')
        if row['state'] == 'completed':
            jobs[row['task_id']] = {**row, 'prior_unscored_state': previous['state']}
    known = [row for row in jobs.values() if combined.valid_completed_outcome(row)]
    return {'fixed_denominator': 62, 'valid_outcomes': len(known),
        'official_correct': sum(row.get('score', 0) for row in known),
        'submitted': sum(row.get('submitted', 0) for row in known),
        'pending_or_unscored': 62 - len(known), 'jobs': list(jobs.values()),
        'historical_answers_merged': False,
        'scope': 'Same frozen candidate, exactly one new attempt for approved infrastructure-only tasks; no best-answer union.'}


def report_cost(report, base, current, output, queue):
    usage, _ = queue.ledger_totals(output / 'paid_controller')
    report.update(recovery_usage=usage, prior_requests_started=base['combined_requests_started'],
        combined_requests_started=base['combined_requests_started'] + usage.get('requests_started', 0),
        combined_requests_completed=base['combined_requests_completed'] + usage.get('requests_completed', 0),
        quota_observation_status=current.get('quota_check'),
        cost_scope='Original grant account movement, including failed/interrupted work and diagnostics; not per-request billing.')
    initial = prep.read(resume.ORIGINAL / 'paid_controller/progress.json')['initial_gateway_quota']
    latest = current.get('gateway_quota')
    if latest and latest['total_granted'] == initial['total_granted']:
        report.update(observed_original_account_delta_usd=(initial['total_available'] - latest['total_available']) / 500000,
                      latest_account_balance_usd=latest['total_available'] / 500000)
    return report


def run(output, approval, wait):
    if approval != APPROVAL or output.exists() or not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('Explicit one-shot approval and fresh owned output required.')
    output.mkdir(parents=True)
    started_hash = prep.digest(Path(__file__))
    sources = [Path(__file__), Path(launch.__file__), Path(prep.__file__), Path(resume.__file__),
               Path(eligibility.__file__), Path(combined.__file__)]
    with zipfile.ZipFile(output / 'supervisor_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for source in sources:
            archive.write(source, source.relative_to(ROOT).as_posix())
    prep.write(output / 'waiting.json', {'state': 'waiting_for_main', 'approval_question_id': approval,
        'watcher_pid': os.getpid(), 'script_sha256': started_hash, 'model_calls': 0,
        'supervisor_runtime_sha256': prep.digest(output / 'supervisor_runtime.zip')})
    while main_processes():
        if not wait:
            raise ValueError('Main queue or its accounting is still live.')
        time.sleep(15)
    source = prep.read(MAIN / 'paid_controller/progress.json')
    if source['state'] not in {'completed', 'circuit_stopped'} or source.get('workers_active'):
        raise ValueError('Main closure is not authoritative; no blind resume.')
    base = combined.summarize(MAIN)
    plan = eligibility.plan(MAIN)
    selected = plan['task_ids']
    if not selected or base['combined_requests_started'] + len(selected) * 20 > 1240:
        raise ValueError('No eligible jobs or original total request allowance is insufficient.')
    if prep.digest(Path(__file__)) != started_hash:
        raise ValueError('Watcher changed while waiting.')
    queue = launch.load('approved_infra_recovery_queue', prep.SCRIPTS / 'run_spider2_module_paired.py')
    if queue.runtime_lock_errors(ROOT, prep.read(resume.ORIGINAL / 'runtime_lock.json')):
        raise ValueError('Original frozen product or harness changed.')
    jobs = [{'task_id': task, 'profile': 'enhanced'} for task in selected]
    locks = prep.read(resume.ORIGINAL / 'proof_lock.json')
    prep.write(output / 'jobs.json', jobs)
    prep.write(output / 'proof_lock.json', {task + '__enhanced': locks[task + '__enhanced'] for task in selected})
    prep.write(output / 'eligibility.json', plan)
    prep.write(output / 'base_cohort.json', base)
    argv = command(output, jobs)
    receipt = {'approval_question_id': approval, 'answer': 'Allow one infrastructure-only recovery.',
        'created_utc': datetime.now(timezone.utc).isoformat(), 'fixed_denominator': 62,
        'selected_task_ids': selected, 'max_recoveries_per_task': 1,
        'original_observed_account_stop_usd': 20, 'new_or_reset_budget': False,
        'max_shared_requests_per_attempt': 20, 'original_total_request_ceiling': 1240,
        'model_calls_before_recovery': base['combined_requests_started'],
        'script_sha256': started_hash, 'argv_without_credentials': argv,
        'source_generation_unchanged': True, 'automatic_retry_of_this_recovery': False}
    marker = resume.ORIGINAL / ('infra_recovery_once_' + approval + '.json')
    with marker.open('x', encoding='utf-8') as handle:
        json.dump(receipt, handle)
        handle.flush()
        os.fsync(handle.fileno())
    prep.write(output / 'authorization.json', receipt)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    from urllib.parse import urlsplit
    if urlsplit(os.environ['BIRD_API_BASE']).netloc != '39.96.222.203:3000':
        raise ValueError('Only the authorized gateway may be used.')
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'}
    with (output / 'controller.stdout.log').open('w', encoding='utf-8') as log:
        child = subprocess.Popen(argv, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
        prep.write(output / 'processes.json', {'supervisor_pid': os.getpid(), 'controller_pid': child.pid})
        try:
            while child.poll() is None:
                resume.poll_spend_guard(output)
                progress = output / 'paid_controller/progress.json'
                if progress.exists():
                    try:
                        current = prep.read(progress)
                        report = report_cost(merge(base, current, selected), base, current, output, queue)
                        report.update(checked_utc=datetime.now(timezone.utc).isoformat(), recovery_state=current['state'],
                                      recovery_workers=current['workers_active'])
                        prep.write(output / 'combined_report.json', report)
                    except (PermissionError, FileNotFoundError, json.JSONDecodeError):
                        pass  # Reporting contention does not restart model work.
                time.sleep(2)
        finally:
            if child.poll() is None:
                queue.terminate_tree(child)
    launch.close_accounting(output)
    current = prep.read(output / 'paid_controller/progress.json')
    final = report_cost(merge(base, current, selected), base, current, output, queue)
    final.update(finished_utc=datetime.now(timezone.utc).isoformat(), returncode=child.returncode,
                 automatic_restart=False)
    prep.write(output / 'combined_report.json', final)
    prep.write(output / 'exit.json', {'returncode': child.returncode, 'automatic_restart': False})
    return child.returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--approval-question-id', required=True)
    parser.add_argument('--wait-for-main', action='store_true')
    args = parser.parse_args()
    raise SystemExit(run(args.output.resolve(), args.approval_question_id, args.wait_for_main))
