"""Four one-shot, evidence-enriched selection diagnostics; no SQL generation.

Cases were chosen because of earlier selector failures, so this is NOT an
unbiased benchmark. Prepare offline first, then use --run-models explicitly.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import time
from unittest.mock import patch
import zipfile
import sqlglot

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
import run_portfolio_selection as portfolio
from tableflow.extraction.core.candidate_observations import observe_candidate_database, sql_source_relations
from tableflow.extraction.core.portfolio_selection import ExtractionCandidate, select_extraction_candidate

TASKS = ('shopify002', 'xero001', 'quickbooks003', 'marketo001')


def child(root, relative):
    file = (root / relative).resolve()
    if not file.is_relative_to(root.resolve()):
        raise ValueError('Evidence path escaped its owner.')
    return file


def evidence(trial, task):
    artifacts, delivered, source_hashes = portfolio.collect_artifacts(trial)
    summary_file = trial / 'summary.json'
    source_hashes[str(summary_file)] = portfolio.digest(summary_file)
    calls = portfolio.read(summary_file)['record']['metadata'].get('extraction_module_calls') or []
    last_calls = {call['model_path'].replace('\\', '/'): call for call in calls}
    required = {name: call.get('module_request', {}).get('required_columns') or [] for name, call in last_calls.items()}
    # Older archives have no complete API packet. Do not invent output contracts.
    required = {name: value for name, value in required.items() if value}
    observations = {'status': 'not_delivered', 'model_calls': 0}
    if delivered:
        rows = [json.loads(line) for line in (trial / 'submission/results_metadata.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
        if len(rows) != 1 or rows[0]['instance_id'] != task:
            raise ValueError('Ambiguous candidate identity.')
        database = child(trial / 'submission' / task, rows[0]['answer_or_path'])
        source_hashes[str(database)] = portfolio.digest(database)
        observations = observe_candidate_database(database, artifacts, required_by_model=required,
            maximum_relations=4, count_timeout_seconds=2, maximum_characters=14000)
    relevant = set()
    for name, sql in artifacts.items():
        if name.endswith('.sql'):
            try:
                refs, _ = sql_source_relations(sql)
                relevant.update(name for _, _, name in refs)
            except (ValueError, sqlglot.errors.SqlglotError):
                pass
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task
    definitions, unavailable, used = [], [], 0
    catalog = {}
    for call in last_calls.values():
        for row in (call.get('dependency_context') or {}).get('files') or []:
            catalog[(row['name'], row['path'])] = row
    for (name, relative), row in sorted(catalog.items(), key=lambda item: (item[0][0] not in relevant, item[0])):
        file = child(public, relative)
        if not file.is_file() or portfolio.digest(file) != row['sha256']:
            unavailable.append({'name': name, 'reason': 'public_definition_not_hash_verified'})
            continue
        sql = file.read_text(encoding='utf-8', errors='strict')
        if len(sql) > 3000 or used + len(sql) > 8000:
            unavailable.append({'name': name, 'reason': 'complete_definition_exceeds_evidence_budget'})
            continue
        source_hashes[str(file)] = row['sha256']
        definitions.append({'name': name, 'public_path': relative, 'sql': sql, 'sha256': row['sha256'],
                            'scope': 'Complete public file matches the recorded dependency hash; not a correctness certificate.'})
        used += len(sql)
    return {'final_saved_database_observations': observations, 'verified_public_upstream_definitions': definitions,
            'unavailable_upstream_definitions': unavailable,
            'scope': 'Observations are from the final saved candidate, not guaranteed invocation-time inputs. '
                     'A complex query or an explicit join is not inherently better than a projection from '
                     'an already prepared upstream relation. Missing context calls for abstention.'}, source_hashes


def prepare(output):
    previous = ROOT / 'runs/spider33_20261022/portfolio_blind_paid_r2'
    old = portfolio.read(previous / 'experiment_manifest.json')
    report = portfolio.read(Path(old['report_source']))
    trials = {(row['task_id'], row['profile']): Path(row['trial_directory']) for row in report['rows']}
    old_jobs = {row['task_id']: row for row in old['jobs']}
    jobs, hashes = [], {}
    for task in TASKS:
        old_job = old_jobs[task]
        file = Path(old_job['packet'])
        if portfolio.digest(file) != old_job['packet_sha256']:
            raise ValueError('Original blind packet changed.')
        packet = portfolio.read(file)
        routes = portfolio.read(previous / 'private_route_maps' / (task + '.json'))
        packet['documentation'] += ('\n\nAdditional provenance-checked observations follow. They are not '
            'gold answers, expected row counts or semantic-correctness labels. Do not prefer explicit joins '
            'merely because a projection hides the implementation of its upstream relation.\n')
        details = {}
        for candidate in packet['candidates']:
            name = candidate['candidate_id']
            trial = trials[(task, routes[name])].resolve()
            if not trial.is_relative_to(ROOT / 'runs'):
                raise ValueError('Trial path escaped owned runs.')
            observed, inputs = evidence(trial, task)
            details[name] = observed
            hashes.update(inputs)
            packet['documentation'] += '\nCandidate ' + name + ' observed evidence:\n' + json.dumps(observed, ensure_ascii=False) + '\n'
        target = output / 'packets' / (task + '.json')
        portfolio.write(target, packet)
        portfolio.write(output / 'private_route_maps' / (task + '.json'), routes)
        portfolio.write(output / 'evidence' / (task + '.json'), details)
        hashes[str(output / 'private_route_maps' / (task + '.json'))] = portfolio.digest(
            output / 'private_route_maps' / (task + '.json'))
        captured = []
        def offline_judge(messages):
            captured.append(messages)
            return json.dumps({'candidate_id': 'abstain', 'evidence_quote': '', 'reason': 'offline preparation'})
        proof = select_extraction_candidate(packet['question'], packet['documentation'],
            [ExtractionCandidate(**row) for row in packet['candidates']], preferred_id=packet['preferred_id'],
            judge=offline_judge, maximum_characters=portfolio.MAX_PACKET_CHARACTERS)
        if len(captured) != 1:
            raise ValueError('Enriched packet does not reach a single bounded judge request.')
        jobs.append({'task_id': task, 'packet': str(target), 'packet_sha256': portfolio.digest(target),
                     'preflight': proof, 'message_characters': sum(len(row['content']) for row in captured[0])})
    runtime = [Path(__file__), Path(portfolio.__file__), ROOT / 'src/tableflow/extraction/core/candidate_observations.py',
        ROOT / 'src/tableflow/extraction/core/portfolio_selection.py', ROOT / 'src/tableflow/extraction/core/judge_reply.py',
        portfolio.SCRIPTS / 'run_extraction_baseline.py', portfolio.SCRIPTS / 'run_spider2_module_paired.py']
    manifest = {'kind': 'four_case_post_hoc_selector_diagnostic_not_benchmark', 'task_ids': TASKS,
        'model': 'claude-sonnet-5', 'maximum_model_calls': 4, 'automatic_retries': False,
        'sql_generation': False, 'case_selection': 'Prior selector errors; no generalization or cohort-accuracy claim',
        'report_source': old['report_source'], 'report_sha256': old['report_sha256'],
        'source_hashes': hashes, 'runtime_hashes': {str(path): portfolio.digest(path) for path in runtime}, 'jobs': jobs}
    portfolio.write(output / 'experiment_manifest.json', manifest)
    with zipfile.ZipFile(output / 'frozen_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for file in runtime:
            archive.write(file, file.relative_to(ROOT).as_posix())
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Only owned output paths are supported.')
    if not args.run_models:
        if output.exists():
            raise SystemExit('Fresh offline output required.')
        output.mkdir(parents=True)
        with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline preparation forbids HTTP')):
            manifest = prepare(output)
        print(json.dumps({'prepared': len(manifest['jobs']), 'model_calls': 0,
                          'characters': [row['message_characters'] for row in manifest['jobs']]}))
        return
    manifest = portfolio.read(output / 'experiment_manifest.json')
    if manifest['task_ids'] != list(TASKS) or len(manifest['jobs']) != 4 or (output / 'attempt-starts').exists():
        raise SystemExit('Exactly four unattempted diagnostic jobs required. No paid retry.')
    if portfolio.digest(Path(manifest['report_source'])) != manifest['report_sha256']:
        raise SystemExit('Original outcome report changed; no paid dispatch.')
    for file, expected in {**manifest['runtime_hashes'], **manifest['source_hashes']}.items():
        if portfolio.digest(Path(file)) != expected:
            raise SystemExit('Frozen diagnostic source changed; no paid dispatch.')
    runpy.run_path(str(ROOT / 'config.local.py'))
    base, key = os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY']
    journal = portfolio.load('evidence_selector_journal', portfolio.SCRIPTS / 'run_extraction_baseline.py')
    quota_api = portfolio.load('evidence_selector_quota', portfolio.SCRIPTS / 'run_spider2_module_paired.py')
    def snapshot():
        value = quota_api.quota_snapshot(base, key)
        journal.append_json(output / 'quota_checks.jsonl', {'checked_utc': datetime.now(timezone.utc).isoformat(), 'quota': value})
        return value
    initial = snapshot()
    initial_time = time.monotonic()
    if initial['total_available'] < 25000000:
        raise SystemExit('Preserve USD50 reserve; no model dispatch.')
    decisions = []
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            for start in range(0, 4, 2):
                futures = [pool.submit(portfolio.execute_job, output, job, manifest['model'], base, key, journal)
                           for job in manifest['jobs'][start:start+2]]
                decisions.extend(future.result() for future in futures)
                if any(row.get('http_errors') or row.get('unknown_usage') for row in decisions):
                    break
    finally:
        time.sleep(max(0, 60 - (time.monotonic() - initial_time)))
        try:
            final = snapshot()
            billing = {'initial': initial, 'final': final,
                       'observed_account_delta_usd': (initial['total_available'] - final['total_available']) / 500000}
        except Exception as exc:
            billing = {'initial': initial, 'final_error_type': type(exc).__name__, 'observed_account_delta_usd': None}
        portfolio.write(output / 'billing.json', billing)
        portfolio.write(output / 'terminal.json', {'grant_closed': True, 'decisions': len(decisions),
            'model_calls': sum(row.get('judge_calls', 0) for row in decisions), 'new_generation_score': None,
            'benchmark_accuracy_verified': False})
    report_file = Path(manifest['report_source'])
    if portfolio.digest(report_file) != manifest['report_sha256']:
        raise ValueError('Original outcome report changed.')
    labels = {(row['task_id'], row['profile']): row['success'] for row in portfolio.read(report_file)['rows']}
    rows = []
    for job, decision in zip(manifest['jobs'], decisions):
        route = portfolio.read(output / 'private_route_maps' / (job['task_id'] + '.json'))[decision['candidate_id']]
        rows.append({'task_id': job['task_id'], 'selected_route': route, 'correct': labels[(job['task_id'], route)],
                     'default_correct': labels[(job['task_id'], 'enhanced')], 'reason': decision['reason']})
    portfolio.write(output / 'diagnostic_report.json', {'kind': manifest['kind'], 'rows': rows,
        'correct_selected': sum(row['correct'] for row in rows),
        'new_generation_score': None, 'benchmark_accuracy_verified': False, 'promoted_to_default': False})
    print(json.dumps({'completed': len(rows), 'correct_selected': sum(row['correct'] for row in rows),
                      'account_delta_usd': billing['observed_account_delta_usd'], 'not_a_benchmark': True}))


if __name__ == '__main__':
    main()
