"""Independent CLI reconstruction of missing GPT Spider R1, not recovered original scores."""

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'experiments'),
                str(ROOT / 'experiments/bird_interact'),
                str(ROOT / 'packages/tableflow-bench/extraction/src')]

import run_claude_our_formal as formal
from eval_model_windows import attach_evidence, observed_plan_spend
from runtime_common import AccountedTransport, audit, read, write
from probe_cli_step_budget import bridge_response

BACKENDS = ('claude-code', 'codex')


def fingerprints():
    bench = ROOT / 'packages/tableflow-bench/extraction/src/extraction'
    paths = [Path(__file__), ROOT / 'experiments/bird_interact/runtime_common.py',
             ROOT / 'experiments/bird_interact/probe_cli_step_budget.py',
             ROOT / 'experiments/windows_memory_guard.py', ROOT / 'experiments/eval_model_windows.py',
             *[bench / 'spider2_dbt' / (name + '.py') for name in ('runner', 'resources', 'score', 'models', 'preflight')],
             *[bench / 'bird_interact' / (name + '.py') for name in
               ('step_budget', 'claude_messages_bridge', 'codex_responses_bridge')]]
    return {p.relative_to(ROOT).as_posix(): formal.digest(p) for p in paths}


def original_plan(evidence_path):
    evidence = read(evidence_path)
    if (evidence['model'] != 'gpt-5.6-terra' or evidence['authorized_stop_account_units'] != 350
            or evidence['physical_reserve_account_units'] != 20):
        raise ValueError('This reconstruction retains the existing GPT model-cycle authorization.')
    return attach_evidence({'model': evidence['model'], 'opening_quota': evidence['original_opening_quota'],
                            'observed_stop_usd': 350, 'reserve_usd': 20}, evidence_path)


def admitted(plan, snapshot):
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(snapshot['checked_utc'])).total_seconds()
    if (snapshot.get('verified') is not True or not 0 <= age <= 90
            or observed_plan_spend(plan, snapshot['quota']) >= plan['observed_stop_usd']
            or snapshot['quota']['total_available'] <= plan['reserve_usd'] * 500000):
        raise RuntimeError('Original GPT cumulative budget, reserve or fresh quota verification blocks dispatch.')


