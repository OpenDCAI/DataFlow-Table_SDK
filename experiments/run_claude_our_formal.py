"""One frozen Our-only BIRD-Interact300 and Spider2-DBT67 run, shared accounting."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import requests
from eval_quota import spent_usd

import run_upgrade_crossbench as common
from eval_file_io import write_json_atomic as write

ROOT = Path(__file__).resolve().parents[1]


class SharedQuotaPending(RuntimeError):
    shared_quota_pending = True


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def read(file):
    return json.loads(file.read_text(encoding='utf-8'))


def quota_file(root):
    return root / 'shared_quota.json'


def cached_quota(root):
    state = read(quota_file(root))
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(state['checked_utc'])).total_seconds()
    if (root / 'dispatch-stop.json').exists():
        raise RuntimeError('Shared balance verification is unavailable or dispatch has stopped.')
    if not state.get('verified') or age > 300 or age < -5:
        raise SharedQuotaPending('Wait for the shared broker; do not count a stale local snapshot as a provider failure.')
    return state['quota']


def query_quota():
    module = common.load('formal_quota', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
    return module.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])


def prepare(root, budget_origin=None, continue_from=None):
    if root.exists() and any(root.iterdir()):
        raise ValueError('Fresh output required; do not overwrite or blindly resume paid work.')
    common.credentials()
    opening = query_quota()
    root.mkdir(parents=True, exist_ok=True)
    if opening['total_available'] < 15000000:
        raise ValueError('At least $30 observed balance is required before this full run.')
    write(quota_file(root), {'verified': True, 'checked_utc': now(), 'quota': opening})
    budget_opening = read(budget_origin / 'manifest.json')['opening_quota'] if budget_origin else opening
    snapshot = root / 'stable_profile_r1'
    common.prepare(snapshot)
    retained = []
    if continue_from:
        if read(continue_from / 'progress.json')['state'] != 'controllers_closed':
            raise ValueError('Close prior controllers before resuming the same cohort.')
        old_source = continue_from / 'stable_profile_r1/source'
        before = {p.relative_to(old_source).as_posix(): digest(p) for p in old_source.rglob('*.py')}
        after = {p.relative_to(snapshot / 'source').as_posix(): digest(p) for p in (snapshot / 'source').rglob('*.py')}
        if before != after:
            raise ValueError('Product version changed; cannot silently resume the same experiment.')
        old = read(continue_from / 'spider/progress.json')
        retained = [{**job, 'result_root': str(continue_from / 'spider'), 'retained_from_same_run': True}
                    for job in old['jobs'] if job['state'] == 'completed' and job.get('quality_valid')]
        for job in retained:
            summary = read(continue_from / 'spider' / job['id'] / 'trial/summary.json')
            if summary.get('errors') or summary.get('unknown_usage'):
                raise ValueError('An invalid result cannot be retained as valid.')
        write(root / 'retained_spider_valid.json', retained)
        write(root / 'continuation_provenance.json', {'origin': str(continue_from),
            'prior_progress_sha256': digest(continue_from / 'spider/progress.json'),
            'all_valid_correct_and_wrong_retained': True, 'retained_tasks': [j['task_id'] for j in retained],
            'new_calls_for_retained_tasks': 0, 'source_hashes_equal': True})
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples/spider2-dbt.jsonl'
    rows = [json.loads(s) for s in public.read_text(encoding='utf-8').splitlines() if s.strip()]
    tasks = [r['instance_id'] for r in rows if list((public.parent / r['instance_id']).glob('*.duckdb'))]
    if len(tasks) != 67 or len(set(tasks)) != 67:
        raise ValueError('The historical source-available Spider67 cohort changed.')
    retained_ids = {job['task_id'] for job in retained}
    write(root / 'spider_jobs.json', [{'task_id': task, 'profile': 'enhanced'} for task in tasks if task not in retained_ids])
    sys.path.insert(0, str(ROOT / 'experiments/bird_interact'))
    import prepare_comparison as bird_prepare
    import run_comparison as bird
    bird_prepare.prepare(root / 'bird_source', ROOT / 'external/bird-interact-lite/bird_interact_data.jsonl',
                         bird.SCORING, arms=('current',))
    bird.quota = lambda: bird_quota(root)
    config = bird.prepare(root / 'bird', prepared_source=root / 'bird_source')
    config.update(service_ports=[8400, 8500, 8600, 8700], workers=4,
        finite_infra_retries=1, capture_model_responses=True, detect_incomplete_responses=True,
        simulator_network_device=None, observed_stop_usd=100, reserve_usd=20,
        scorer_compatibility_revision='postgres_operator_connection_r1',
        scorer_compatibility_sha256=digest(ROOT / 'experiments/bird_interact/oracle_scorer_compat.py'),
        common_transport_revision='stream_done_boundary_shared_quota_20261030')
    config['stream_model_requests'] = True
    config.update(simulator_runtime='windows', simulator_service_ports=[8401, 8501, 8601, 8701],
                  common_transport_revision='windows_official_simulator_sse_done_20261030')
    write(root / 'bird/runtime.json', config)
    locked = [ROOT / 'experiments/run_claude_our_formal.py']
    locked += [ROOT / 'experiments' / name for name in ('windows_memory_guard.py', 'eval_quota.py')]
    locked += [ROOT / 'experiments' / name for name in
               ('eval_model_windows.py', 'eval_runtime_amendment.py', 'resume_spider_formal.py', 'resume_bird_formal.py')]
    for directory in (ROOT / 'experiments/spider33', ROOT / 'packages/tableflow-bench/extraction/src/extraction'):
        locked += list(directory.rglob('*.py'))
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    locked += [scripts / name for name in ('run_spider2_module_paired.py', 'run_spider2_module_trial.py', 'run_extraction_baseline.py')]
    lock = {str(p.relative_to(ROOT).as_posix()): digest(p) for p in locked}
    write(root / 'runtime_lock.json', lock)
    plan = {'created_utc': now(), 'model': common.MODEL, 'backend': 'our', 'replicate': 1,
        'benchmarks': {'bird': {'mode': 'a-interact', 'tasks': 300, 'manifest_sha256': digest(root / 'bird_source/manifest.json')},
                       'spider': {'tasks': 67, 'official_manifest_tasks': 68, 'missing_source': ['gitcoin001'],
                                  'manifest_sha256': digest(public), 'task_ids': tasks}},
        'spider_profile': '52-profile enhanced Entry; legacy bounded repair; public worklist, supplied-calculation/ordering context',
        'bird_profile': 'Current product InteractiveSQLAgent, legal official tools, external-feedback repair and semantic contract',
        'recent_adaptive_evidence_experiment_enabled': False, 'shared_model_steps_per_task': 20,
        'historical_answers_reused': False, 'spider_automatic_paid_retry': False, 'bird_maximum_infra_retry': 1,
        'workers': {'spider': 4, 'bird': 4}, 'opening_quota': budget_opening,
        'actual_preparation_quota': opening, 'shared_budget_origin': str(budget_origin) if budget_origin else None,
        'streaming_transport': True, 'model_prompts_and_output_limits_unchanged': True,
        'simulator_runtime': 'windows_same_official_source',
        'continuation_from': str(continue_from) if continue_from else None,
        'spider_prior_valid_retained': len(retained), 'spider_pending': len(tasks) - len(retained),
        'observed_stop_usd': 100, 'reserve_usd': 20, 'quota_poll_interval_seconds': 120,
        'scorer_policy': 'Original benchmark matcher; disclosed existing PostgreSQL connection/operator compatibility layer retained.',
        'source_snapshot': str(snapshot / 'source'), 'coordinator_sha256': digest(Path(__file__)),
        'runtime_lock_sha256': digest(root / 'runtime_lock.json')}
    write(root / 'manifest.json', plan)
    shutil.copy2(__file__, root / 'controller_snapshot.py')
    write(root / 'progress.json', {'state': 'prepared', 'updated_utc': now(), 'model_calls': 0})
    return plan


def bird_quota(root):
    q = cached_quota(root)
    return {**q, 'time_utc': read(quota_file(root))['checked_utc'], 'available_units': q['total_available'],
            'available_usd': q['total_available'] / 500000}


def worker(root, kind):
    common.credentials()
    os.environ.update(EXTRACTION_DEV_STREAM_TRANSPORT='1', EXTRACTION_DEV_CAPTURE_REQUESTS='1')
    if kind == 'bird':
        sys.path.insert(0, str(root / 'bird/runtime'))
        import run_comparison as bird
        bird.quota = lambda: bird_quota(root)
        bird.run(root / 'bird', read(root / 'bird/runtime.json'))
        return
    sys.path.insert(0, str(ROOT / 'experiments/spider33'))
    import run_ordering_queue as wrapper
    wrapper.configure()
    wrapper.queue.quota_snapshot = lambda base, key: cached_quota(root)
    source = root / 'stable_profile_r1/source'
    sys.argv = ['run_ordering_queue', '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'),
        '--output', str(root / 'spider'), '--control-source', str(source), '--enhanced-source', str(source),
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), '--workers', '4',
        '--job-selection-json', str(root / 'spider_jobs.json'), '--model', common.MODEL,
        '--runtime-lock-json', str(root / 'runtime_lock.json'), '--dispatch-stop-file', str(root / 'dispatch-stop.json'),
        '--max-model-steps', '20', '--module-max-output-tokens', '8192',
        '--module-request-timeout-seconds', '600', '--project-request-timeout-seconds', '600',
        '--module-candidate-mode', 'off', '--module-quality-preset', 'profile', '--module-plan-mode', 'model',
        '--module-generation-mode', 'contract_first', '--module-project-strategy', 'public_worklist_first',
        '--module-context-mode', 'task_relevant', '--module-input-mode', 'logical',
        '--module-provided-relation-mode', 'initial_snapshot', '--provided-completion-mode', 'all_missing',
        '--scorer-timeout-seconds', '360', '--gold-self-match-timeout-seconds', '900', '--watchdog-seconds', '1800',
        '--minimum-remaining-quota', '10000000', '--maximum-spend-quota', '50000000',
        '--quota-check-interval-seconds', '120', '--run-models']
    wrapper.queue.main()


def run(root):
    plan = read(root / 'manifest.json')
    if digest(Path(__file__)) != plan['coordinator_sha256'] or read(root / 'progress.json')['state'] != 'prepared':
        raise ValueError('Only a fresh, frozen, prepared queue may start.')
    common.credentials()
    cached = read(quota_file(root))
    if (datetime.now(timezone.utc) - datetime.fromisoformat(cached['checked_utc'])).total_seconds() >= 120:
        write(quota_file(root), {'verified': True, 'checked_utc': now(), 'quota': query_quota()})
    children = {}
    kinds = plan.get('active_benchmarks', ['spider', 'bird'])
    if not kinds or len(set(kinds)) != len(kinds) or not set(kinds) <= {'spider', 'bird'}:
        raise ValueError('Explicit nonempty unique benchmark subset required.')
    for kind in kinds:
        log = (root / (kind + '.controller.log')).open('wb')
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--output', str(root), '--worker', kind],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1'})
        log.close()
        children[kind] = proc
    checked = time.monotonic()
    failures = 0
    interval = 120
    write(root / 'coordinator_pid.json', {'pid': os.getpid(), 'children': {k: p.pid for k, p in children.items()}})
    while any(proc.poll() is None for proc in children.values()):
        if time.monotonic() - checked >= interval:
            try:
                q = query_quota()
                write(quota_file(root), {'verified': True, 'checked_utc': now(), 'quota': q})
                failures, interval = 0, 120
                spent = spent_usd(plan['opening_quota'], q)
                if spent >= plan['observed_stop_usd'] or q['total_available'] <= plan['reserve_usd'] * 500000:
                    write(root / 'dispatch-stop.json', {'reason': 'shared_budget_or_reserve', 'time_utc': now()})
            except Exception as error:
                response = getattr(error, 'response', None)
                failures += 1
                try:
                    interval = max(120, int(response.headers.get('retry-after', '120'))) if response is not None else 120
                except ValueError:
                    interval = 120
                old = read(quota_file(root))
                write(quota_file(root), {**old, 'verified': False, 'http_status': getattr(response, 'status_code', None)})
                if failures >= 3 or getattr(response, 'status_code', None) in (401, 402, 403):
                    write(root / 'dispatch-stop.json', {'reason': 'shared_quota_unverified', 'time_utc': now()})
            checked = time.monotonic()
        if (root / 'dispatch-stop.json').exists() and not (root / 'bird/dispatch-stop.json').exists():
            write(root / 'bird/dispatch-stop.json', read(root / 'dispatch-stop.json'))
        status = {k: {'pid': p.pid, 'running': p.poll() is None, 'exit_code': p.poll()} for k, p in children.items()}
        write(root / 'progress.json', {'state': 'running', 'updated_utc': now(), 'children': status,
            'quota': read(quota_file(root)), 'stop_requested': (root / 'dispatch-stop.json').exists()})
        time.sleep(5)
    write(root / 'progress.json', {'state': 'controllers_closed', 'updated_utc': now(),
        'children': {k: {'pid': p.pid, 'exit_code': p.returncode} for k, p in children.items()},
        'quota': read(quota_file(root)), 'note': 'Inspect each benchmark state; closed does not imply every task valid.'})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--worker', choices=['bird', 'spider'])
    parser.add_argument('--shared-budget-origin', type=Path)
    parser.add_argument('--continue-from', type=Path)
    args = parser.parse_args()
    root = args.output.resolve()
    if args.prepare_only:
        plan = prepare(root, args.shared_budget_origin.resolve() if args.shared_budget_origin else None,
                       args.continue_from.resolve() if args.continue_from else None)
        print(json.dumps({'prepared': True, 'tasks': {'spider': 67, 'bird': 300},
                          'model_calls': 0, 'available_usd': plan['opening_quota']['total_available'] / 500000}))
    elif args.worker:
        worker(root, args.worker)
    else:
        run(root)
