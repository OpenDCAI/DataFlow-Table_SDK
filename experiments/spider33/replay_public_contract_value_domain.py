"""Compare native SQL constraints with actual DataFrame-to-Entry value semantics."""

import argparse
from collections import Counter
import json
from pathlib import Path
import threading
import time
from unittest.mock import patch

import duckdb

from tableflow.extraction.core.native_engine import _rows_from_dataframe
from tableflow.extraction.core.output_contract import validate_output_contract
from extraction.spider2_dbt.module_adapter import model_contract
import audit_public_output_constraints as audit
import prepare_worklist_validation as prep
from public_output_test_contract import derive_output_contract
from summarize_worklist_continuation import valid_completed_outcome


def signature(report):
    return sorted((item['kind'], tuple(item['columns']), item.get('violating_rows'))
                  for item in report.get('violations', []))


def compare_relation(database, schema, table, contract, *, maximum_rows=20000):
    started = time.perf_counter()
    relation = audit.quote(schema) + '.' + audit.quote(table)
    count = database.execute('SELECT COUNT(*) FROM ' + relation).fetchone()[0]
    if count > maximum_rows:
        return {'status': 'unverified_row_budget', 'row_count': count, 'maximum_rows': maximum_rows}
    native = audit.check_relation(database, schema, table, contract)
    frame = database.execute('SELECT * FROM ' + relation).fetchdf()
    if frame.memory_usage(deep=True).sum() > 32 * 1024 ** 2:
        return {'status': 'unverified_memory_budget', 'row_count': count}
    result = {'columns': list(frame.columns), 'data': _rows_from_dataframe(frame), 'row_count': len(frame)}
    python = validate_output_contract(result, contract)
    agrees = native['status'] == python['status'] and signature(native) == signature(python)
    return {'status': 'agreed' if agrees else 'semantics_disagreed',
            'row_count': count, 'native_status': native['status'], 'python_status': python['status'],
            'native_violations': native['violations'], 'python_violations': python['violations'],
            'python_unverified': python['unverified'],
            'dataframe_dtypes': {str(name): str(dtype) for name, dtype in frame.dtypes.items()},
            'elapsed_seconds': time.perf_counter() - started, 'data_modified': False}


def replay(report_path):
    progress = prep.read(report_path)
    rows = []
    for job in progress['jobs']:
        if not valid_completed_outcome(job):
            continue
        source = audit.verified_summary(job)
        summary = prep.read(source)
        models = list(dict.fromkeys(item['model_path'].replace('\\', '/')
            for item in summary['record'].get('metadata', {}).get('extraction_module_calls', [])
            if item.get('model_path')))
        candidates = list((source.parent / 'submission' / job['task_id']).rglob('*.duckdb'))
        if len(candidates) != 1 or candidates[0].stat().st_size > 512 * 1024 ** 2:
            rows.append({'task_id': job['task_id'], 'status': 'unverified_candidate_database'})
            continue
        public = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / job['task_id']
        with duckdb.connect(str(candidates[0]), read_only=True, config={'threads': 1}) as database:
            relations = database.execute('SELECT table_schema,table_name FROM information_schema.tables').fetchall()
            for model in models:
                path = (public / model).resolve()
                if not path.is_relative_to(public.resolve()) or path.suffix != '.sql':
                    raise ValueError('Unexpected public model path.')
                row = {'task_id': job['task_id'], 'model_path': model,
                       'official_correct': bool(job['score'])}
                try:
                    proposed = derive_output_contract(model_contract(public, path))
                except ValueError:
                    rows.append({**row, 'status': 'unverified_public_interface'})
                    continue
                contract = proposed['output_contract']
                if not contract['not_null'] and not contract['unique']:
                    rows.append({**row, 'status': 'no_strong_declared_constraints'})
                    continue
                matches = [item for item in relations if item[1].casefold() == path.stem.casefold()]
                if len(matches) != 1:
                    rows.append({**row, 'status': 'unverified_relation_identity'})
                    continue
                timer = threading.Timer(5, database.interrupt)
                timer.start()
                try:
                    row.update(compare_relation(database, *matches[0], contract))
                except duckdb.Error as error:
                    row.update(status='unverified_query', error_type=type(error).__name__)
                finally:
                    timer.cancel()
                    timer.join()
                rows.append(row)
    return {'source_report_sha256': prep.digest(report_path), 'model_calls': 0, 'data_modified': False,
            'code_sha256': {str(path.relative_to(prep.ROOT)): prep.digest(path) for path in (
                Path(__file__), prep.ROOT / 'src/tableflow/extraction/core/output_contract.py',
                prep.ROOT / 'experiments/spider33/public_output_test_contract.py')},
            'status_counts': dict(Counter(row['status'] for row in rows)),
            'semantics_disagreements': [row for row in rows if row['status'] == 'semantics_disagreed'],
            'scope': 'Exact saved output-domain replay only; not new accuracy or proof for future value domains.',
            'rows': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids HTTP')):
        report = replay(args.report)
    prep.write(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
