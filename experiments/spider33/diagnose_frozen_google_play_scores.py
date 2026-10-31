"""Posthoc aggregate scorer diagnostics; never a model input or SQL repair."""

import json
import os
from pathlib import Path
import sys

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))
from extraction.spider2_dbt.score import _load_matcher


def main():
    output = ROOT / 'runs/spider33_20261025/frozen_google_play_score_diagnostics_r1.json'
    if output.exists():
        raise ValueError('Keep existing diagnostics immutable.')
    public = ROOT / 'external/spider2-upstream/spider2-dbt'
    metadata = next(json.loads(line) for line in (public / 'evaluation_suite/gold/spider2_eval.jsonl').read_text(
        encoding='utf-8').splitlines() if json.loads(line)['instance_id'] == 'google_play001')
    parameters = metadata['evaluation']['parameters']
    reference = public / 'evaluation_suite/gold/google_play001' / parameters['gold']
    candidates = {
        'latest_native': ROOT / 'runs/spider33_20261025/project_sql_candidates_google_play_r2/recorded_native/submission/google_play001/google_play.duckdb',
        'fresh_native': ROOT / 'runs/spider33_20261025/project_sql_candidates_fresh_google_play_r1/recorded_native/submission/google_play001/google_play.duckdb',
        'fresh_caller_draft': ROOT / 'runs/spider33_20261025/project_sql_candidates_fresh_google_play_r1/caller_draft_with_public_ancestors/submission/google_play001/google_play.duckdb',
    }
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    matcher = _load_matcher(public)
    compare = matcher.__globals__['compare_pandas_table']
    rows = []
    with duckdb.connect(str(reference), read_only=True, config={'threads': 1}) as gold:
        for label, path in candidates.items():
            with duckdb.connect(str(path), read_only=True, config={'threads': 1}) as pred:
                for table, columns, ignore in zip(parameters['condition_tabs'], parameters['condition_cols'], parameters['ignore_orders']):
                    query = 'select * from "' + table.replace('"', '""') + '"'
                    expected = gold.execute(query).fetchdf()
                    actual = pred.execute(query).fetchdf()
                    failed = [str(expected.columns[index]) for index in columns
                              if not compare(actual, expected, condition_cols=[index], ignore_order=ignore)]
                    rows.append({'candidate': label, 'model': table, 'reference_rows': len(expected),
                                 'candidate_rows': len(actual), 'failed_scored_columns': failed,
                                 'full_table_match': bool(compare(actual, expected, condition_cols=columns, ignore_order=ignore))})
    report = {'kind': 'posthoc_scorer_aggregate_diagnostics_only', 'model_calls': 0, 'api_cost_usd': 0,
              'reference_row_values_exported': False, 'generation_used_reference_data': False,
              'candidates_already_frozen_and_scored_before_this_diagnostic': True, 'rows': rows}
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
