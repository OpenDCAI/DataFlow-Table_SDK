"""Bounded fixed-task diagnostics, never a cohort accuracy claim."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time
from urllib.parse import urlsplit
import zipfile


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'
OUTPUT = ROOT / 'runs/spider33_20261024/contract_pair_r1'
ARMS = ('proposal', 'contract_first')
TASK = 'netflix001'
PROJECT_HTTP_TIMEOUT = 90
MODULE_HTTP_TIMEOUT = 180
EXTRA_RUNTIME_FILES = ()
QUOTA_READ_RETRY_DELAYS = ()
QUOTA_CHECK_INTERVAL_SECONDS = 60
CONTEXT_PAIR = False
CONTEXT_MODE = 'prefix'
PROJECT_STRATEGY = 'agent'
TRANSPORT_STOP_POLICY = {'stop_before_next_model_dispatch': True,
                         'automatic_retry': False, 'unknown_usage_stops_trial': True}
SMOKE_FILE = ROOT / 'packages/tableflow-bench/extraction/tests/test_public_contract_entry.py'
SMOKE_NODE = str(SMOKE_FILE) + '::test_actual_task_loop_preserves_action_name_set_and_reaches_real_module'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_queue():
    spec = importlib.util.spec_from_file_location('contract_pair_queue', SCRIPTS / 'run_spider2_module_paired.py')
    queue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(queue)
    return queue


def command(output, arm, *, preflight=False):
    if arm not in ARMS:
        raise ValueError('Unknown fixed diagnostic arm.')
    destination = output / ('preflight' if preflight else 'trials') / arm
    argv = [sys.executable, str(SCRIPTS / 'run_spider2_module_trial.py'),
        '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'),
        '--source-root', str(ROOT / 'src'), '--output', str(destination),
        '--profile', 'enhanced', '--task-id', TASK, '--model', 'claude-sonnet-5',
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'),
        '--max-model-steps', '20', '--module-max-output-tokens', '8192',
        '--module-request-timeout-seconds', str(MODULE_HTTP_TIMEOUT), '--project-request-timeout-seconds', str(PROJECT_HTTP_TIMEOUT),
        '--scorer-timeout-seconds', '360', '--module-candidate-mode', 'off',
        '--module-plan-mode', 'model', '--module-context-mode', arm if CONTEXT_PAIR else CONTEXT_MODE,
        '--module-input-mode', 'all', '--module-generation-mode', 'proposal' if CONTEXT_PAIR else arm,
        '--module-project-strategy', PROJECT_STRATEGY,
        '--module-provided-relation-mode', 'initial_snapshot', '--provided-completion-mode', 'all_missing']
    return argv + (['--preflight'] if preflight else [
        '--preflight-proof', str(output / 'preflight' / arm / 'preflight.json')])


def compare_proofs(left, right):
    for row in (left, right):
        if not row.get('ready_for_model') or row.get('model_calls') != 0:
            raise ValueError('Both complete offline model gates must pass.')
    for field in ('task_id', 'profile', 'public_input_hashes', 'sources', 'harness_sources',
                  'scorer_policy', 'project_state', 'project_request_timeout_seconds', 'scorer_timeout_seconds'):
        if left.get(field) != right.get(field):
            raise ValueError('Unexpected paired input difference: ' + field)
    if left.get('transport_failure_policy') != right.get('transport_failure_policy'):
        raise ValueError('Unexpected paired input difference: transport_failure_policy')
    policies = [dict(row['module_generation_policy']) for row in (left, right)]
    for policy, arm in zip(policies, ARMS):
        field = 'enhanced_context_mode' if CONTEXT_PAIR else 'module_generation_mode'
        if policy.pop(field) != arm:
            raise ValueError('Diagnostic arm differs from frozen plan.')
    if policies[0] != policies[1]:
        raise ValueError('Generation policy changed beyond the declared mode.')


def check_arms(arms):
    if arms not in (ARMS, ('contract_first',)):
        raise ValueError('Only the fixed pair or one untested candidate is allowed.')


def verify_zero_call_repair(previous):
    report = read(previous / 'paid_execution/report.json')
    jobs = report.get('jobs') or []
    if (len(jobs) != 1 or jobs[0].get('requests_started') != 0
            or jobs[0].get('requests_completed') != 0 or jobs[0].get('returncode') != 1
            or report.get('observed_account_delta_usd') != 0
            or events(previous / 'trials/contract_first', 'attempt-starts')):
        raise ValueError('Only the zero-call local interface failure may use this repaired revision.')
    error = (previous / 'trials/contract_first/stderr.log').read_text(encoding='utf-8')
    if "TypeError: 'set' object is not a mapping" not in error:
        raise ValueError('The exact audited local interface failure is required.')


def check_proofs(output, arms):
    proofs = [read(output / 'preflight' / arm / 'preflight.json') for arm in arms]
    if any(proof.get('transport_failure_policy') != TRANSPORT_STOP_POLICY for proof in proofs):
        raise ValueError('The explicit synchronous transport stop policy is required before API work.')
    if any(proof.get('module_generation_policy', {}).get('module_request_timeout_seconds') != MODULE_HTTP_TIMEOUT
           for proof in proofs):
        raise ValueError('Native transport timeout differs from the fixed diagnostic policy.')
    if any(proof.get('module_generation_policy', {}).get('project_strategy', 'agent') != PROJECT_STRATEGY
           for proof in proofs):
        raise ValueError('Project strategy differs from the frozen diagnostic policy.')
    if len(proofs) == 2:
        compare_proofs(*proofs)
    else:
        proof = proofs[0]
        if (proof.get('model_calls') != 0 or not proof.get('ready_for_model')
                or proof.get('task_id') != TASK or proof.get('profile') != 'enhanced'
                or proof.get('module_generation_policy', {}).get('module_generation_mode') != arms[0]
                or proof.get('module_generation_policy', {}).get('enhanced_context_mode') != CONTEXT_MODE):
            raise ValueError('The complete offline candidate gate must pass.')


def prepare(output, *, arms=ARMS, spend_stop_usd=2):
    check_arms(arms)
    if spend_stop_usd not in (1, 2):
        raise ValueError('Only the predeclared small diagnostic spending limits are allowed.')
    if output.exists() or not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('Preparation requires a new owned output directory.')
    output.mkdir(parents=True)
    runtime = set((ROOT / 'src/tableflow/extraction').rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update([Path(__file__), SCRIPTS / 'run_spider2_module_trial.py',
        SCRIPTS / 'run_extraction_baseline.py', SCRIPTS / 'run_spider2_module_paired.py',
        ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py', SMOKE_FILE])
    runtime.update(EXTRA_RUNTIME_FILES)
    hashes = {path.relative_to(ROOT).as_posix(): digest(path) for path in sorted(runtime)}
    write(output / 'runtime_lock.json', hashes)
    with zipfile.ZipFile(output / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(ROOT / name, name)
    with (output / 'offline_task_loop_smoke.log').open('w', encoding='utf-8') as log:
        smoke = subprocess.run([sys.executable, '-m', 'pytest', SMOKE_NODE, '-q', '--tb=short'], cwd=ROOT,
            env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONPATH': os.pathsep.join([
                str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')])},
            stdout=log, stderr=subprocess.STDOUT, timeout=120)
    if smoke.returncode:
        raise ValueError('Actual offline task loop failed; no gateway/model work permitted.')
    for arm in arms:
        destination = output / 'preflight' / arm
        destination.mkdir(parents=True)
        with (destination / 'stdout.log').open('w', encoding='utf-8') as stdout, \
                (destination / 'stderr.log').open('w', encoding='utf-8') as stderr:
            result = subprocess.run(command(output, arm, preflight=True), cwd=ROOT,
                env={**os.environ, 'PYTHONUTF8': '1', 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false',
                     'DBT_VERSION_CHECK': 'false'}, stdout=stdout, stderr=stderr, timeout=600)
        if result.returncode:
            raise ValueError('Offline preflight failed for ' + arm)
    check_proofs(output, arms)
    if load_queue().runtime_lock_errors(ROOT, hashes):
        raise ValueError('Runtime changed during offline preparation.')
    write(output / 'manifest.json', {'task_id': TASK, 'arms': arms,
        'selection_reason': 'Fixed known-failure diagnostic after model-scope analysis, not a random generalization sample.',
        'kind': 'one_task_complete_flow_diagnostic_not_cohort_validation', 'preflight_ready': True,
        'comparison_axis': 'module_context_mode' if CONTEXT_PAIR else 'module_generation_mode',
        'single_arm_context_mode': None if CONTEXT_PAIR else CONTEXT_MODE,
        'max_requests_per_arm': 20, 'maximum_requests_total': 20 * len(arms),
        'observed_spend_stop_usd': spend_stop_usd, 'account_reserve_usd': 50,
        'project_transport_timeout_seconds': PROJECT_HTTP_TIMEOUT,
        'native_transport_timeout_seconds': MODULE_HTTP_TIMEOUT,
        'project_strategy': PROJECT_STRATEGY,
        'scope': 'Standing inexpensive-diagnostic permission; no large-cohort authorization.',
        'automatic_retries': False, 'grace': 0, 'automatic_expansion': False,
        'runtime_lock_sha256': digest(output / 'runtime_lock.json'),
        'offline_task_loop_smoke': {'node': SMOKE_NODE, 'returncode': 0, 'model_api_calls': 0,
                                    'test_file_sha256': digest(SMOKE_FILE)},
        'proof_sha256': {arm: digest(output / 'preflight' / arm / 'preflight.json') for arm in arms}})


def events(output, kind):
    rows = []
    for path in (output / kind).glob('*.jsonl'):
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue  # A live writer may not have finished its last line.
    return rows


def transport_failures(rows, trial, *, final=False):
    return [row for row in rows if row.get('http_status') != 200 or not row.get('usage_known')]


def validate(output, *, arms=ARMS, spend_stop_usd=2):
    check_arms(arms)
    if spend_stop_usd not in (1, 2):
        raise ValueError('Unbounded spending policy is not supported.')
    if (output / 'paid_execution').exists():
        raise ValueError('Diagnostic already used; no automatic restart or paid retry.')
    manifest = read(output / 'manifest.json')
    if (manifest.get('task_id') != TASK or manifest.get('arms') != list(arms)
            or not manifest.get('preflight_ready') or manifest.get('maximum_requests_total') != 20 * len(arms)
            or manifest.get('observed_spend_stop_usd') != spend_stop_usd
            or manifest.get('project_transport_timeout_seconds') != PROJECT_HTTP_TIMEOUT
            or manifest.get('native_transport_timeout_seconds', 180) != MODULE_HTTP_TIMEOUT
            or manifest.get('project_strategy', 'agent') != PROJECT_STRATEGY
            or digest(output / 'runtime_lock.json') != manifest.get('runtime_lock_sha256')):
        raise ValueError('Frozen bounded diagnostic manifest required.')
    if manifest.get('comparison_axis', 'module_generation_mode') != (
            'module_context_mode' if CONTEXT_PAIR else 'module_generation_mode'):
        raise ValueError('Frozen comparison axis changed.')
    if not CONTEXT_PAIR and manifest.get('single_arm_context_mode', 'prefix') != CONTEXT_MODE:
        raise ValueError('Frozen single-arm context mode changed.')
    if manifest.get('offline_task_loop_smoke') != {
            'node': SMOKE_NODE, 'returncode': 0, 'model_api_calls': 0, 'test_file_sha256': digest(SMOKE_FILE)}:
        raise ValueError('The real offline task loop must pass and remain unchanged before API work.')
    for arm in arms:
        if (digest(output / 'preflight' / arm / 'preflight.json') != manifest['proof_sha256'][arm]
                or (output / 'trials' / arm).exists()):
            raise ValueError('Changed proof or previously used trial.')
    check_proofs(output, arms)
    if load_queue().runtime_lock_errors(ROOT, read(output / 'runtime_lock.json')):
        raise ValueError('Runtime changed; no paid requests.')


def run(output, *, arms=ARMS, spend_stop_usd=2):
    validate(output, arms=arms, spend_stop_usd=spend_stop_usd)
    queue = load_queue()
    paid = output / 'paid_execution'
    paid.mkdir(exist_ok=False)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    if urlsplit(os.environ.get('BIRD_API_BASE', '')).netloc != '39.96.222.203:3000':
        raise ValueError('Previously authorized gateway required.')
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false'}
    report = {'state': 'starting', 'jobs': [], 'automatic_expansion': False,
              'historical_answers_merged': False, 'whole_cohort_accuracy': None}
    initial, latest, last_check, process = None, None, 0, None

    def snapshot(label):
        nonlocal latest, last_check
        def fetch():
            nonlocal latest
            latest = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
            return latest

        if QUOTA_READ_RETRY_DELAYS:
            from quota_read_recovery import guarded_snapshot
            active = output / 'trials' / label
            marker = active / 'dispatch-pause.json'

            def pause():
                if process is not None and process.poll() is None and active.is_dir():
                    write(marker, {'reason': 'quota_read_unverified', 'model_retry': False})

            def resume():
                reason = stop_reason() if initial is not None else None
                if reason and active.is_dir() and not (active / 'stop-requested').exists():
                    write(active / 'stop-requested', {'reason': reason})
                if marker.is_file() and read(marker).get('reason') == 'quota_read_unverified':
                    marker.unlink()

            latest = guarded_snapshot(fetch, pause=pause, resume=resume,
                record=lambda event: report.setdefault('quota_read_recovery', []).append(event),
                delays=QUOTA_READ_RETRY_DELAYS)
        else:
            latest = fetch()
        last_check = time.monotonic()
        with (output / 'quota_checks.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps({'checked_utc': datetime.now(timezone.utc).isoformat(),
                                     'label': label, 'quota': latest}) + '\n')
        return latest

    def stop_reason():
        if latest['total_granted'] != initial['total_granted']:
            return 'account_grant_changed'
        if latest['total_available'] < 25000000:
            return 'account_reserve'
        if initial['total_available'] - latest['total_available'] >= spend_stop_usd * 500000:
            return f'observed_usd{spend_stop_usd}_stop_dispatch_not_hard_billing_cap'
        return None

    try:
        initial = snapshot('initial')
        if stop_reason():
            raise ValueError('Financial reserve required before any model call.')
        for arm in arms:
            if stop_reason() or queue.runtime_lock_errors(ROOT, read(output / 'runtime_lock.json')):
                break
            trial = output / 'trials' / arm
            trial.mkdir(parents=True)
            record = {'arm': arm, 'state': 'running'}
            report['jobs'].append(record)
            report['state'] = 'running'
            start, last_notice, stop = time.monotonic(), 0, None
            with (trial / 'stdout.log').open('w', encoding='utf-8') as stdout, \
                    (trial / 'stderr.log').open('w', encoding='utf-8') as stderr:
                process = subprocess.Popen(command(output, arm), cwd=ROOT, env=environment, stdout=stdout, stderr=stderr)
                record['pid'] = process.pid
                write(paid / 'report.json', report)
                while process.poll() is None:
                    if time.monotonic() - last_check >= QUOTA_CHECK_INTERVAL_SECONDS:
                        snapshot(arm)
                    terminal = events(trial, 'usage-ledger')
                    if transport_failures(terminal, trial):
                        stop = 'http_error_or_unknown_usage'
                    stop = stop or stop_reason()
                    if stop:
                        write(trial / 'stop-requested', {'reason': stop})
                    elapsed = time.monotonic() - start
                    if elapsed > 1800:
                        queue.terminate_tree(process)
                        stop = 'infra_watchdog'
                        break
                    if elapsed - last_notice >= 30:
                        print(json.dumps({'arm': arm, 'seconds': round(elapsed), 'requests': len(terminal), 'stop': stop}), flush=True)
                        last_notice = elapsed
                    time.sleep(1)
            starts, ends = events(trial, 'attempt-starts'), events(trial, 'usage-ledger')
            missing = sorted({row['attempt_id'] for row in starts} - {row['attempt_id'] for row in ends})
            record.update(returncode=process.returncode, requests_started=len(starts), requests_completed=len(ends),
                unfinished_attempt_ids=missing, stop=stop, seconds=time.monotonic() - start,
                http_errors=sum(row.get('http_status') != 200 for row in ends),
                unknown_usage=sum(not row.get('usage_known') for row in ends))
            record['unrecovered_transport_receipts'] = len(transport_failures(ends, trial, final=True))
            if (trial / 'summary.json').exists():
                summary = read(trial / 'summary.json')
                record.update(score=summary['score'], usage=summary['usage'],
                              module_calls=summary['module_calls'], error_class=summary['record'].get('error_class'))
            scoring = record.get('score') or {}
            record['state'] = ('completed' if not stop and not missing and len(starts) == len(ends) <= 20
                and process.returncode == 0 and record.get('score') is not None
                and not record['unrecovered_transport_receipts']
                and record.get('error_class') != 'infra_failure' and not scoring.get('error')
                and not any(row.get('error') for row in scoring.get('rows', [])) else 'stopped_with_evidence')
            if time.monotonic() - last_check < 60:
                time.sleep(60 - (time.monotonic() - last_check))
            snapshot('after_' + arm)
            report['observed_account_delta_usd'] = (initial['total_available'] - latest['total_available']) / 500000
            write(paid / 'report.json', report)
            if record['state'] != 'completed':
                break
        report['state'] = ('completed' if len(report['jobs']) == len(arms) and all(
            row['state'] == 'completed' for row in report['jobs']) else 'stopped_without_expansion')
    except Exception as error:
        report.update(state='stopped_with_error', error_type=type(error).__name__)
        raise
    finally:
        if process is not None and process.poll() is None:
            queue.terminate_tree(process)
        for record in report['jobs']:
            if record['state'] == 'running':
                trial = output / 'trials' / record['arm']
                starts, ends = events(trial, 'attempt-starts'), events(trial, 'usage-ledger')
                record.update(state='interrupted_by_supervisor', returncode=process.poll() if process else None,
                              requests_started=len(starts), requests_completed=len(ends),
                              unfinished_attempt_ids=sorted({r['attempt_id'] for r in starts} - {r['attempt_id'] for r in ends}))
        report['finished_utc'] = datetime.now(timezone.utc).isoformat()
        report['runtime_unchanged'] = not queue.runtime_lock_errors(ROOT, read(output / 'runtime_lock.json'))
        if initial is not None and latest is not None:
            report['observed_account_delta_usd'] = (initial['total_available'] - latest['total_available']) / 500000
            report['last_account_snapshot_usd'] = latest['total_available'] / 500000
        write(paid / 'report.json', report)
        print(json.dumps(report), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--candidate-only', action='store_true',
                        help='One new contract-first task, not a retry of the failed old-route control.')
    parser.add_argument('--candidate-revision', type=int, choices=[1, 2], default=1,
                        help='Revision2 is solely for the audited zero-model-call local interface repair.')
    parser.add_argument('--transfer-pair', action='store_true',
                        help='Fixed Google Play two-report full-task comparison, candidate first, shared20 each.')
    parser.add_argument('--writeback-one', action='store_true',
                        help='One fresh F1 task after an offline paired writeback repair, shared20, USD1 observed stop.')
    parser.add_argument('--context-shopify-pair', action='store_true',
                        help='One Shopify task, prefix versus public retrieval only, shared20 each, USD2 observed stop.')
    parser.add_argument('--interface-asana-one', action='store_true',
                        help='One fresh Asana contract-first task with public interfaces, shared20, USD1 observed stop.')
    args = parser.parse_args()
    if args.interface_asana_one and (args.context_shopify_pair or args.writeback_one or args.transfer_pair
                                    or args.candidate_only or args.candidate_revision != 1):
        parser.error('The public-interface diagnostic is one separate fixed task.')
    if args.context_shopify_pair and (args.writeback_one or args.transfer_pair or args.candidate_only
                                      or args.candidate_revision != 1):
        parser.error('The context comparison is one separate fixed pair.')
    if args.writeback_one and (args.transfer_pair or args.candidate_only or args.candidate_revision != 1):
        parser.error('The writeback diagnostic is one separate fixed task, not a repeated pair.')
    if args.transfer_pair and (args.candidate_only or args.candidate_revision != 1):
        parser.error('The transfer pair is a separate fixed experiment, not a retry.')
    if args.candidate_revision == 2 and not args.candidate_only:
        parser.error('A repaired revision belongs only to the candidate diagnostic.')
    destination = OUTPUT.with_name('contract_candidate_r1') if args.candidate_only else OUTPUT
    if args.candidate_revision == 2:
        verify_zero_call_repair(destination)
        destination = destination.with_name('contract_candidate_r2')
    policy = {'arms': ('contract_first',), 'spend_stop_usd': 1} if args.candidate_only else {}
    if args.transfer_pair:
        TASK, ARMS, PROJECT_HTTP_TIMEOUT = 'google_play001', ('contract_first', 'proposal'), 180
        destination = OUTPUT.with_name('model_scope_transfer_google_play_r1')
        policy = {'arms': ARMS, 'spend_stop_usd': 2}
    if args.writeback_one:
        TASK, ARMS, PROJECT_HTTP_TIMEOUT = 'f1001', ('proposal',), 180
        destination = ROOT / 'runs/spider33_20261025/view_writeback_fresh_f1_r1'
        policy = {'arms': ARMS, 'spend_stop_usd': 1}
    if args.context_shopify_pair:
        TASK, ARMS, PROJECT_HTTP_TIMEOUT, CONTEXT_PAIR = 'shopify002', ('task_relevant', 'prefix'), 180, True
        SMOKE_FILE = ROOT / 'packages/tableflow-bench/extraction/tests/test_context_retrieval.py'
        SMOKE_NODE = str(SMOKE_FILE) + '::test_actual_loop_hands_public_target_identity_to_planner_and_real_entry'
        destination = ROOT / 'runs/spider33_20261025/public_context_shopify_pair_r2'
        policy = {'arms': ARMS, 'spend_stop_usd': 2}
    if args.interface_asana_one:
        TASK, ARMS, PROJECT_HTTP_TIMEOUT, CONTEXT_MODE = 'asana001', ('contract_first',), 180, 'task_relevant'
        SMOKE_FILE = ROOT / 'packages/tableflow-bench/extraction/tests/test_context_retrieval.py'
        SMOKE_NODE = str(SMOKE_FILE) + '::test_actual_loop_hands_public_target_identity_to_planner_and_real_entry'
        destination = ROOT / 'runs/spider33_20261025/public_interface_asana_one_r1'
        policy = {'arms': ARMS, 'spend_stop_usd': 1}
    run(destination, **policy) if args.run_models else prepare(destination, **policy)
