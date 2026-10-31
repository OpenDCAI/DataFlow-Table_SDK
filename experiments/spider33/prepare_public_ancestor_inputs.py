"""Freeze documented public ancestor inputs, excluding agent-written outputs."""

import hashlib
import json
from pathlib import Path
import sys

import duckdb

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/spider33_20261025/public_ancestor_inputs_google_play_r2'
REPLAY = ROOT / 'runs/spider33_20261025/project_sql_candidates_google_play_r2/caller_draft_with_public_ancestors'
HISTORY = ROOT / 'runs/spider33_20261024/model_scope_transfer_google_play_r1/trials/proposal'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def ancestor_frontier(nodes, targets, *, written_paths, public_hashes, workspace, project_name):
    """Choose documented, unchanged public ancestors; not a score-based filter."""
    pending, closure = list(targets), set()
    while pending:
        identity = pending.pop()
        if identity in closure:
            continue
        closure.add(identity)
        pending.extend(nodes.get(identity, {}).get('depends_on', {}).get('nodes', []))
    selected, skipped = [], []
    changed = {identity for identity, node in nodes.items()
               if node.get('package_name') == project_name
               and node.get('original_file_path', '').replace('\\', '/') in written_paths}

    def depends_on_changed(identity):
        pending, visited = list(nodes[identity].get('depends_on', {}).get('nodes', [])), set()
        while pending:
            parent = pending.pop()
            if parent in changed:
                return True
            if parent not in visited:
                visited.add(parent)
                pending.extend(nodes.get(parent, {}).get('depends_on', {}).get('nodes', []))
        return False

    for identity in sorted(closure - set(targets)):
        node = nodes.get(identity)
        if not node or node.get('resource_type') not in {'model', 'seed'}:
            continue
        if depends_on_changed(identity):
            skipped.append({'node': identity, 'reason': 'depends_on_agent_generated_values'})
            continue
        relative = Path(node.get('original_file_path') or '')
        prefix = Path() if node['package_name'] == project_name else Path('dbt_packages') / node['package_name']
        source = (workspace / prefix / relative).resolve()
        if not source.is_relative_to(workspace.resolve()):
            raise ValueError('Public ancestor path escaped its workspace.')
        source_path = source.relative_to(workspace).as_posix()
        if (source_path in written_paths or source_path not in public_hashes or not source.is_file()
                or digest(source) != public_hashes[source_path]):
            skipped.append({'node': identity, 'reason': 'not_unchanged_public_input'})
            continue
        if node.get('config', {}).get('materialized') == 'ephemeral':
            skipped.append({'node': identity, 'reason': 'not_a_materialized_input'})
            continue
        if not node.get('columns') and node['resource_type'] != 'seed':
            skipped.append({'node': identity, 'reason': 'no_declared_column_metadata'})
            continue
        selected.append({'node': identity, 'name': node['name'], 'schema': node['schema'],
                         'table': node.get('alias') or node['name'], 'resource_type': node['resource_type'],
                         'source_path': source_path, 'source_sha256': public_hashes[source_path],
                         'description': node.get('description') or '', 'columns': node.get('columns') or {},
                         'depends_on': node.get('depends_on', {}).get('nodes', [])})
    return selected, skipped


