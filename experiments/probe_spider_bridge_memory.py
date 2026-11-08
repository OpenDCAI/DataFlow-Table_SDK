"""Zero-model exact Parquet round-trip probe using bounded spillable DuckDB execution."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
import time

import duckdb
import psutil

from eval_file_io import write_json_atomic


def quote(value):
    return '"' + value.replace('"', '""') + '"'


def run(database, output):
    if output.exists():
        raise ValueError('Fresh isolated probe output required.')
    if psutil.disk_usage(output.anchor).free < 10 * 1024 ** 3:
        raise ValueError('Keep at least 10GiB disk headroom before this offline probe.')
    output.mkdir(parents=True)
    started = time.monotonic()
    config = {'memory_limit': '512MiB', 'threads': '1', 'temp_directory': str(output / 'spill'),
              'max_temp_directory_size': '6GiB'}
    def progress(state, **values):
        write_json_atomic(output / 'progress.json', {'state': state, 'checked_utc': datetime.now(timezone.utc).isoformat(),
            'model_calls': 0, 'elapsed_seconds': time.monotonic() - started,
            'rss_mib': psutil.Process().memory_info().rss / 1048576, **values})
    progress('opening_readonly_public_database')
    with database.open('rb') as handle:
        source_sha256 = hashlib.file_digest(handle, 'sha256').hexdigest()
    summary = {'kind': 'offline_full_relation_memory_probe_not_score', 'source_database_sha256': source_sha256,
               'model_calls': 0, 'source_modified': False, 'engine_configuration': config,
               'algorithm': 'Full COPY and symmetric EXCEPT ALL; no sampling, row limit, dtype coercion or SQL repair.'}
    try:
        with duckdb.connect(str(database), read_only=True, config=config) as connection:
            rows = connection.execute('SELECT schema_name,table_name,estimated_size,column_count FROM duckdb_tables() '
                                      'WHERE NOT internal').fetchall()
            if not rows:
                raise ValueError('No physical relation for this generic diagnostic.')
            schema, table, estimated_rows, columns = max(rows, key=lambda row: row[2] * row[3])
            physical = quote(schema) + '.' + quote(table)
            exported = output / 'roundtrip.parquet'
            escaped = str(exported).replace("'", "''")
            summary['relation'] = {'schema': schema, 'table': table, 'estimated_rows': estimated_rows, 'columns': columns}
            timer = threading.Timer(300, connection.interrupt)
            timer.daemon = True
            timer.start()
            try:
                progress('copying_full_relation', relation=summary['relation'])
                connection.execute(f"COPY (SELECT * FROM {physical}) TO '{escaped}' (FORMAT PARQUET)")
                progress('verifying_full_relation', parquet_bytes=exported.stat().st_size)
                count = connection.execute(f'SELECT COUNT(*) FROM {physical}').fetchone()[0]
                mismatch = connection.execute(
                    f"SELECT COUNT(*) FROM ((SELECT * FROM {physical} EXCEPT ALL SELECT * FROM read_parquet('{escaped}')) "
                    f"UNION ALL (SELECT * FROM read_parquet('{escaped}') EXCEPT ALL SELECT * FROM {physical}))").fetchone()[0]
                summary.update(success=mismatch == 0, exact_rows=count, symmetric_roundtrip_mismatches=mismatch,
                               parquet_bytes=exported.stat().st_size)
            finally:
                timer.cancel()
    except Exception as error:
        summary.update(success=False, error_type=type(error).__name__, error=str(error)[:2000])
    summary['elapsed_seconds'] = time.monotonic() - started
    write_json_atomic(output / 'summary.json', summary)
    progress('closed', success=summary['success'])
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    run(args.database.resolve(strict=True), args.output.resolve())