def prepare(output, origin, evidence, claude, codex, previous=None, tool_proof=None, failed_projection=None):
    from extraction.spider2_dbt.preflight import load_tasks
    if output.exists():
        raise ValueError('A fresh reconstruction output is required.')
    plan = original_plan(evidence)
    old = read(origin / 'manifest.json')
    if old['model'] != plan['model'] or old['opening_quota'] != plan['opening_quota']:
        raise ValueError('The cohort source and accounting must retain the same original GPT origin.')
    root = ROOT / 'external/spider2-upstream/spider2-dbt'
    public = root / 'examples/spider2-dbt.jsonl'
    cohort = old['benchmarks']['spider']['task_ids']
    tasks = {task.instance_id for task in load_tasks(public)}
    if len(cohort) != 67 or len(set(cohort)) != 67 or not set(cohort) <= tasks:
        raise ValueError('Exactly the historical fixed 67-task public cohort is required.')
    if formal.digest(public) != old['benchmarks']['spider']['manifest_sha256']:
        raise ValueError('Historical public task manifest changed.')
    binaries = {}
    for backend, path, expected in [('claude-code', claude, '2.1.226'), ('codex', codex, '0.147.0')]:
        path = path.resolve(strict=True)
        version = subprocess.run([str(path), '--version'], capture_output=True, text=True,
                                 encoding='utf-8', timeout=30, check=True).stdout.strip()
        if expected not in version:
            raise ValueError('The recovered fixed CLI version is required.')
        binaries[backend] = {'path': str(path), 'version': version, 'sha256': formal.digest(path)}
    retained, superseded, proof_reference = [], [], None
    if previous:
        import psutil
        if read(previous / 'progress.json')['state'] != 'closed':
            raise ValueError('A previous controller must be terminal before a new continuation.')
        owner = read(previous / 'owner.json')['pid']
        if psutil.pid_exists(owner) and previous.name in ' '.join(psutil.Process(owner).cmdline()):
            raise ValueError('Previous controller is still alive.')
        proof = read(tool_proof)
        proof_manifest = read(tool_proof.parent / 'manifest.json')
        failed = read(failed_projection)
        if (proof.get('successful') is not True or proof.get('model_calls_by_settler') != 0
                or formal.digest(tool_proof.parent / 'manifest.json') != proof['manifest_sha256']
                or proof_manifest['cli']['sha256'] != binaries['codex']['sha256']
                or proof_manifest.get('explicit_local_catalog') is not True or failed.get('tools')
                or proof_manifest['source_manifest_sha256'] != formal.digest(previous / 'manifest.json')):
            raise ValueError('An unchanged CLI and witnessed missing-tool/corrected-tool diagnostic are required.')
        old_finished = read(previous / 'finished.json')
        for row in old_finished:
            path = previous / 'jobs' / row['job_id'] / 'summary.json'
            if row['summary_sha256'] != formal.digest(path):
                raise ValueError('Previous result changed after closure.')
            if row.get('backend') == 'claude-code' and row.get('quality_valid'):
                retained.append({**row, 'retained_from': str(path), 'retained_source_sha256': formal.digest(path)})
            elif row.get('backend') == 'codex':
                superseded.append({'job_id': row['job_id'], 'original_summary_sha256': formal.digest(path),
                    'reason': 'Superseded harness configuration with missing workspace tools; not a normal wrong-answer retry.'})
            else:
                raise ValueError('Unexpected previous failure; review before admitting any automatic retry.')
        proof_reference = {'path': str(tool_proof), 'sha256': formal.digest(tool_proof),
                           'failed_projection_sha256': formal.digest(failed_projection)}
    dbt = (ROOT / '.venv-spider-dbt/Scripts/dbt.exe').resolve(strict=True)
    formal.common.credentials()
    snapshot = {'verified': True, 'checked_utc': formal.now(), 'quota': formal.query_quota()}
    admitted(plan, snapshot)
    output.mkdir(parents=True)
    plan.update(kind='independent_missing_baseline_reconstruction_not_original_r1',
        created_utc=formal.now(), output=str(output), origin_manifest_sha256=formal.digest(origin / 'manifest.json'),
        dataset_root=str(root), data_path=str(public), data_sha256=formal.digest(public),
        task_ids=cohort, backends=list(BACKENDS), cli=binaries, dbt_executable=str(dbt),
        dbt_executable_sha256=formal.digest(dbt), runtime_sha256=fingerprints(),
        maximum_actual_model_requests_per_task=20, completion_grace_requests=0,
        workers=4, initial_gate_jobs=[backend + '__' + cohort[0] for backend in BACKENDS
                                    if not any(row['job_id'] == backend + '__' + cohort[0] for row in retained)],
        infrastructure_watchdog_seconds=1800, process_tree_memory_mib=8192,
        scorer_timeout_seconds=360, historical_scores_changed=False, automatic_paid_retry=False,
        inference_started=False, preparation_quota=snapshot['quota'],
        retained_valid_results=retained, superseded_harness_attempts=superseded,
        continuation_from=str(previous) if previous else None, native_tool_probe=proof_reference,
        comparison_limits=[
            'Independent reconstruction after missing archives, not recovered original R1.',
            'Current corrected bridges; pinned Claude Code 2.1.226 and Codex 0.147.0.',
            'Explicit local native-tool model catalog; original Codex automatic-review workspace-write policy retained.',
            'All actual upstream calls, including CLI approval/reasoning and Our internal repair calls, consume the same 20-call ceiling.',
            'Legacy CLI edit-and-materialize contract; unchanged initial databases are not auto-submitted.',
            'Latest Our separately permits declared provided-input reuse; this is not a fully matched causal comparison.',
            'No web/MCP/desktop plugins; same public project and official scorer; no historical answers.',
            'CLI workspace restrictions are prompt/CLI policy, not an OS-enforced filesystem sandbox.',
            'Memory, transport and scorer failures remain unscored; no retry of valid wrong answers.',
        ])
    write(output / 'manifest.json', plan)
    write(output / 'shared_quota.json', snapshot)
    write(output / 'progress.json', {'state': 'prepared', 'finished': 0, 'total': 134})
    print(json.dumps({'state': 'prepared', 'jobs': 134,
                      'remaining_original_allowance': 350 - observed_plan_spend(plan, snapshot['quota'])}), flush=True)