def main():
    if OUTPUT.exists():
        raise ValueError('Existing input preparation must not be overwritten.')
    workspace = REPLAY / 'project'
    manifest = read(workspace / 'target/manifest.json')
    config = read(HISTORY / 'trial_config.json')
    record = json.loads((HISTORY / 'records.jsonl').read_text(encoding='utf-8').splitlines()[-1])
    writes = {event['arguments']['path'].replace('\\', '/') for event in record['metadata']['actions']
              if event['action'] == 'write_file' and event['response'].get('success') is True}
    nodes = manifest['nodes']
    targets = [identity for identity, node in nodes.items() if node.get('package_name') == manifest['metadata']['project_name']
               and node.get('original_file_path', '').replace('\\', '/') in writes]
    if len(targets) != 2:
        raise ValueError('Both agent-written targets must be excluded.')
    if writes != {nodes[identity]['original_file_path'].replace('\\', '/') for identity in targets}:
        raise ValueError('This preparation does not support agent changes to other project resources.')
    database_name = record['metadata']['workspace_preparation']['database']
    if any(digest(workspace / name) != expected for name, expected in config['public_input_hashes'].items()
           if name not in writes and name != database_name):
        raise ValueError('Other public configuration, macros, sources or data changed.')
    selected, skipped = ancestor_frontier(nodes, targets, written_paths=writes,
        public_hashes=config['public_input_hashes'], workspace=workspace,
        project_name=manifest['metadata']['project_name'])
    run_results = read(workspace / 'target/run_results.json')
    statuses = {row['unique_id']: row['status'] for row in run_results['results']}
    OUTPUT.mkdir(parents=True)
    database = workspace / database_name
    before = digest(database)
    specs, observations = [], []
    with duckdb.connect(str(database), read_only=True, config={'threads': 1}) as db:
        initial_database = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / config['task_id'] / database.name
        if digest(initial_database) != config['public_input_hashes'][database.name]:
            raise ValueError('Original public database changed.')
        db.execute("attach '" + str(initial_database).replace("'", "''") + "' as original_input (read_only)")
        original_relations = db.execute("select table_schema, table_name from information_schema.tables "
                                        "where table_catalog='original_input'").fetchall()
        if not original_relations:
            raise ValueError('No original database relations were verified.')
        for schema, table in original_relations:
            relation = quote(schema) + '.' + quote(table)
            delta = db.execute('select count(*) from ((select * from ' + relation +
                ' except all select * from original_input.' + relation + ') union all '
                '(select * from original_input.' + relation + ' except all select * from ' + relation + ')) delta').fetchone()[0]
            if delta:
                raise ValueError('Dependency build changed an original source relation.')
        for index, node in enumerate(selected):
            if node['resource_type'] == 'model' and statuses.get(node['node']) != 'success':
                raise ValueError('Public ancestor lacks a successful materialization receipt.')
            if node['resource_type'] == 'seed' and node['table'] not in {
                    row['table'] for row in record['metadata']['workspace_preparation']['source_columns']
                    if row['schema'] == node['schema']}:
                raise ValueError('Seed relation was not present in the official starting database.')
            relation = quote(node['schema']) + '.' + quote(node['table'])
            seed_difference = None
            if node['resource_type'] == 'seed':
                seed_difference = db.execute('select count(*) from ((select * from ' + relation +
                    ' except all select * from original_input.' + relation + ') union all '
                    '(select * from original_input.' + relation + ' except all select * from ' + relation + ')) delta').fetchone()[0]
                if seed_difference:
                    raise ValueError('An original seed relation changed during dependency preparation.')
            target = OUTPUT / f'input_{index:02d}.parquet'
            escaped = str(target).replace("'", "''")
            db.execute('copy (select * from ' + relation + ") to '" + escaped + "' (format parquet)")
            delta = db.execute('select count(*) from ((select * from ' + relation +
                " except all select * from read_parquet('" + escaped + "')) union all (select * from read_parquet('" +
                escaped + "') except all select * from " + relation + ')) delta').fetchone()[0]
            if delta:
                raise ValueError('Public ancestor export changed values or duplicates.')
            rows = db.execute('select count(*) from ' + relation).fetchone()[0]
            alias = node['name']
            if any(spec['name'] == alias for spec in specs):
                raise ValueError('Public ancestor names are ambiguous; do not choose one silently.')
            specs.append({'name': alias, 'type': 'parquet', 'connection_config': {
                'file_path': str(target), 'table_name': alias}})
            observations.append({**node, 'rows': rows, 'roundtrip_mismatches': delta,
                                 'original_seed_difference': seed_difference,
                                 'parquet_sha256': digest(target)})
    unchanged = digest(database) == before
    if not unchanged:
        raise ValueError('Read-only preparation changed the source database.')
    report = {'kind': 'public_ancestor_component_inputs_not_fresh_accuracy', 'model_calls': 0, 'api_cost_usd': 0,
              'task_id': config['task_id'], 'sources': observations, 'specs': specs, 'skipped': skipped,
              'excluded_agent_targets': targets, 'agent_target_values_exported': False,
              'reference_data_read': False, 'source_database_unchanged': unchanged,
              'source_database_sha256': before, 'dbt_manifest_sha256': digest(workspace / 'target/manifest.json'),
              'all_other_public_inputs_unchanged': True,
              'original_source_relations_unchanged': len(original_relations),
              'selected_using_score_labels': False, 'quality_improvement_verified': False}
    (OUTPUT / 'prepared.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'inputs': len(specs), 'columns': sum(len(node['columns']) for node in selected),
                      'sources': [(row['name'], row['rows']) for row in observations], 'model_calls': 0,
                      'skipped': skipped}))


if __name__ == '__main__':
    main()
