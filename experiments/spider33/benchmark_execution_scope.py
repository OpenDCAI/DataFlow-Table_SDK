"""Zero-model-cost comparison of scoped execution against full loading."""

import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

import duckdb
import pandas as pd


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))


def main():
    from tableflow.extraction.core.native_engine import execute_native_sql, load_native_tables, _execute_duckdb_query
    with tempfile.TemporaryDirectory(prefix='extraction-scope-benchmark-') as directory:
        specs = []
        with duckdb.connect() as db:
            for index in range(30):
                path = Path(directory) / f'table_{index}.parquet'
                db.execute("COPY (SELECT i AS id, i%7 AS category, CASE WHEN i%9=0 THEN NULL ELSE i*.5 END AS amount "
                           "FROM range(5000) t(i)) TO ? (FORMAT PARQUET)", [str(path)])
                specs.append({'type': 'parquet', 'connection_config': {'file_path': str(path), 'table_name': f'table_{index}'}})
        sql = 'SELECT category, SUM(amount) AS total FROM table_0 GROUP BY category ORDER BY category'
        elapsed = {'full_loading': [], 'scoped_loading': []}
        expected = _execute_duckdb_query(load_native_tables(specs), sql)
        for round_index in range(3):
            order = ('full_loading', 'scoped_loading') if round_index % 2 == 0 else ('scoped_loading', 'full_loading')
            for name in order:
                start = time.perf_counter()
                actual = (_execute_duckdb_query(load_native_tables(specs), sql) if name == 'full_loading'
                          else execute_native_sql(specs, sql))
                elapsed[name].append(time.perf_counter() - start)
                pd.testing.assert_frame_equal(actual, expected)
    result = {'model_calls': 0, 'datasources_available': 30, 'datasources_used': 1, 'rounds': 3,
              'identical_results_all_rounds': True, 'seconds': elapsed,
              'median_seconds': {name: statistics.median(values) for name, values in elapsed.items()},
              'scope': 'Synthetic execution-only benchmark, not an end-to-end latency or accuracy claim.'}
    path = ROOT / 'runs/spider33_20261022/execution_scope_benchmark.json'
    path.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
