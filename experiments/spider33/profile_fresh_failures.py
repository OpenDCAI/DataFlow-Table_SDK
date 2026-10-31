"""Posthoc fixed-cohort aggregate diagnostics, isolated from generation inputs."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))
from extraction.spider2_dbt.score import _load_matcher

SOURCE = ROOT / 'runs/spider33_20261024/provided_validation_r2/fresh_report.json'
PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt'
OUTPUT = ROOT / 'runs/spider33_20261025/fixed62_failure_profile_r1'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding='utf-8')


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def profile(row, *, allowed_root=None, max_rows=None):
    if max_rows is not None and (type(max_rows) is not int or max_rows < 1):
        raise ValueError('Positive diagnostic row limit required.')
    task = row['task_id']
    report = {'task_id': task, 'original_success': row['success'], 'model_calls': 0, 'api_cost_usd': 0}
    if row['success'] is None:
        return {**report, 'classification': 'original_unscored', 'error_class': row.get('error_class')}
    trial = Path(row['trial_directory']).resolve()
    if not trial.is_relative_to((allowed_root or SOURCE.parent).resolve()):
        raise ValueError('Unexpected historical trial location.')
    metadata = trial / 'submission/results_metadata.jsonl'
    if not row['submission_count'] or not metadata.exists():
        return {**report, 'classification': 'no_submission', 'error_class': row.get('error_class')}
    candidates = [json.loads(line) for line in metadata.read_text(encoding='utf-8').splitlines()]
    if len(candidates) != 1 or candidates[0]['instance_id'] != task:
        raise ValueError('One canonical candidate per fixed task required.')
    candidate = (trial / 'submission' / task / candidates[0]['answer_or_path']).resolve()
    if not candidate.is_relative_to((trial / 'submission').resolve()):
        raise ValueError('Candidate path escapes historical submission.')
    gold = next(json.loads(line) for line in (PUBLIC / 'evaluation_suite/gold/spider2_eval.jsonl').read_text(
        encoding='utf-8').splitlines() if json.loads(line)['instance_id'] == task)
    evaluations = gold['evaluation'] if isinstance(gold['evaluation'], list) else [gold['evaluation']]
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    compare = _load_matcher(PUBLIC).__globals__['compare_pandas_table']
    variants = []
    for evaluation in evaluations:
        parameters = evaluation['parameters']
        reference = PUBLIC / 'evaluation_suite/gold' / task / parameters['gold']
        tables = []
        connection_config = {'threads': 1}
        if max_rows is not None:
            connection_config['memory_limit'] = '512MB'
        with duckdb.connect(str(reference), read_only=True, config=connection_config) as expected_db, \
             duckdb.connect(str(candidate), read_only=True, config=connection_config) as candidate_db:
            names = parameters.get('condition_tabs')
            names = names if names is not None else [record[0] for record in expected_db.execute('show tables').fetchall()]
            columns = parameters.get('condition_cols') or [[] for _ in names]
            ignores = parameters.get('ignore_orders') or [False for _ in names]
            for name, indices, ignore in zip(names, columns, ignores):
                if max_rows is not None:
                    expected_count = expected_db.execute('select count(*) from ' + quote(name)).fetchone()[0]
                    try:
                        candidate_count = candidate_db.execute('select count(*) from ' + quote(name)).fetchone()[0]
                    except duckdb.CatalogException:
                        tables.append({'table': name, 'reference_rows': expected_count,
                                       'classification': 'missing_table', 'matches': False})
                        continue
                    except duckdb.Error as error:
                        tables.append({'table': name, 'reference_rows': expected_count,
                                       'classification': 'candidate_execution_error', 'matches': False,
                                       'error_type': type(error).__name__, 'error': str(error)[:600]})
                        continue
                    if expected_count != candidate_count:
                        tables.append({'table': name, 'reference_rows': expected_count,
                                       'candidate_rows': candidate_count,
                                       'classification': 'row_count_mismatch', 'matches': False})
                        continue
                    if max(expected_count, candidate_count) > max_rows:
                        tables.append({'table': name, 'reference_rows': expected_count,
                                       'candidate_rows': candidate_count,
                                       'classification': 'diagnostic_row_limit', 'matches': None})
                        continue
                expected = expected_db.execute('select * from ' + quote(name)).fetchdf()
                item = {'table': name, 'reference_rows': len(expected)}
                try:
                    actual = candidate_db.execute('select * from ' + quote(name)).fetchdf()
                except duckdb.CatalogException:
                    tables.append({**item, 'classification': 'missing_table', 'matches': False})
                    continue
                except duckdb.Error as error:
                    tables.append({**item, 'classification': 'candidate_execution_error', 'matches': False,
                                   'error_type': type(error).__name__, 'error': str(error)[:600]})
                    continue
                match = bool(compare(actual, expected, condition_cols=indices, ignore_order=ignore))
                item.update(candidate_rows=len(actual), matches=match,
                    classification='matched' if match else 'row_count_mismatch' if len(actual) != len(expected)
                    else 'same_row_count_value_mismatch')
                if not match and len(actual) == len(expected):
                    failed = [index for index in indices or range(len(expected.columns))
                              if not compare(actual, expected, condition_cols=[index], ignore_order=ignore)]
                    item['failed_scored_columns'] = [str(expected.columns[index]) for index in failed]
                tables.append(item)
        verdict = (False if not tables or any(item['matches'] is False for item in tables) else
                   None if any(item['matches'] is None for item in tables) else True)
        variants.append({'tables': tables, 'matches': verdict})
    reproduced = int(any(variant['matches'] for variant in variants))
    if not reproduced and any(variant['matches'] is None for variant in variants):
        return {**report, 'classification': 'diagnostic_limit_unverified', 'variants': variants}
    if reproduced != row['success']:
        return {**report, 'classification': 'historical_score_not_reproduced', 'reproduced_score': reproduced,
                'variants': variants}
    if reproduced:
        category = 'correct'
    elif all(any(table['classification'] == 'candidate_execution_error' for table in variant['tables']) for variant in variants):
        category = 'invalid_candidate_relation'
    elif all(any(table['classification'] == 'missing_table' for table in variant['tables']) for variant in variants):
        category = 'missing_required_table'
    elif all(any(table['classification'] == 'row_count_mismatch' for table in variant['tables']) for variant in variants):
        category = 'population_or_grain_mismatch'
    else:
        category = 'value_or_mixed_mismatch'
    return {**report, 'classification': category, 'variants': variants}


def worker(task):
    file = OUTPUT / 'tasks' / (task + '.json')
    environment = {key: value for key, value in os.environ.items()
                   if not any(word in key.upper() for word in ('API_KEY', 'API_TOKEN', 'AUTH_TOKEN'))}
    environment.update(OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--worker', task],
            cwd=ROOT, env=environment, capture_output=True, text=True, encoding='utf-8', timeout=90)
        if result.returncode or not file.exists():
            raise RuntimeError('Diagnostic subprocess failed: ' + result.stderr[-1500:])
    except Exception as error:
        save(file, {'task_id': task, 'classification': 'diagnostic_unverified', 'error_type': type(error).__name__,
                    'error': str(error), 'model_calls': 0})
    print(json.dumps({'task_id': task, 'classification': read(file)['classification']}), flush=True)
    return read(file)


def main(task=None):
    rows = read(SOURCE)['rows']
    if task is not None:
        row = next(row for row in rows if row['task_id'] == task)
        save(OUTPUT / 'tasks' / (task + '.json'), profile(row))
        return
    if OUTPUT.exists() or len(rows) != 62:
        raise ValueError('Fresh output and the complete fixed62 cohort required.')
    OUTPUT.mkdir(parents=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, [row['task_id'] for row in rows]))
    report = {'kind': 'posthoc_scorer_error_analysis_not_generation_input', 'model_calls': 0, 'api_cost_usd': 0,
              'reference_values_exported': False, 'official_scores_changed': False,
              'fixed_denominator': 62, 'counts': dict(Counter(row['classification'] for row in results)), 'rows': results}
    save(OUTPUT / 'report.json', report)
    print(json.dumps(report['counts']), flush=True)


def reclassify_read_errors():
    previous = read(OUTPUT / 'report.json')
    destination = OUTPUT.with_name('fixed62_failure_profile_r2')
    if destination.exists():
        raise ValueError('Existing diagnostic revision must not be overwritten.')
    originals = {row['task_id']: row for row in read(SOURCE)['rows']}
    revised = []
    for row in previous['rows']:
        if row['classification'] == 'diagnostic_unverified' and row.get('error_type') == 'RuntimeError':
            row = profile(originals[row['task_id']])
            save(destination / 'tasks' / (row['task_id'] + '.json'), row)
        else:
            row = {**row, 'original_success': originals[row['task_id']]['success']}
        revised.append(row)
    report = {**previous, 'kind': 'posthoc_profile_revision_preserving_timeouts_and_prior_evidence',
              'counts': dict(Counter(row['classification'] for row in revised)), 'rows': revised,
              'reused_prior_diagnostic': str(OUTPUT.relative_to(ROOT)),
              'originally_correct_diagnostic_timeouts_not_retried': [row['task_id'] for row in revised
                  if row['classification'] == 'diagnostic_unverified' and row['original_success'] == 1]}
    save(destination / 'report.json', report)
    print(json.dumps(report['counts']))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker')
    parser.add_argument('--reclassify-read-errors', action='store_true')
    args = parser.parse_args()
    reclassify_read_errors() if args.reclassify_read_errors else main(args.worker)
