"""Offline failure profile of the immutable ordering-context fixed62 result."""

import argparse
from collections import Counter
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sys
import time

import profile_fresh_failures as profiler


ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def verify_job(job):
    if job['id'] != job['task_id'] + '__enhanced':
        raise ValueError('Unexpected task/profile identity')
    trial = (Path(job['segment']) / 'paid_controller' / job['id'] / 'trial').resolve()
    if not trial.is_relative_to((ROOT / 'runs').resolve()):
        raise ValueError('Historical trial escaped the local runs directory')
    path = trial / 'summary.json'
    if sha(path) != job['summary_sha256']:
        raise ValueError('Canonical summary changed: ' + job['task_id'])
    summary = read(path)
    if summary['task_id'] != job['task_id']:
        raise ValueError('Summary identity mismatch')
    if job['valid_outcome'] and (summary['score']['correct'] != job['score'] or
                                 summary['score']['submitted'] != job['submitted']):
        raise ValueError('Canonical score differs from captured official scorer')
    return trial, summary


def describe(job):
    report = {'task_id': job['task_id'], 'original_score': job.get('score'),
              'delivery_mechanism': job.get('delivery_mechanism'), 'real_model_calls': 0,
              'summary_sha256': job.get('summary_sha256'), 'valid_outcome': job['valid_outcome']}
    if not job['valid_outcome']:
        if job.get('error_class') != 'infra_failure' or job.get('audit_reason') != 'infra_or_scorer_error':
            raise ValueError('Unresolved canonical outcome classification')
        return {**report, 'classification': 'original_infrastructure_unscored',
                'error_class': job.get('error_class'), 'audit_reason': job.get('audit_reason')}
    trial, summary = verify_job(job)
    if job['score'] == 1:
        return {**report, 'classification': 'prior_official_correct_not_regraded'}
    if not job['submitted']:
        return {**report, 'classification': 'no_submission', 'error_class': job.get('error_class'),
                'request_budget': summary.get('request_budget'), 'module_calls': summary.get('module_calls'),
                'module_errors': [c.get('error') for c in summary['record'].get('metadata', {}).get('extraction_module_calls', [])
                                  if not c.get('success')]}
    result = profiler.profile({'task_id': job['task_id'], 'success': job['score'],
                               'submission_count': job['submitted'], 'trial_directory': str(trial),
                               'error_class': job.get('error_class')}, allowed_root=ROOT / 'runs', max_rows=100000)
    return {**report, **result}


def worker(job, sender):
    try:
        # Reused profiling helpers read only captured artifacts and scorer data.
        import requests
        requests.sessions.Session.request = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError('HTTP is forbidden in offline failure analysis'))
        result = describe(job)
    except Exception as error:
        result = {'task_id': job['task_id'], 'classification': 'diagnostic_unverified',
                  'error_type': type(error).__name__, 'error': str(error)[:1000], 'real_model_calls': 0}
    try:
        sender.send(result)
    finally:
        sender.close()


def run(source, output):
    if output.exists():
        raise ValueError('Fresh analysis output required')
    document = read(source)
    jobs = document['jobs']
    ids = [job['task_id'] for job in jobs]
    if len(ids) != 62 or len(set(ids)) != 62 or sum(job['score'] == 1 for job in jobs if job['valid_outcome']) != document['official_correct']:
        raise ValueError('Canonical fixed62 manifest/count mismatch')
    output.mkdir(parents=True)
    write(output / 'plan.json', {'pid': os.getpid(), 'source': str(source), 'source_sha256': sha(source),
          'task_ids': ids, 'real_model_calls': 0, 'source_code_sha256': sha(__file__),
          'profiler_code_sha256': sha(profiler.__file__), 'workers': 1,
          'per_task_seconds': 90, 'maximum_rows_for_value_comparison': 100000,
          'candidate_db_read_only': True, 'official_scores_changed': False,
          'gold_used_only_in_posthoc_error_analysis': True})
    context = multiprocessing.get_context('spawn')
    results = []
    for job in jobs:
        write(output / 'progress.json', {'state': 'running', 'completed': len(results),
                                        'expected': 62, 'active_task': job['task_id'], 'real_model_calls': 0})
        receiver, sender = context.Pipe(duplex=False)
        process = context.Process(target=worker, args=(job, sender))
        process.start()
        sender.close()
        deadline = time.monotonic() + 90
        result = None
        while time.monotonic() < deadline:
            if receiver.poll(0.1):
                try:
                    result = receiver.recv()
                except EOFError:
                    pass
                break
            if not process.is_alive():
                break
        if result is None:
            result = {'task_id': job['task_id'], 'classification': 'diagnostic_unverified',
                      'error_type': 'TimeoutOrWorkerExit', 'real_model_calls': 0}
        process.join(2)
        if process.is_alive():
            process.terminate()
            process.join(5)
        receiver.close()
        results.append(result)
        write(output / 'tasks' / (job['task_id'] + '.json'), result)
        print(json.dumps({'task': job['task_id'], 'classification': result['classification']}), flush=True)
    report = {'real_model_calls': 0, 'api_cost_usd': 0, 'official_scores_changed': False,
              'reference_values_exported': False, 'canonical_source_sha256': sha(source),
              'tasks': 62, 'counts': dict(Counter(r['classification'] for r in results)), 'rows': results,
              'scope': 'Posthoc diagnostics; correct cases retain captured official labels and are not regraded. Canonical scores are never replaced.'}
    write(output / 'report.json', report)
    write(output / 'progress.json', {'state': 'finished', 'completed': len(results), 'expected': 62, 'real_model_calls': 0})
    print(json.dumps(report['counts']), flush=True)


def reclassify(source, previous, output):
    if output.exists() or read(previous / 'plan.json')['source_sha256'] != sha(source):
        raise ValueError('Fresh output and identical canonical source required')
    original = read(previous / 'report.json')
    jobs = {job['task_id']: job for job in read(source)['jobs']}
    if len(jobs) != 62 or {r['task_id'] for r in original['rows']} != set(jobs):
        raise ValueError('Fixed62 identity changed')
    results, revised = [], []
    for row in original['rows']:
        job = jobs[row['task_id']]
        if (not job['valid_outcome'] and row['classification'] == 'diagnostic_unverified'
                and row.get('error_type') == 'KeyError' and row.get('error') == "'summary_sha256'"):
            row = describe(job)
            revised.append(row['task_id'])
        results.append(row)
    report = {**original, 'rows': results, 'counts': dict(Counter(r['classification'] for r in results)),
              'previous_report_sha256': sha(previous / 'report.json'), 'reclassified_tasks': revised,
              'reclassification_reason': 'Canonical infrastructure failures intentionally have no valid-scoring summary hash. Read their established invalid status before requiring a valid summary.',
              'new_database_queries': 0, 'new_model_requests': 0, 'valid_profiles_reused_unchanged': True}
    write(output / 'report.json', report)
    write(output / 'progress.json', {'state': 'finished', 'completed': 62, 'expected': 62, 'real_model_calls': 0})
    print(json.dumps({'counts': report['counts'], 'reclassified': len(revised), 'new_database_queries': 0}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--reuse-profile', type=Path)
    args = parser.parse_args()
    reclassify(args.source.resolve(), args.reuse_profile.resolve(), args.output.resolve()) if args.reuse_profile else run(args.source.resolve(), args.output.resolve())
