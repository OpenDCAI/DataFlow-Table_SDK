"""Independent offline baseline: unchanged public starting DBs, fixed 62 tasks.

Only task_id/profile from the historical report select the cohort. Freeze every
source hash before any official scoring. No SQL, model or policy generation.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
from multiprocessing.connection import wait
import os
from pathlib import Path
import re
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
BENCHMARK = ROOT / 'external/spider2-upstream/spider2-dbt'
COHORT = ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'
OUTPUT = ROOT / 'runs/spider33_20261022/no_model_fixed62_r1'
DENOMINATOR = 62
TIMEOUT_SECONDS = 40
MAX_CONCURRENT = 2


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def write(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def fixed_task_ids(report):
    pairs = defaultdict(list)
    for row in report['rows']:
        task_id, profile = row['task_id'], row['profile']
        if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_]+', task_id):
            raise ValueError('Unsafe cohort task identity.')
        pairs[task_id].append(profile)
    if len(pairs) != DENOMINATOR or any(sorted(profiles) != ['control', 'enhanced'] for profiles in pairs.values()):
        raise ValueError('Require exactly 62 task IDs, each paired once across control/enhanced.')
    return sorted(pairs)


def freeze(output):
    selector_hash = digest(COHORT)
    report = json.loads(COHORT.read_text(encoding='utf-8'))
    tasks = []
    for task_id in fixed_task_ids(report):
        folder = BENCHMARK / 'examples' / task_id
        databases = sorted(folder.glob('*.duckdb'))
        if len(databases) != 1:
            raise ValueError('Require one public starting database: ' + task_id)
        database = databases[0].resolve()
        if not database.is_relative_to(folder.resolve()):
            raise ValueError('Public database escapes task folder.')
        tasks.append({'task_id': task_id, 'database': str(database),
                      'source_bytes': database.stat().st_size, 'source_sha256': digest(database)})
    runtime = [Path(__file__).resolve(),
               ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/score.py',
               BENCHMARK / 'evaluation_suite/eval_utils.py']
    if digest(COHORT) != selector_hash:
        raise ValueError('Cohort selector changed during freeze.')
    manifest = {'created_utc': now(), 'status': 'frozen_before_scoring', 'denominator': DENOMINATOR,
        'cohort_report': str(COHORT), 'cohort_report_sha256': selector_hash,
        'selection': 'Only task_id/profile consumed from paired rows; no historical labels or target-presence filtering.',
        'tasks': tasks, 'runtime_hashes': {path.relative_to(ROOT).as_posix(): digest(path) for path in runtime},
        'per_task_wall_timeout_seconds': TIMEOUT_SECONDS, 'maximum_concurrent_scorers': MAX_CONCURRENT,
        'model_calls': 0, 'api_cost_usd': 0, 'sql_changes': 0, 'formal_results_modified': False,
        'source_policy': 'Original public databases directly, no build/repair/replacement or agent edits.',
        'score_policy': 'Official _score_candidate_worker; errors/timeouts/missing responses are unknown, not incorrect.',
        'scope': 'Separate no-model provided-source baseline, not an SQL-reasoning improvement or a fresh agent run.'}
    write(output / 'manifest.json', manifest)
    return manifest


def scorer_worker(root, submission, candidate, sender):
    """Process-local safety envelope around the unchanged official worker."""
    import duckdb
    from extraction.spider2_dbt.score import _score_candidate_worker
    connect = duckdb.connect

    def readonly(*args, **kwargs):
        kwargs['read_only'] = True
        kwargs['config'] = {**(kwargs.get('config') or {}), 'threads': '1', 'enable_external_access': 'false'}
        return connect(*args, **kwargs)

    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    with patch('socket.create_connection', side_effect=RuntimeError('Offline audit forbids network')), \
            patch('socket.socket.connect', side_effect=RuntimeError('Offline audit forbids network')), \
            patch('duckdb.connect', readonly):
        _score_candidate_worker(root, submission, candidate, sender)


def normalize_result(task_id, raw, source_unchanged):
    reason = raw.get('error') if isinstance(raw, dict) else 'invalid_scorer_response'
    score = raw.get('score') if isinstance(raw, dict) else None
    if not source_unchanged:
        reason = 'source_hash_changed'
    elif not reason and (raw.get('instance_id') != task_id or type(score) is not int or score not in (0, 1)):
        reason = 'invalid_scorer_response'
    if reason:
        return {'outcome': 'unknown', 'score': None, 'error': reason}
    return {'outcome': 'correct' if score == 1 else 'incorrect', 'score': score, 'error': None}


def summary(rows):
    counts = Counter(row['outcome'] for row in rows)
    unknown = counts['unknown'] + DENOMINATOR - len(rows)
    correct, incorrect = counts['correct'], counts['incorrect']
    return {'denominator': DENOMINATOR, 'terminal_tasks': len(rows), 'correct': correct,
        'incorrect': incorrect, 'unknown': unknown, 'pending': DENOMINATOR - len(rows),
        'confirmed_correct_over_fixed62': correct / DENOMINATOR,
        'accuracy': correct / DENOMINATOR if unknown == 0 else None,
        'accuracy_bounds': [correct / DENOMINATOR, (correct + unknown) / DENOMINATOR],
        'error_counts': dict(Counter(row['error'] for row in rows if row['error'])),
        'unknown_task_ids': [row['task_id'] for row in rows if row['outcome'] == 'unknown']}


def stop(process):
    if process.is_alive():
        process.terminate()
    process.join(2)
    if process.is_alive():
        process.kill()
        process.join(2)
    if process.is_alive():
        raise RuntimeError('Unable to stop bounded scorer process.')


def run(output):
    output = Path(output).resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs') or output == ROOT / 'runs':
        raise ValueError('Use a fresh owned output directory under runs; no resume or overwrites.')
    output.mkdir(parents=True)
    (output / 'results').mkdir()
    manifest = freeze(output)
    manifest_sha = digest(output / 'manifest.json')
    context = multiprocessing.get_context('spawn')
    queue, active, rows = list(manifest['tasks']), {}, []
    started = time.monotonic()
    try:
        while queue or active:
            while queue and len(active) < MAX_CONCURRENT:
                task = queue.pop(0)
                if digest(Path(task['database'])) != task['source_sha256']:
                    raw = {'score': None, 'error': 'source_hash_changed_before_dispatch'}
                    row = {**task, **normalize_result(task['task_id'], raw, False),
                           'official_raw_response': raw, 'source_unchanged': False, 'completed_utc': now()}
                    write(output / 'results' / (task['task_id'] + '.json'), row)
                    rows.append(row)
                    continue
                receiver, sender = context.Pipe(duplex=False)
                candidate = {'instance_id': task['task_id'], 'answer_or_path': Path(task['database']).name,
                             'answer_type': 'file'}
                process = context.Process(target=scorer_worker,
                    args=(str(BENCHMARK), str(BENCHMARK / 'examples'), candidate, sender))
                launched = time.monotonic()
                try:
                    process.start()
                except BaseException:
                    receiver.close()
                    sender.close()
                    raise
                sender.close()
                active[receiver] = {'task': task, 'process': process, 'started': launched}
                with (output / 'dispatch.jsonl').open('a', encoding='utf-8') as log:
                    log.write(json.dumps({'task_id': task['task_id'], 'pid': process.pid, 'started_utc': now(),
                                          'maximum_active': len(active)}) + '\n')
            if not active:
                continue
            deadline = min(item['started'] + TIMEOUT_SECONDS for item in active.values())
            ready = set(wait(list(active), timeout=max(0, min(0.25, deadline - time.monotonic()))))
            for receiver, item in list(active.items()):
                process, task = item['process'], item['task']
                elapsed = time.monotonic() - item['started']
                if receiver not in ready and process.is_alive() and elapsed < TIMEOUT_SECONDS:
                    continue
                if elapsed >= TIMEOUT_SECONDS:
                    raw = {'score': None, 'error': 'local_40s_watchdog'}
                elif receiver in ready:
                    try:
                        raw = receiver.recv()
                    except (EOFError, OSError):
                        raw = {'score': None, 'error': 'scorer_response_missing'}
                elif receiver.poll():
                    try:
                        raw = receiver.recv()
                    except (EOFError, OSError):
                        raw = {'score': None, 'error': 'scorer_response_missing'}
                else:
                    raw = {'score': None, 'error': 'scorer_process_exit:' + str(process.exitcode)}
                stop(process)
                receiver.close()
                del active[receiver]
                after = digest(Path(task['database']))
                unchanged = after == task['source_sha256']
                row = {**task, **normalize_result(task['task_id'], raw, unchanged),
                    'official_raw_response': raw, 'source_unchanged': unchanged, 'source_sha256_after': after,
                    'scorer_wall_seconds': elapsed, 'completed_utc': now()}
                write(output / 'results' / (task['task_id'] + '.json'), row)
                rows.append(row)
                progress = summary(rows)
                write(output / 'progress.json', progress)
                print(json.dumps({'task_id': task['task_id'], 'outcome': row['outcome'], 'error': row['error'],
                                  'terminal_tasks': len(rows)}), flush=True)
    finally:
        for receiver, item in active.items():
            stop(item['process'])
            receiver.close()

    final_hashes = {task['task_id']: digest(Path(task['database'])) for task in manifest['tasks']}
    for row in rows:
        if final_hashes[row['task_id']] != row['source_sha256']:
            row.update(normalize_result(row['task_id'], row['official_raw_response'], False))
            row['source_unchanged'] = False
            write(output / 'results' / (row['task_id'] + '.json'), row)
    rows.sort(key=lambda row: row['task_id'])
    integrity = {'all_source_hashes_unchanged': all(final_hashes[t['task_id']] == t['source_sha256'] for t in manifest['tasks']),
        'manifest_unchanged': digest(output / 'manifest.json') == manifest_sha,
        'cohort_report_unchanged': digest(COHORT) == manifest['cohort_report_sha256'],
        'runtime_unchanged': all(digest(ROOT / name) == value for name, value in manifest['runtime_hashes'].items())}
    report = {'status': 'complete' if all(integrity.values()) else 'integrity_failure',
        'completed_utc': now(), 'elapsed_seconds': time.monotonic() - started, **summary(rows),
        'model_calls': 0, 'api_cost_usd': 0, 'sql_changes': 0, 'formal_results_modified': False,
        'scorer': 'official _score_candidate_worker / eval_utils.duckdb_match', 'maximum_concurrency': MAX_CONCURRENT,
        'per_task_timeout_seconds': TIMEOUT_SECONDS, 'integrity': integrity, 'rows': rows,
        'scope': manifest['scope']}
    write(output / 'report.json', report)
    write(output / 'progress.json', summary(rows))
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}), flush=True)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    run(args.output)