def reference_check(plan, directory, task):
    from extraction.spider2_dbt.score import score_submission_isolated
    root = Path(plan['dataset_root'])
    metadata = root / 'evaluation_suite/gold/spider2_eval.jsonl'
    gold = next((json.loads(line) for line in metadata.read_text(encoding='utf-8').splitlines()
                 if json.loads(line)['instance_id'] == task), None)
    if not gold:
        return {'ready': False, 'reason': 'official_evaluation_metadata_missing'}
    evaluations = gold.get('evaluation')
    evaluations = evaluations if isinstance(evaluations, list) else [evaluations]
    databases = [root / 'evaluation_suite/gold' / task / item['parameters']['gold'] for item in evaluations]
    if any(not p.is_file() for p in databases):
        return {'ready': False, 'reason': 'official_gold_database_missing'}
    reference = directory / 'reference-check'
    reference.mkdir()
    # This private offline scorer index is never placed in the agent workspace.
    write(reference / 'source.json', {'official_metadata_sha256': formal.digest(metadata),
                                     'gold_sha256': [formal.digest(p) for p in databases]})
    (reference / 'results_metadata.jsonl').write_text(json.dumps({'instance_id': task,
        'answer_type': 'file', 'answer_or_path': str(databases[0].resolve())}) + '\n', encoding='utf-8')
    result = score_submission_isolated(spider2_dbt_root=root, submission_dir=reference,
                                      candidate_timeout_seconds=plan['scorer_timeout_seconds'])
    write(reference / 'score.json', result)
    return {'ready': result['correct'] == 1 and not any(r['error'] for r in result['rows']),
            'reason': None if result['correct'] == 1 else 'official_gold_self_match_failed', 'score': result}


