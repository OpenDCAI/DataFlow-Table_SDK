"""Offline DBT ancestor execution from locked public inputs; never solve missing models."""

import argparse
from pathlib import Path
import os
import re
import subprocess
import time
from unittest.mock import patch

import duckdb

from declared_dependency_hints import declared_dependency_hints
from public_model_worklist import worklist
from extraction.spider2_dbt.resources import materialize_public_workspace
from extraction.spider2_dbt.preflight import load_tasks
from extraction.spider2_dbt.module_adapter import prepare_module_workspace, quote
import prepare_worklist_validation as prep


def ancestor_closure(manifest, references, forbidden_models):
    nodes = {**manifest['nodes'], **manifest.get('sources', {})}
    roots = []
    for name in references:
        matches = [identity for identity, node in nodes.items()
                   if node.get('name') == name and node.get('resource_type') == 'model']
        if len(matches) != 1:
            raise ValueError('Ambiguous or unavailable declared model: ' + name)
        roots.append(matches[0])
    pending, visited = list(roots), set()
    while pending:
        identity = pending.pop()
        if identity in visited:
            continue
        node = nodes[identity]
        if node.get('name') in forbidden_models:
            raise ValueError('Upstream closure depends on an excluded missing target.')
        if node.get('resource_type') not in {'model', 'source', 'seed'}:
            raise ValueError('Unsupported upstream resource type.')
        text = node.get('raw_code') or node.get('raw_sql') or ''
        if re.search(r'\b(?:current_date|current_timestamp|now|random|uuid|nextval|run_started_at)\b', text, re.I):
            raise ValueError('Clock or nondeterministic upstream requires separate proof.')
        visited.add(identity)
        for parent in node.get('depends_on', {}).get('nodes', []):
            if parent not in nodes:
                raise ValueError('Incomplete upstream manifest closure.')
            pending.append(parent)
    return roots, visited


