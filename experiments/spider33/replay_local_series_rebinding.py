"""Replay an archived rejected candidate through old/new rebinding, no model calls."""

import argparse
import ast
import hashlib
import json
from pathlib import Path
import threading
import zipfile
from unittest.mock import patch

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from extraction.spider2_dbt.module_adapter import physical_sql
import launch_public_contract_pair as launch
import prepare_worklist_validation as prep

MEMBER = 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_adapter.py'


def replay():
    output = launch.OUTPUT
    terminal = prep.read(output / 'terminal_accounting_audit.json')
    if not terminal['supervisor_unchanged']:
        raise ValueError('A closed unchanged paid supervisor is required.')
    summary_path = output / 'trials/off/summary.json'
    summary = prep.read(summary_path)
    failed = [item for item in summary['record']['metadata']['last_actions']
              if 'Unexposed physical relation in module SQL: GENERATE_SERIES' in str(
                  (item.get('response') or {}).get('error') or '')]
    if len(failed) != 1:
        raise ValueError('Require the actual isolated series rejection, not a hypothetical case.')
    target = failed[0]['arguments']['path'].replace('\\', '/')
    candidates = [call for call in summary['record']['metadata']['extraction_module_calls']
                  if call['model_path'].replace('\\', '/') == target]
    call = candidates[0]
    sql = call['last_sql']
    bindings = {item['alias']: (item['schema'], item['table']) for item in call['source_bridge']}
    with zipfile.ZipFile(output / 'runtime.zip') as archive:
        old_source = archive.read(MEMBER)
    module = ast.parse(old_source.decode('utf-8'))
    function = next(node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == 'physical_sql')
    scope = {'sqlglot': sqlglot, 'exp': exp, 'traverse_scope': traverse_scope}
    exec(compile(ast.Module(body=[function], type_ignores=[]), '<archived physical_sql>', 'exec'), scope)
    try:
        scope['physical_sql'](sql, bindings)
    except ValueError as error:
        old_error = str(error)
    else:
        raise ValueError('Archived rejection did not reproduce.')
    rewritten = physical_sql(sql, bindings)
    project = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / launch.prepared.TASK
    databases = list(project.glob('*.duckdb'))
    if len(databases) != 1:
        raise ValueError('One original public database required.')
    database = databases[0]
    config = prep.read(output / 'trials/off/trial_config.json')
    before = prep.digest(database)
    if before != config['public_input_hashes'][database.name]:
        raise ValueError('Original public input changed.')
    with duckdb.connect(str(database), read_only=True,
                        config={'threads': 1, 'enable_external_access': False, 'memory_limit': '256MB'}) as connection:
        timer = threading.Timer(5, connection.interrupt)
        timer.start()
        try:
            cursor = connection.execute(rewritten)
            columns = [item[0] for item in cursor.description]
            count = len(cursor.fetchall())
        finally:
            timer.cancel()
            timer.join()
    if prep.digest(database) != before:
        raise ValueError('Read-only replay modified public data.')
    return {'model_calls': 0, 'official_scoring_calls': 0, 'data_modified': False,
        'sql_regenerated_or_semantically_repaired': False, 'original_summary_sha256': prep.digest(summary_path),
        'archived_adapter_sha256': hashlib.sha256(old_source).hexdigest(),
        'current_adapter_sha256': prep.digest(prep.ROOT / MEMBER),
        'selected_native_sql_sha256': hashlib.sha256(sql.encode('utf-8')).hexdigest(),
        'original_public_database_sha256': before, 'old_rebinding_error': old_error,
        'new_rebinding': 'accepted_pure_series_without_adding_a_datasource',
        'new_read_only_execution': {'success': True, 'rows': count, 'columns': columns},
        'scope': 'One real adapter false rejection removed. Not a rescued task, new model run or semantic-correctness proof.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids HTTP')):
        report = replay()
    prep.write(args.output, report)
    print(json.dumps(report))
