"""One blinded, bounded selection pass over existing paired artifacts.

Preparation and selection never load score labels. Only the final reporting
function joins frozen choices with old labels; no SQL is generated or rerun.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import runpy
import sys
import threading
import time
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from tableflow.extraction.core.portfolio_selection import ExtractionCandidate, select_extraction_candidate
from extraction.spider2_dbt.module_adapter import public_project_context

LOCK = threading.Lock()
MAX_REQUESTS = 62
MAX_SPEND_USD = 2
MAX_PACKET_CHARACTERS = 96000


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2)
    key = os.environ.get('BIRD_API_KEY')
    if key:
        text = text.replace(key, '[REDACTED]')
    path.write_text(text, encoding='utf-8')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def collect_artifacts(trial):
    artifacts, sources = {}, {}
    decisions = trial / 'module-artifacts/project_decisions.jsonl'
    if decisions.is_file():
        sources[str(decisions)] = digest(decisions)
        for line in decisions.read_text(encoding='utf-8').splitlines():
            decision = json.loads(line)['decision']
            args = decision.get('arguments') or {}
            if decision.get('action') != 'write_file':
                continue
            name = str(args.get('path', '')).replace('\\', '/')
            path = PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or ':' in name:
                raise ValueError('Unsafe archived edit path.')
            if path.suffix.lower() in {'.sql', '.yml', '.yaml'}:
                artifacts[name] = str(args.get('content') or '')
    folder = trial / 'module-artifacts/sql'
    for path in sorted(folder.rglob('*.sql')):
        if not path.resolve().is_relative_to(folder.resolve()):
            raise ValueError('Archived SQL escapes artifact folder.')
        artifacts[path.relative_to(folder).as_posix()] = path.read_text(encoding='utf-8')
        sources[str(path)] = digest(path)
    metadata_path = trial / 'submission/results_metadata.jsonl'
    delivered = False
    if metadata_path.is_file():
        sources[str(metadata_path)] = digest(metadata_path)
        rows = [json.loads(line) for line in metadata_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        if not rows:
            return artifacts, False, sources
        if len(rows) != 1:
            raise ValueError('Ambiguous saved submission.')
        item = rows[0]
        folder = trial / 'submission' / item['instance_id']
        db = (folder / item['answer_or_path']).resolve()
        if not db.is_relative_to(folder.resolve()):
            raise ValueError('Candidate database escapes submission.')
        delivered = db.is_file() and db.stat().st_size > 0
    return artifacts, bool(delivered), sources


def prepare(output, report_path):
    # Only route identities/paths are read here; success/score fields are never
    # inspected, serialized or used to order/choose the candidates.
    report = read(report_path)
    grouped = {}
    for row in report['rows']:
        grouped.setdefault(row['task_id'], {})[row['profile']] = Path(row['trial_directory'])
    if len(grouped) != 62 or any(set(pair) != {'control', 'enhanced'} for pair in grouped.values()):
        raise ValueError('This approval covers exactly the established 62 paired tasks.')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    tasks_path = benchmark / 'examples/spider2-dbt.jsonl'
    instructions = {row['instance_id']: row['instruction'] for row in
                    map(json.loads, tasks_path.read_text(encoding='utf-8').splitlines())}
    jobs, provenance = [], {str(tasks_path): digest(tasks_path)}
    for task_id, pair in sorted(grouped.items()):
        # Fixed hash-based order balances route position without score access.
        route_order = ['control', 'enhanced']
        if hashlib.sha256(task_id.encode()).digest()[0] % 2:
            route_order.reverse()
        candidates, mapping = [], {}
        for route, name in zip(route_order, ('A', 'B')):
            trial = pair[route].resolve()
            if not trial.is_relative_to(ROOT):
                raise ValueError('Trial escapes project.')
            artifacts, delivered, sources = collect_artifacts(trial)
            provenance.update(sources)
            mapping[name] = route
            candidates.append({'candidate_id': name, 'artifacts': artifacts, 'delivered': delivered})
        workspace = benchmark / 'examples' / task_id
        context = public_project_context(workspace, {}, objective=instructions[task_id],
                                         context_mode='input_aware', max_characters=12000)
        context['selection_scope'] = (
            'Candidate artifacts are saved edited SQL and YAML/config, not the entire project. '
            'Unchanged files are shared. No gold answer, score, expected row count or reference output '
            'is available. Incomplete context is reason to abstain, not invent a business rule.')
        for relative in context['public_file_inventory']:
            file = (workspace / relative).resolve()
            if not file.is_relative_to(workspace.resolve()):
                raise ValueError('Public context escapes workspace.')
            provenance[str(file)] = digest(file)
        job = {'task_id': task_id, 'question': instructions[task_id],
               'documentation': json.dumps(context, ensure_ascii=False), 'candidates': candidates,
               'preferred_id': next(k for k, v in mapping.items() if v == 'enhanced')}
        packet = output / 'packets' / (task_id + '.json')
        write(packet, job)
        write(output / 'private_route_maps' / (task_id + '.json'), mapping)
        decision = select_extraction_candidate(job['question'], job['documentation'],
            [ExtractionCandidate(**c) for c in candidates], preferred_id=job['preferred_id'],
            maximum_characters=MAX_PACKET_CHARACTERS)
        jobs.append({'task_id': task_id, 'packet': str(packet), 'packet_sha256': digest(packet),
                     'preflight': decision})
    runtime = [Path(__file__), ROOT / 'src/tableflow/extraction/core/portfolio_selection.py',
               ROOT / 'src/tableflow/extraction/core/judge_reply.py',
               SCRIPTS / 'run_extraction_baseline.py', SCRIPTS / 'run_spider2_module_paired.py']
    manifest = {'kind': 'blinded_archived_artifact_selection_not_fresh_generation', 'task_count': len(jobs),
        'maximum_model_requests': MAX_REQUESTS, 'maximum_observed_spend_usd': MAX_SPEND_USD,
        'workers': 4, 'automatic_retries': False, 'generate_or_edit_sql': False,
        'original_formal_results_modified': False, 'score_labels_exposed_to_judge': False,
        'model': 'claude-sonnet-5', 'max_output_tokens': 512, 'max_message_characters': MAX_PACKET_CHARACTERS,
        'request_timeout_seconds': 180, 'report_source': str(report_path), 'report_sha256': digest(report_path),
        'source_hashes': provenance, 'runtime_hashes': {str(p): digest(p) for p in runtime}, 'jobs': jobs}
    write(output / 'experiment_manifest.json', manifest)
    with zipfile.ZipFile(output / 'frozen_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for file in runtime:
            archive.write(file, file.relative_to(ROOT).as_posix())
    return manifest


def execute_job(output, job, model, base, key, journal):
    import requests
    path = Path(job['packet'])
    if digest(path) != job['packet_sha256']:
        raise ValueError('Prepared packet changed before selection.')
    packet = read(path)
    audit = {'task_id': packet['task_id'], 'http_errors': 0, 'unknown_usage': 0}
    def judge(messages):
        attempt = uuid.uuid4().hex
        payload = {'model': model, 'messages': messages, 'temperature': 0, 'max_tokens': 512,
                   'stream': False, 'response_format': {'type': 'json_object'}}
        event = {'attempt_id': attempt, 'task': packet['task_id'], 'requested_model': model,
                 'time_utc': datetime.now(timezone.utc).isoformat(), 'usage_known': False}
        started = time.monotonic()
        with LOCK:
            event['request_snapshot'] = journal.capture_request_payload(output, attempt, payload)
            journal.append_json(output / 'attempt-starts/judge.jsonl', event)
        try:
            with requests.Session() as session:
                session.mount('http://', requests.adapters.HTTPAdapter(max_retries=0))
                session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
                response = session.post(base.rstrip('/') + '/chat/completions', json=payload,
                    headers={'Authorization': 'Bearer ' + key}, timeout=(10, 180), allow_redirects=False)
            event['http_status'] = response.status_code
            body = response.json()
            event.update(usage=body.get('usage'), usage_known=isinstance(body.get('usage'), dict),
                         reported_model=body.get('model'), request_id=response.headers.get('x-request-id') or body.get('id'))
            response.raise_for_status()
            choice = body['choices'][0]
            content = choice['message']['content']
            event['finish_reason'] = choice.get('finish_reason')
            write(output / 'completions' / (packet['task_id'] + '.json'),
                  {'attempt_id': attempt, 'content': content, 'finish_reason': choice.get('finish_reason')})
            if choice.get('finish_reason') == 'length':
                raise ValueError('Truncated judge reply; no retry.')
            return content
        except Exception as exc:
            event['error_type'] = type(exc).__name__
            audit['transport_error'] = type(exc).__name__
            raise
        finally:
            event['elapsed_seconds'] = time.monotonic() - started
            audit['http_errors'] += int(event.get('http_status') != 200)
            audit['unknown_usage'] += int(not event['usage_known'])
            with LOCK:
                journal.append_json(output / 'usage-ledger/judge.jsonl', event)
    started = time.monotonic()
    result = select_extraction_candidate(packet['question'], packet['documentation'],
        [ExtractionCandidate(**c) for c in packet['candidates']], preferred_id=packet['preferred_id'], judge=judge,
        maximum_characters=MAX_PACKET_CHARACTERS)
    result.update(audit, selection_seconds=time.monotonic() - started, packet_sha256=digest(path))
    write(output / 'decisions' / (packet['task_id'] + '.json'), result)
    return result


def score_frozen_choices(output, manifest):
    # This is the only function that reads old correctness labels, AFTER all
    # decisions have been persisted. It cannot dispatch or revise a choice.
    report_path = Path(manifest['report_source'])
    if digest(report_path) != manifest['report_sha256']:
        raise ValueError('Original score report changed.')
    old = read(report_path)
    labels = {(r['task_id'], r['profile']): r['success'] for r in old['rows']}
    rows = []
    for job in manifest['jobs']:
        task = job['task_id']
        path = output / 'decisions' / (task + '.json')
        if not path.is_file():
            continue
        decision = read(path)
        route = read(output / 'private_route_maps' / (task + '.json')).get(decision['candidate_id'])
        rows.append({'task_id': task, 'selected_route': route, 'correct': labels.get((task, route), 0),
            'default_correct': labels[task, 'enhanced'], 'reason': decision['reason'],
            'judge_calls': decision['judge_calls'], 'decision_sha256': digest(path)})
    result = {'kind': manifest['kind'], 'completed': len(rows), 'planned': 62,
        'correct_selected': sum(r['correct'] for r in rows),
        'correct_default_same_tasks': sum(r['default_correct'] for r in rows),
        'rescued': sum(bool(r['correct'] and not r['default_correct']) for r in rows),
        'regressions': sum(bool(not r['correct'] and r['default_correct']) for r in rows),
        'candidate_oracle_coverage': sum(any(labels[task, p] for p in ('control', 'enhanced'))
                                         for task in {r['task_id'] for r in rows}),
        'rows': rows, 'new_generation_score': None, 'promoted_to_default': False}
    write(output / 'selection_report.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--authorized-model-requests', type=int, default=0)
    parser.add_argument('--continue-unattempted-from', type=Path)
    args = parser.parse_args()
    if args.run_models and args.authorized_model_requests != MAX_REQUESTS:
        raise SystemExit('Fresh explicit approval for at most62 one-shot selections is required.')
    output = args.output.resolve()
    if not output.is_relative_to(ROOT / 'runs') or output.exists():
        raise SystemExit('Fresh owned run directory required; no implicit resume/retry.')
    output.mkdir(parents=True)
    report_path = ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'
    manifest = prepare(output, report_path)
    inherited = []
    prior_initial = None
    if args.continue_unattempted_from:
        previous = args.continue_unattempted_from.resolve()
        if not previous.is_relative_to(ROOT / 'runs') or not (previous / 'terminal_audit.json').is_file():
            raise SystemExit('Continuation requires a terminal owned leg, never a live duplicate.')
        old = read(previous / 'experiment_manifest.json')
        if old['kind'] != manifest['kind'] or old['report_sha256'] != manifest['report_sha256']:
            raise SystemExit('Cannot change cohort or original evidence in continuation.')
        old_jobs = {j['task_id']: j for j in old['jobs']}
        for job in manifest['jobs']:
            if job['packet_sha256'] != old_jobs[job['task_id']]['packet_sha256']:
                raise SystemExit('Public packet or candidate changed; no continuation.')
            path = previous / 'decisions' / (job['task_id'] + '.json')
            if path.is_file():
                value = read(path)
                inherited.append(value)
                write(output / 'decisions' / path.name, value)
        quotas = [json.loads(line) for line in (previous / 'quota_checks.jsonl').read_text(encoding='utf-8').splitlines()]
        prior_initial = quotas[0]['quota']
        manifest['continuation_of'] = str(previous)
        manifest['inherited_decisions'] = len(inherited)
        manifest['continuation_policy'] = 'Identical packets; never retry any previously attempted task.'
        write(output / 'experiment_manifest.json', manifest)
    print(json.dumps({'prepared': len(manifest['jobs']), 'run_models': args.run_models}), flush=True)
    if not args.run_models:
        return
    runpy.run_path(str(ROOT / 'config.local.py'))
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    journal = load('portfolio_journal', SCRIPTS / 'run_extraction_baseline.py')
    quota_api = load('portfolio_quota', SCRIPTS / 'run_spider2_module_paired.py')
    def snapshot():
        quota = quota_api.quota_snapshot(base, key)
        journal.append_json(output / 'quota_checks.jsonl',
            {'checked_utc': datetime.now(timezone.utc).isoformat(), 'quota': quota})
        return quota
    fresh_initial = snapshot()
    initial = prior_initial or fresh_initial
    if fresh_initial['total_available'] < 25000000:
        raise SystemExit('PreserveUSD50 account reserve; no paid dispatch.')
    completed, submitted, stop_reason = list(inherited), len(inherited), None
    seen = {r['task_id'] for r in inherited}
    jobs = iter(j for j in manifest['jobs'] if j['task_id'] not in seen)
    consecutive_transport_failures = 0
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            pending = {}
            while True:
                # Quota is observed before each wave; in-flight requests may
                # exceed the stop-dispatch threshold, never silently called free.
                if not pending and submitted < MAX_REQUESTS and stop_reason is None:
                    if not all(digest(Path(p)) == sha for p, sha in manifest['runtime_hashes'].items()):
                        raise RuntimeError('Frozen selection runtime drift.')
                    current = snapshot() if submitted > len(inherited) else fresh_initial
                    if (initial['total_available'] - current['total_available']) / 500000 >= MAX_SPEND_USD:
                        stop_reason = 'observedUSD2_stop_dispatch'
                    elif current['total_available'] < 25000000:
                        stop_reason = 'reserve_reached'
                    else:
                        for _ in range(4):
                            job = next(jobs, None)
                            if job is None:
                                break
                            pending[pool.submit(execute_job, output, job, manifest['model'], base, key, journal)] = job
                            submitted += 1
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    job = pending.pop(future)
                    result = future.result()
                    completed.append(result)
                    if result.get('transport_error') in {'ReadTimeout', 'ConnectTimeout'}:
                        consecutive_transport_failures += 1
                    else:
                        consecutive_transport_failures = 0
                    if consecutive_transport_failures >= 3:
                        stop_reason = 'three_consecutive_transport_failures'
                    if ((result['http_errors'] or result['unknown_usage'])
                            and result.get('transport_error') not in {'ReadTimeout', 'ConnectTimeout'}):
                        stop_reason = 'http_or_unknown_usage_stop_dispatch'
                    write(output / 'progress.json', {'state': 'running', 'completed': len(completed),
                        'planned': 62, 'stop_reason': stop_reason,
                        'model_requests': sum(r['judge_calls'] for r in completed), 'active': len(pending)})
                    print(json.dumps({k: result[k] for k in ('task_id', 'candidate_id', 'reason', 'judge_calls')}), flush=True)
    finally:
        final_error = None
        try:
            final = snapshot()
        except Exception as exc:
            final = None
            final_error = type(exc).__name__
        starts = [json.loads(line) for line in (output / 'attempt-starts/judge.jsonl').read_text(encoding='utf-8').splitlines()] if (output / 'attempt-starts/judge.jsonl').exists() else []
        ends = [json.loads(line) for line in (output / 'usage-ledger/judge.jsonl').read_text(encoding='utf-8').splitlines()] if (output / 'usage-ledger/judge.jsonl').exists() else []
        audit = {'requests_started': len(starts), 'requests_completed': len(ends),
            'unfinished': sorted({r['attempt_id'] for r in starts} - {r['attempt_id'] for r in ends}),
            'http_errors': sum(r.get('http_status') != 200 for r in ends),
            'unknown_usage': sum(not r.get('usage_known') for r in ends),
            'runtime_unchanged': all(digest(Path(p)) == sha for p, sha in manifest['runtime_hashes'].items()),
            'observed_account_delta_usd': (initial['total_available']-final['total_available'])/500000 if final else None,
            'last_observed_balance_usd': final['total_available']/500000 if final else None,
            'quota_error': final_error, 'stop_reason': stop_reason, 'grant_closed': True,
            'inherited_decisions': len(inherited), 'new_decisions': len(completed)-len(inherited),
            'account_delta_includes_prior_leg': bool(prior_initial)}
        write(output / 'terminal_audit.json', audit)
        score = score_frozen_choices(output, manifest)
        write(output / 'progress.json', {'state': 'completed' if len(completed) == 62 else 'stopped',
            'completed': len(completed), 'planned': 62, **audit})
        print(json.dumps({k: score[k] for k in ('completed', 'correct_selected', 'correct_default_same_tasks', 'rescued', 'regressions')}), flush=True)
        print(json.dumps(audit), flush=True)


if __name__ == '__main__':
    main()