def build(task_id, model_name, output):
    root = prep.ROOT / 'external/spider2-upstream/spider2-dbt'
    tasks = {task.instance_id: task for task in load_tasks(root / 'examples/spider2-dbt.jsonl')}
    output = output.resolve()
    if task_id not in tasks or output.exists() or not output.is_relative_to(prep.ROOT / 'runs'):
        raise ValueError('An existing public task and a fresh owned output are required.')
    public = root / 'examples' / task_id
    locks = prep.read(prep.ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3/public_input_lock.json')[task_id]
    if any(prep.digest(public / name) != sha for name, sha in locks.items()):
        raise ValueError('Original public input lock differs.')
    planned = worklist(public)
    models = [row for row in planned.get('models', []) if model_name is None or row['name'] == model_name]
    if not models or model_name is not None and len(models) != 1:
        raise ValueError('A declared missing model set is required.')
    hints_by_model = {row['name']: declared_dependency_hints(public, row['schema_path'], row['name']) for row in models}
    if any(not hints['dependency_refs'] or hints['unavailable'] for hints in hints_by_model.values()):
        raise ValueError('Complete unambiguous direct public definitions required; missing target dependencies need scheduling.')
    references = list(dict.fromkeys(name for hints in hints_by_model.values() for name in hints['dependency_refs']))
    workspace = materialize_public_workspace(tasks[task_id], spider2_dbt_root=root, workspace=output / 'project')
    preparation = prepare_module_workspace(workspace)
    environment = {**os.environ, 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
                   'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
    dbt = str(prep.ROOT / '.venv-spider-dbt/Scripts/dbt.exe')
    commands = []

    def execute(command, options):
        argv = [dbt, command, '--threads', '1', *options, '--project-dir', str(workspace),
                '--profiles-dir', str(workspace)]
        started = time.monotonic()
        completed = subprocess.run(argv, cwd=workspace, env=environment, capture_output=True,
            text=True, encoding='utf-8', errors='replace', timeout=180, check=False)
        log = output / (command + '.log')
        log.write_text((completed.stdout or '') + '\n' + (completed.stderr or ''), encoding='utf-8')
        commands.append({'command': command, 'options': options, 'returncode': completed.returncode,
                         'seconds': time.monotonic() - started, 'log_sha256': prep.digest(log)})
        return completed.returncode

    report = {'task_id': task_id, 'missing_model': model_name, 'model_calls': 0, 'api_cost_usd': 0,
              'missing_models': [row['name'] for row in models],
              'declared_upstream_by_model': {name: row['dependency_refs'] for name, row in hints_by_model.items()},
              'official_scoring_calls': 0, 'missing_model_generated': False, 'commands': commands,
              'scope': 'Public ancestor preparation only, not a complete task, model result or quality gain.'}
    try:
        if execute('parse', ['--no-partial-parse']):
            report.update(status='unsupported', reason='public_parse_failed')
            return report
        manifest = prep.read(workspace / 'target/manifest.json')
        roots, closure = ancestor_closure(manifest, references, {row['name'] for row in planned['models']})
        report.update(declared_roots=roots, closure_nodes=len(closure))
        if execute('run', ['--select', *['+' + name for name in references],
                           '--exclude', *[row['name'] for row in planned['models']]]):
            report.update(status='unsupported', reason='unmodified_public_upstream_build_failed')
            return report
        result = prep.read(workspace / 'target/run_results.json')
        statuses = {row['unique_id']: row['status'] for row in result['results']}
        if any(statuses.get(identity) != 'success' for identity in roots) or set(statuses) - closure:
            raise ValueError('Run receipt differs from the declared upstream closure.')
        database = workspace / preparation['database']
        original_database = public / database.name
        exports = []
        with duckdb.connect(str(database), read_only=True, config={'threads': 1}) as db:
            db.execute("ATTACH '" + str(original_database).replace("'", "''") + "' AS original_input (READ_ONLY)")
            original_relations = db.execute("SELECT table_schema,table_name FROM information_schema.tables "
                "WHERE table_catalog='original_input'").fetchall()
            for schema, table in original_relations:
                relation = quote(schema) + '.' + quote(table)
                delta = db.execute('SELECT COUNT(*) FROM ((SELECT * FROM ' + relation
                    + ' EXCEPT ALL SELECT * FROM original_input.' + relation + ') UNION ALL '
                    + '(SELECT * FROM original_input.' + relation + ' EXCEPT ALL SELECT * FROM ' + relation + ')) d').fetchone()[0]
                if delta:
                    raise ValueError('Public upstream execution changed an original source relation.')
            for index, identity in enumerate(roots):
                node = manifest['nodes'][identity]
                relation = quote(node['schema']) + '.' + quote(node.get('alias') or node['name'])
                target = output / ('input_' + str(index) + '.parquet')
                db.execute('COPY (SELECT * FROM ' + relation + ') TO ? (FORMAT PARQUET)', [str(target)])
                columns = db.execute('DESCRIBE SELECT * FROM ' + relation).fetchall()
                rows = db.execute('SELECT COUNT(*) FROM ' + relation).fetchone()[0]
                delta = db.execute('SELECT COUNT(*) FROM ((SELECT * FROM ' + relation
                    + ' EXCEPT ALL SELECT * FROM read_parquet(?)) UNION ALL '
                    + '(SELECT * FROM read_parquet(?) EXCEPT ALL SELECT * FROM ' + relation + ')) d',
                    [str(target), str(target)]).fetchone()[0]
                if delta:
                    raise ValueError('Ancestor export changed values or multiplicities.')
                exports.append({'name': node['name'], 'type': 'parquet',
                    'connection_config': {'file_path': str(target), 'table_name': node['name']},
                    'rows': rows, 'columns': [row[0] for row in columns], 'sha256': prep.digest(target),
                    'roundtrip_mismatches': delta})
        if any((workspace / row['suggested_path']).exists() for row in planned['models']):
            raise ValueError('Missing target unexpectedly written during ancestor execution.')
        report.update(status='prepared', inputs=exports, original_relations_unchanged=len(original_relations),
                      original_database_sha256=prep.digest(original_database))
        return report
    finally:
        unchanged = all(prep.digest(public / name) == sha for name, sha in locks.items())
        report['original_public_files_unchanged'] = unchanged
        prep.write(output / 'report.json', report)
        if not unchanged:
            raise ValueError('Original public input unexpectedly changed.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task-id', required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--model-name')
    selection.add_argument('--all-missing-models', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline preparation forbids HTTP')):
        outcome = build(args.task_id, args.model_name, args.output)
    print(__import__('json').dumps(outcome))
