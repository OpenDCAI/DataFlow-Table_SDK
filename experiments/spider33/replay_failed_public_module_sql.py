"""Re-execute captured failed-module SQL on verified public-source exports, no LLM."""

import argparse
import hashlib
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from extraction.spider2_dbt.module_adapter import export_sources
from tableflow.extraction.core.native_engine import execute_native_sql
import launch_public_contract_pair as launch
import prepare_worklist_validation as prep


def replay():
    trial = launch.OUTPUT / 'trials/on'
    summary = prep.read(trial / 'summary.json')
    config = prep.read(trial / 'trial_config.json')
    project = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / launch.prepared.TASK
    databases = list(project.glob('*.duckdb'))
    if len(databases) != 1 or prep.digest(databases[0]) != config['public_input_hashes'][databases[0].name]:
        raise ValueError('An unchanged original public source database is required.')
    original = prep.digest(databases[0])
    rows = []
    with tempfile.TemporaryDirectory(prefix='tableflow-failed-sql-replay-') as temp:
        specs, _, observed = export_sources(project, Path(temp))
        for call in summary['record']['metadata']['extraction_module_calls']:
            if call.get('success') or not call.get('last_sql'):
                continue
            if observed != call['source_bridge']:
                raise ValueError('Public replay bridge differs from captured alias/schema/table/count evidence.')
            packet_file = trial / 'module-artifacts' / call['module_request']['snapshot_path']
            if prep.digest(packet_file) != call['module_request']['sha256']:
                raise ValueError('Captured actual module request changed.')
            packet = prep.read(packet_file)
            sql = call['last_sql']
            row = {'model_path': call['model_path'], 'sql_sha256': hashlib.sha256(sql.encode()).hexdigest(),
                   'module_request_sha256': prep.digest(packet_file)}
            try:
                frame = execute_native_sql(specs, sql)
                row.update(executed=True, rows=len(frame), columns=list(frame.columns),
                           missing_required_columns=[name for name in packet.get('required_columns') or []
                                                     if name not in frame.columns])
            except Exception as error:
                row.update(executed=False, execution_error_type=type(error).__name__,
                           execution_error_preview=str(error)[:800])
            rows.append(row)
    if prep.digest(databases[0]) != original:
        raise ValueError('Read-only export/replay changed public data.')
    return {'model_calls': 0, 'official_scoring_calls': 0, 'sql_or_source_modified': False,
            'original_database_sha256': original, 'actual_source_bridge_alias_rows_verified': True,
            'source_scope': 'Original public source export; alias/schema/table/count matches captured bridges. '
                'Not a complete proof of mutable invocation-time project state or semantic correctness.',
            'rows': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline SQL replay forbids HTTP')):
        report = replay()
    prep.write(args.output, report)
    print(json.dumps(report))