def worker(output, backend, task):
    import httpx
    import uvicorn
    from extraction.bird_interact import claude_messages_bridge, codex_responses_bridge
    from extraction.spider2_dbt import runner
    from extraction.spider2_dbt.score import score_submission_isolated
    plan = read(output / 'manifest.json')
    if (backend not in plan['backends'] or task not in plan['task_ids']
            or fingerprints() != plan['runtime_sha256']):
        raise ValueError('Frozen reconstruction runtime or job identity changed.')
    directory = output / 'jobs' / (backend + '__' + task)
    if not directory.is_dir() or (directory / 'worker-started.json').exists():
        raise ValueError('Only one worker admission per job; no automatic retry.')
    write(directory / 'worker-started.json', {'pid': os.getpid(), 'started_utc': formal.now()})
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    reference = reference_check(plan, directory, task)
    write(directory / 'reference_preflight.json', reference)
    if not reference['ready']:
        write(directory / 'summary.json', {'backend': backend, 'task_id': task, 'state': 'reference_blocked',
                                          'quality_valid': False, 'model_calls': 0, 'reason': reference['reason']})
        return
    binary = plan['cli'][backend]
    if (formal.digest(Path(binary['path'])) != binary['sha256']
            or formal.digest(Path(plan['data_path'])) != plan['data_sha256']):
        raise ValueError('Pinned CLI or task manifest changed.')
    formal.common.credentials()
    base, key = os.environ['BIRD_API_BASE'].rstrip('/'), os.environ['BIRD_API_KEY']
    transport = AccountedTransport(directory / 'agent', output, base, key, backend, 20, task,
                                   'independent_cli_reconstruction', capture_responses=True)

    class AccountedClient(httpx.AsyncClient):
        async def post(self, url, *args, **kwargs):
            if str(url) != base + '/chat/completions':
                raise ValueError('Only the configured upstream completion endpoint is admitted.')
            if transport.used >= 20:
                return httpx.Response(400, json={'error': {'type': 'invalid_request_error',
                    'code': 'model_request_budget_exhausted', 'message': 'Actual task model-call limit reached.'}},
                    request=httpx.Request('POST', str(url)))
            admitted(plan, read(output / 'shared_quota.json'))
            response = await asyncio.to_thread(transport.call, kwargs['json'], timeout=600)
            return bridge_response(response, url)

    bridge = codex_responses_bridge if backend == 'codex' else claude_messages_bridge
    bridge.httpx.AsyncClient = AccountedClient
    options = {'inject_bird_functions': False, 'enable_workspace_tools': True} if backend == 'codex' else {}
    app = bridge.create_app(upstream_base=base, api_key=key, allowed_models=[plan['model']], **options)
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        if not thread.is_alive():
            raise RuntimeError('Local workspace bridge did not start.')
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError('Local workspace bridge startup guard expired.')
    cli_base = f'http://127.0.0.1:{listener.getsockname()[1]}/v1'
    for name in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'TEMP', 'TMP'):
        home = directory / name.lower()
        home.mkdir(exist_ok=True)
        os.environ[name] = str(home)
    os.environ.update(NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost',
                      PATH=str(Path(plan['dbt_executable']).parent) + os.pathsep + os.environ['PATH'])
    for name in ('TABLEFLOW_USAGE_LEDGER', 'SPIDER2_DBT_CLAUDE_API_BASE', 'SPIDER2_DBT_CODEX_API_BASE'):
        os.environ.pop(name, None)
    # The isolated Python transport retains the gateway secret. Native command
    # tools receive only the per-task local bridge token installed by the runner.
    os.environ.pop('BIRD_API_KEY', None)
    factory = runner.codex_generator if backend == 'codex' else runner.claude_code_generator
    options = {}
    if backend == 'codex':
        catalog = runner.write_codex_workspace_catalog(directory / 'workspace-model-catalog.json', model=plan['model'])
        options = {'workspace_catalog_path': catalog}
    generator = factory(model=plan['model'], api_base=cli_base, api_key='unused-local-session',
                        dbt_executable=plan['dbt_executable'], max_turns=20, timeout_seconds=1800, **options)
    generator.executable = binary['path']
    generator.runtime_metadata['cli'] = binary['path']
    if backend == 'claude-code':
        generator.command_args = (*generator.command_args, '--bare', '--strict-mcp-config',
                                  '--tools', 'Bash,Read,Edit,Write,Glob,Grep')
    original_run = generator.run

    def audited_run(task, *, workspace):
        before = runner._snapshot(workspace, include_databases=False)
        try:
            return original_run(task, workspace=workspace)
        finally:
            after = runner._snapshot(workspace, include_databases=False)
            retained = []
            for relative in sorted(after):
                path = workspace / relative
                if (after[relative] != before.get(relative) and path.suffix.lower() in ('.sql', '.yml', '.yaml', '.py')
                        and path.stat().st_size <= 2 * 1024 * 1024):
                    target = directory / 'agent-edits' / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)
                    retained.append({'path': relative, 'sha256': formal.digest(target)})
            write(directory / 'retained_edits.json', retained)
    generator.run = audited_run
    original_popen = subprocess.Popen
    class CapturedPopen(original_popen):
        def communicate(self, *args, **kwargs):
            result = super().communicate(*args, **kwargs)
            command = self.args
            if command and isinstance(command, list) and command[0] == binary['path']:
                for name, value in zip(('cli.stdout.jsonl', 'cli.stderr.log'), result):
                    if isinstance(value, str):
                        (directory / name).write_text(value, encoding='utf-8')
            return result
    subprocess.Popen = CapturedPopen
    try:
        records = runner.run_tasks(data_path=plan['data_path'], spider2_dbt_root=plan['dataset_root'],
            task_ids=[task], generator=generator, output_path=directory / 'records.jsonl',
            run_id='independent-reconstruction-20261108', submission_dir=directory / 'submission',
            resume=False, max_infra_retries=0)
        record = records[0].to_dict()
        runner.write_submission_metadata(records, directory / 'submission')
    finally:
        subprocess.Popen = original_popen
        server.should_exit = True
        thread.join(620)
        listener.close()
    accounting = audit(directory)
    if thread.is_alive() or accounting['unclosed'] or accounting['unknown_usage'] or accounting['http_errors']:
        record['error_class'] = 'infra_failure'
    write(directory / 'record.json', record)
    score = score_submission_isolated(spider2_dbt_root=plan['dataset_root'],
        submission_dir=directory / 'submission', candidate_timeout_seconds=plan['scorer_timeout_seconds'])
    write(directory / 'score.json', score)
    quality_valid = (record['error_class'] != 'infra_failure' and not any(r['error'] for r in score['rows']))
    write(directory / 'summary.json', {'backend': backend, 'task_id': task, 'state': 'closed',
        'quality_valid': quality_valid, 'record': record, 'score': score, 'accounting': accounting,
        'model_calls': accounting['starts'], 'historical_results_changed': False})
    print(json.dumps({'backend': backend, 'task_id': task, 'model_calls': accounting['starts'],
                      'submitted': score['submitted'], 'correct': score['correct'], 'quality_valid': quality_valid}), flush=True)


def gate_ok(summary):
    accounting = summary.get('accounting') or {}
    return (summary.get('state') == 'closed' and summary.get('quality_valid') is True
            and 0 < summary.get('model_calls', 0) <= 20
            and accounting.get('unknown_usage') == 0 and accounting.get('unclosed') == 0
            and summary.get('record', {}).get('changed_files')
            and summary.get('score', {}).get('submitted') == 1)


