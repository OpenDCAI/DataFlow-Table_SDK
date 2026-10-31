"""Bounded offline timing of the unchanged official matcher, without row logging."""

import argparse
import builtins
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))


def emit(value):
    print(json.dumps(value), flush=True)


def profile(task, candidate, memoized=False):
    from extraction.spider2_dbt.score import _load_matcher

    root = ROOT / 'external/spider2-upstream/spider2-dbt'
    metadata = root / 'evaluation_suite/gold/spider2_eval.jsonl'
    row = next(json.loads(line) for line in metadata.read_text(encoding='utf-8').splitlines()
               if json.loads(line)['instance_id'] == task)
    evaluation = row['evaluation']
    if not isinstance(evaluation, dict) or evaluation['func'] != 'duckdb_match':
        raise ValueError('Exactly one official DuckDB evaluation is required.')
    parameters = dict(evaluation['parameters'])
    parameters['gold'] = str(root / 'evaluation_suite/gold' / task / parameters['gold'])
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    matcher = _load_matcher(root)
    if candidate == 'gold':
        candidate_path = parameters['gold']
    else:
        examples = root / 'examples' / task
        choices = list(examples.rglob('*.duckdb'))
        if len(choices) != 1:
            raise ValueError('Unambiguous starting database required.')
        candidate_path = str(choices[0])

    def fingerprints():
        return {str(Path(path).relative_to(root)): hashlib.sha256(Path(path).read_bytes()).hexdigest()
                for path in {candidate_path, parameters['gold']}}

    initial_inputs = fingerprints()
    emit({'event': 'input_fingerprints', 'sha256': initial_inputs})
    namespace = matcher.__globals__
    original_compare = namespace['compare_pandas_table']
    if memoized:
        from memoized_official_compare import make_memoized_compare
        original_compare = make_memoized_compare(original_compare)
    started = time.monotonic()
    sort_count, sort_seconds = 0, 0.0

    def timed_sorted(values, *args, **kwargs):
        nonlocal sort_count, sort_seconds
        before = time.monotonic()
        result = builtins.sorted(values, *args, **kwargs)
        sort_count += 1
        sort_seconds += time.monotonic() - before
        if sort_count in {1, 2, 5, 10, 20, 40, 80, 160, 320}:
            emit({'event': 'sorting', 'calls': sort_count, 'rows': len(values),
                  'sort_seconds': sort_seconds, 'elapsed_seconds': time.monotonic() - started})
        return result

    def timed_compare(pred, gold, *args, **kwargs):
        emit({'event': 'comparison_start', 'pred_shape': list(pred.shape),
              'gold_shape': list(gold.shape), 'elapsed_seconds': time.monotonic() - started})
        result = original_compare(pred, gold, *args, **kwargs)
        emit({'event': 'comparison_end', 'score': result,
              'elapsed_seconds': time.monotonic() - started})
        return result

    if not memoized:
        namespace['sorted'] = timed_sorted
    namespace['compare_pandas_table'] = timed_compare
    emit({'event': 'matcher_start', 'candidate_kind': 'gold_self' if candidate == 'gold' else 'provided_input',
          'timing_only': True, 'memoized': memoized, 'model_calls': 0})
    score = matcher(candidate_path, **parameters)
    cache = getattr(original_compare, 'memoization_stats', None)
    emit({'event': 'matcher_end', 'score': int(score),
          'sort_calls': cache['sort_calls'] if cache is not None else sort_count,
          'sort_seconds': cache['sort_seconds'] if cache is not None else sort_seconds,
          'elapsed_seconds': time.monotonic() - started, 'cache': cache})
    emit({'event': 'input_integrity', 'unchanged': fingerprints() == initial_inputs})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task', default='divvy001')
    parser.add_argument('--candidate', choices=['gold', 'provided'], default='gold')
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--child', action='store_true')
    parser.add_argument('--memoized', action='store_true')
    args = parser.parse_args()
    if not args.task.replace('_', '').isalnum() or not 1 <= args.timeout <= 360:
        raise ValueError('Bounded task and local timeout required.')
    if args.child:
        profile(args.task, args.candidate, args.memoized)
        return
    output = args.output.resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('Fresh owned output required.')
    output.mkdir(parents=True)
    runtime = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
               for path in [Path(__file__), Path(__file__).with_name('memoized_official_compare.py')]}
    for path in [Path(__file__), Path(__file__).with_name('memoized_official_compare.py')]:
        (output / ('frozen_' + path.name)).write_bytes(path.read_bytes())
    official = ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py'
    fingerprint = hashlib.sha256(official.read_bytes()).hexdigest()
    command = [sys.executable, str(Path(__file__).resolve()), '--child', '--task', args.task,
               '--candidate', args.candidate]
    if args.memoized:
        command.append('--memoized')
    with (output / 'events.jsonl').open('w', encoding='utf-8') as stdout, (output / 'stderr.log').open('w', encoding='utf-8') as stderr:
        process = subprocess.Popen(command, stdout=stdout, stderr=stderr, cwd=ROOT)
        try:
            code = process.wait(timeout=args.timeout)
            state = 'completed' if code == 0 else 'error'
        except subprocess.TimeoutExpired:
            process.kill()
            code = process.wait(timeout=10)
            state = 'timeout'
    unchanged = hashlib.sha256(official.read_bytes()).hexdigest() == fingerprint
    runtime_unchanged = all(hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() == digest
                            for name, digest in runtime.items())
    report = {'state': state, 'exit_code': code, 'task': args.task, 'candidate': args.candidate,
              'timeout_seconds': args.timeout, 'official_source_sha256': fingerprint,
              'official_source_unchanged': unchanged, 'matching_rules_modified': False,
              'runtime_sha256': runtime, 'runtime_unchanged': runtime_unchanged,
              'memoized': args.memoized, 'model_calls': 0, 'api_cost_usd': 0}
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    emit(report)


if __name__ == '__main__':
    main()
