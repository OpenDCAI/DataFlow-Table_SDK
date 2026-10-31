"""Rescore a frozen public routing policy with archived fallback candidates.

No new generation, judge, score-based selection or retry. This is a cached-output
policy replay, never a fresh full model evaluation or pure SQL-reasoning score.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'packages/tableflow-bench/extraction/src'), str(Path(__file__).parent)]
from extraction.spider2_dbt.score import _score_candidate_worker
from prepare_aggregate_repair_diagnostic import offline


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def write(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def owned(path, parent):
    path, parent = path.resolve(), parent.resolve()
    if not path.is_relative_to(parent):
        raise ValueError('Artifact escapes its declared source.')
    return path


def prepare(selection, output):
    selection, output = owned(selection, ROOT / 'runs'), owned(output, ROOT / 'runs')
    if output.exists():
        raise ValueError('Fresh output required; no overwrite or automatic retry.')
    manifest_path = selection / 'eligibility_manifest.json'
    manifest = read(manifest_path)
    formal = owned(ROOT / manifest['cohort'], ROOT / 'runs')
    if (manifest.get('labels_read_for_eligibility') is not False or manifest['denominator'] != 62
            or digest(selection / 'audit.py') != manifest['audit_sha256']
            or digest(formal) != manifest['cohort_sha256']):
        raise ValueError('The pre-existing public-only routing freeze changed.')
    fallback = [row for row in read(formal)['rows'] if row['profile'] == 'enhanced']
    fallback_by_id = {row['task_id']: row for row in fallback}
    tasks = manifest['tasks']
    if (len(tasks) != 62 or len({row['task_id'] for row in tasks}) != 62
            or len(fallback) != 62 or len(fallback_by_id) != 62
            or set(fallback_by_id) != {row['task_id'] for row in tasks}):
        raise ValueError('Exactly the same 62 tasks and one fallback per task are required.')
    inputs, jobs = {}, []
    for task in tasks:
        identity = task['task_id']
        if not identity.replace('_', '').isalnum() or type(task['eligible']) is not bool:
            raise ValueError('Invalid frozen routing decision.')
        source = owned(ROOT / task['source']['path'], ROOT / 'external/spider2-upstream/spider2-dbt/examples' / identity)
        if digest(source) != task['source']['sha256']:
            raise ValueError('Official starting input changed after public policy freeze.')
        inputs[str(source)] = task['source']['sha256']
        for name, expected in task['public_file_hashes'].items():
            public_file = owned(ROOT / name, source.parent)
            if digest(public_file) != expected:
                raise ValueError('Public project contract changed after routing freeze.')
            inputs[str(public_file)] = expected
        if task['eligible']:
            candidate = {'instance_id': identity, 'answer_type': 'file', 'answer_or_path': source.name}
            submission = source.parent.parent
            candidate_path = source
            route = 'provided_input_database_reuse'
        else:
            previous = fallback_by_id[identity]
            if (previous.get('source_provenance_verified') is not True
                    or type(previous.get('model_requests')) is not int
                    or not 0 <= previous['model_requests'] <= 20):
                raise ValueError('Archived fallback provenance or 20-request budget is not verified.')
            trial = owned(Path(previous['trial_directory']), ROOT / 'runs')
            submission = owned(trial / 'submission', trial)
            metadata = submission / 'results_metadata.jsonl'
            if metadata.exists():
                owned(metadata, trial)
            candidates = ([json.loads(line) for line in metadata.read_text(encoding='utf-8').splitlines()
                           if line.strip()] if metadata.is_file() else [])
            if len(candidates) > 1 or any(row.get('instance_id') != identity for row in candidates):
                raise ValueError('Ambiguous or wrong-task fallback submission.')
            if previous.get('submission_count') != len(candidates):
                raise ValueError('Archived delivery count differs from preserved artifacts.')
            route = 'archived_enhanced_fallback'
            candidate = candidates[0] if candidates else None
            candidate_path = None
            if candidate is None:
                summary = read(trial / 'summary.json')
                if summary['record'].get('error_class') != 'agent_failure':
                    raise ValueError('Unsubmitted archive is not a verified agent failure.')
            if candidate is not None:
                if candidate.get('answer_type') != 'file':
                    raise ValueError('Unsupported archived candidate type.')
                candidate_path = owned(submission / identity / candidate['answer_or_path'], submission / identity)
                if not candidate_path.is_file():
                    raise ValueError('Recorded archived candidate is missing, not an agent non-submission.')
            if metadata.is_file():
                inputs[str(metadata)] = digest(metadata)
        if candidate_path is not None:
            inputs[str(candidate_path)] = digest(candidate_path)
        jobs.append({'task_id': identity, 'route': route, 'submission': str(submission),
            'candidate': candidate, 'candidate_path': str(candidate_path) if candidate_path else None,
            'state': 'queued' if candidate else 'unsubmitted', 'score': None if candidate else 0,
            'error': None})
    inputs[str(manifest_path)] = digest(manifest_path)
    inputs[str(formal)] = digest(formal)
    inputs[str(Path(__file__))] = digest(Path(__file__))
    scorer_wrapper = ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/score.py'
    inputs[str(scorer_wrapper)] = digest(scorer_wrapper)
    inputs[str(selection / 'audit.py')] = digest(selection / 'audit.py')
    upstream = ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite'
    inputs[str(upstream / 'eval_utils.py')] = digest(upstream / 'eval_utils.py')
    inputs[str(upstream / 'gold/spider2_eval.jsonl')] = digest(upstream / 'gold/spider2_eval.jsonl')
    for line in (upstream / 'gold/spider2_eval.jsonl').read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        evaluation_row = json.loads(line)
        if evaluation_row['instance_id'] not in fallback_by_id:
            continue
        evaluations = evaluation_row['evaluation']
        for item in evaluations if isinstance(evaluations, list) else [evaluations]:
            gold = owned(upstream / 'gold' / evaluation_row['instance_id'] / item['parameters']['gold'],
                         upstream / 'gold' / evaluation_row['instance_id'])
            inputs[str(gold)] = digest(gold)
    output.mkdir(parents=True)
    plan = {'prepared_utc': datetime.now(timezone.utc).isoformat(),
        'kind': 'cached_output_policy_replay_not_fresh_model_run', 'denominator': 62,
        'policy': manifest['policy'], 'selection_uses_scores': False,
        'provided_decision_manifest_sha256': digest(manifest_path),
        'fallback': 'One fixed enhanced formal cohort; no best-of or answer selection.',
        'model_calls': 0, 'api_cost_usd': 0, 'additional_replay_api_cost_usd': 0,
        'historical_model_generation_cost_included': False, 'automatic_retries': False,
        'input_hashes': inputs, 'jobs': jobs}
    write(output / 'plan.json', plan)
    return plan


def worker(root, submission, candidate, connection):
    with offline():
        _score_candidate_worker(root, submission, candidate, connection)


def execute(plan, output, timeout, workers):
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    context = multiprocessing.get_context('spawn')
    active = {}
    root = str(ROOT / 'external/spider2-upstream/spider2-dbt')
    jobs = [dict(row) for row in plan['jobs']]
    try:
        while True:
            for identity, (process, receiver, started) in list(active.items()):
                job = next(row for row in jobs if row['task_id'] == identity)
                if process.is_alive() and time.monotonic() - started > timeout:
                    process.terminate()
                    process.join(10)
                    job.update(state='unknown', error='official_matcher_timeout', score=None)
                elif process.is_alive():
                    continue
                else:
                    process.join()
                    if receiver.poll(1):
                        try:
                            result = receiver.recv()
                        except EOFError:
                            result = {'instance_id': identity, 'error': 'scorer_process_pipe_closed'}
                        if result['instance_id'] != identity:
                            raise ValueError('Scorer returned the wrong task identity.')
                        error = result.get('error')
                        job.update(state='unknown' if error else 'scored',
                                   error=error, score=None if error else result['score'])
                    else:
                        job.update(state='unknown', error='scorer_process_no_result', score=None)
                job['scoring_seconds'] = time.monotonic() - started
                receiver.close()
                active.pop(identity)
            for job in jobs:
                if len(active) >= workers:
                    break
                if job['state'] != 'queued':
                    continue
                receiver, sender = context.Pipe(duplex=False)
                process = context.Process(target=worker, args=(root, job['submission'], job['candidate'], sender))
                process.start()
                sender.close()
                active[job['task_id']] = process, receiver, time.monotonic()
                job['state'] = 'running'
            progress = {'state': 'running' if active else 'completed', 'jobs': jobs,
                'active': len(active), 'model_calls': 0, 'api_cost_usd': 0}
            write(output / 'progress.json', progress)
            if not active:
                break
            time.sleep(1)
    finally:
        for process, receiver, _ in active.values():
            if process.is_alive():
                process.terminate()
                process.join(10)
            receiver.close()
    changed = [path for path, fingerprint in plan['input_hashes'].items()
               if not Path(path).is_file() or digest(Path(path)) != fingerprint]
    correct = sum(row['score'] == 1 for row in jobs)
    unknown = sum(row['score'] is None for row in jobs)
    result = {'kind': plan['kind'], 'denominator': 62, 'model_calls': 0, 'api_cost_usd': 0,
        'additional_replay_api_cost_usd': 0, 'historical_model_generation_cost_included': False,
        'correct': correct if not changed else None, 'unknown': unknown,
        'incorrect_or_unsubmitted': sum(row['score'] == 0 for row in jobs),
        'accuracy': correct / 62 if not changed and not unknown else None,
        'inputs_unchanged': not changed, 'changed_inputs': changed,
        'fresh_model_accuracy_verified': False, 'pure_sql_reasoning_improvement_verified': False,
        'historical_scores_modified': False, 'scorer': 'unmodified_official_duckdb_match',
        'candidate_timeout_seconds': timeout, 'workers': workers,
        'scope': 'Actual rescoring of a fixed public rule over provided inputs and archived model outputs. '
                 'Not a fresh full cohort, not a new model inference result, and not best-of selection.',
        'rows': jobs}
    write(output / 'report.json', result)
    return {key: value for key, value in result.items() if key not in {'rows', 'scope'}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--selection-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=float, default=360)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.workers <= 4 or not 1 <= args.timeout <= 360:
        raise SystemExit('Use at most four scoring workers and 360 seconds per candidate.')
    plan = prepare(args.selection_dir, args.output)
    print(json.dumps({'planned': len(plan['jobs']), 'model_calls': 0}), flush=True)
    print(json.dumps(execute(plan, args.output.resolve(), args.timeout, args.workers)), flush=True)