def run(output):
    if (output / 'owner.json').exists():
        raise ValueError('A previously started controller is not silently restarted.')
    plan = read(output / 'manifest.json')
    if plan['runtime_sha256'] != fingerprints():
        raise ValueError('Frozen reconstruction source changed before dispatch.')
    formal.common.credentials()
    write(output / 'owner.json', {'pid': os.getpid(), 'started_utc': formal.now()})
    finished = list(plan.get('retained_valid_results') or [])
    done = {row['job_id'] for row in finished}
    jobs = [(backend, task) for task in plan['task_ids'] for backend in BACKENDS
            if backend + '__' + task not in done]
    active, stop = [], None
    checked = 0
    while jobs or active:
        if time.monotonic() - checked >= 30:
            try:
                snapshot = {'verified': True, 'checked_utc': formal.now(), 'quota': formal.query_quota()}
                admitted(plan, snapshot)
                write(output / 'shared_quota.json', snapshot)
            except Exception as exc:
                stop = 'quota_or_original_budget_' + type(exc).__name__
                write(output / 'dispatch-stop.json', {'reason': stop, 'checked_utc': formal.now()})
            checked = time.monotonic()
        if (output / 'dispatch-stop.json').exists():
            stop = stop or read(output / 'dispatch-stop.json').get('reason', 'dispatch_stop')
        gate_finished = [row for row in finished if row['job_id'] in plan['initial_gate_jobs']]
        if len(gate_finished) == len(plan['initial_gate_jobs']) and not all(row['gate_ok'] for row in gate_finished):
            stop = stop or 'first_real_delivery_gate_requires_review'
        ready = len(gate_finished) == len(plan['initial_gate_jobs']) and all(row['gate_ok'] for row in gate_finished)
        capacity = plan['workers'] if ready else 2
        while not stop and jobs and len(active) < capacity:
            backend, task = jobs[0]
            identity = backend + '__' + task
            if not ready and identity not in plan['initial_gate_jobs']:
                break
            jobs.pop(0)
            directory = output / 'jobs' / identity
            directory.mkdir(parents=True, exist_ok=False)
            log = (directory / 'worker.log').open('wb')
            command = [sys.executable, str(ROOT / 'experiments/windows_memory_guard.py'),
                '--result', str(directory / 'memory_guard.json'), '--limit-mib', '8192', '--',
                sys.executable, str(Path(__file__).resolve()), '--output', str(output),
                '--worker', backend, '--task-id', task]
            proc = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            active.append({'process': proc, 'job_id': identity, 'log': log, 'started': time.monotonic(),
                           'directory': directory})
        for item in list(active):
            proc = item['process']
            if proc.poll() is None and time.monotonic() - item['started'] >= 2400:
                subprocess.run(['taskkill.exe', '/PID', str(proc.pid), '/T', '/F'], capture_output=True, check=False)
            if proc.poll() is None:
                continue
            item['log'].close()
            active.remove(item)
            path = item['directory'] / 'summary.json'
            summary = read(path) if path.is_file() else {'state': 'worker_exited_without_summary',
                                                        'quality_valid': False, 'exit_code': proc.returncode}
            finished.append({'job_id': item['job_id'], 'summary_sha256': formal.digest(path) if path.is_file() else None,
                             'gate_ok': bool(gate_ok(summary)), **summary})
            write(output / 'finished.json', finished)
        write(output / 'progress.json', {'state': 'draining' if stop else 'running', 'stop_reason': stop,
            'checked_utc': formal.now(), 'finished': len(finished), 'total': 134,
            'initial_gate_passed': ready, 'active': [{'job_id': i['job_id'], 'pid': i['process'].pid} for i in active],
            'remaining_unscheduled': len(jobs)})
        if stop and not active:
            break
        time.sleep(1)
    closing = formal.query_quota()
    write(output / 'closing.json', {'closing_quota': closing, 'closed_utc': formal.now(),
        'model_cycle_station_units': observed_plan_spend(plan, closing), 'remaining_unscheduled': len(jobs),
        'stop_reason': stop, 'historical_scores_changed': False})
    write(output / 'progress.json', {'state': 'closed', 'finished': len(finished), 'total': 134,
        'stop_reason': stop, 'remaining_unscheduled': len(jobs), 'checked_utc': formal.now()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--origin', type=Path)
    parser.add_argument('--accounting-evidence', type=Path)
    parser.add_argument('--claude-executable', type=Path)
    parser.add_argument('--codex-executable', type=Path)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--worker', choices=BACKENDS)
    parser.add_argument('--task-id')
    parser.add_argument('--continue-from', type=Path)
    parser.add_argument('--tool-proof', type=Path)
    parser.add_argument('--failed-projection', type=Path)
    args = parser.parse_args()
    if args.prepare_only:
        prepare(args.output.resolve(), args.origin.resolve(), args.accounting_evidence.resolve(),
                args.claude_executable, args.codex_executable,
                args.continue_from.resolve() if args.continue_from else None,
                args.tool_proof.resolve() if args.tool_proof else None,
                args.failed_projection.resolve() if args.failed_projection else None)
    elif args.worker:
        worker(args.output.resolve(), args.worker, args.task_id)
    else:
        run(args.output.resolve())
