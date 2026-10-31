"""Opt-in supplied-upstream execution before ordinary shared-budget generation."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

import duckdb

from build_declared_public_ancestors import ancestor_closure
from declared_dependency_hints import declared_dependency_hints
from extraction.spider2_dbt.module_adapter import quote
from worklist_declared_dependencies import DeclaredDependenciesWorklistGenerator


def prepare_ancestors(workspace, planned, database, execute):
    receipt = {'status': 'unsupported', 'model_calls': 0, 'commands': [],
               'original_relations_unchanged': False, 'missing_target_generated': False}
    roots = []
    for model in planned.get('models', []):
        hints = declared_dependency_hints(workspace, model['schema_path'], model['name'])
        if hints['unavailable'] or not hints['dependency_refs']:
            return {**receipt, 'reason': 'complete_existing_upstream_set_unavailable'}
        roots.extend(hints['dependency_refs'])
    roots = list(dict.fromkeys(roots))
    if not roots:
        return {**receipt, 'reason': 'no_declared_upstream_inputs'}
    database = Path(database).resolve()
    workspace = Path(workspace).resolve()
    if (not database.is_relative_to(workspace) or not database.is_file() or database.suffix != '.duckdb'
            or database.stat().st_size > 512 * 1024 ** 2 or Path(str(database) + '.wal').exists()):
        return {**receipt, 'reason': 'unsupported_database_snapshot'}
    missing = {model['name'] for model in planned['models']}
    manifest_path = workspace / 'target/manifest.json'
    previous_invocation = (json.loads(manifest_path.read_text(encoding='utf-8')).get('metadata', {}).get('invocation_id')
                           if manifest_path.exists() else None)
    changed = False
    with tempfile.TemporaryDirectory(prefix='tableflow-upstream-before-') as directory:
        before = Path(directory) / database.name
        shutil.copy2(database, before)
        try:
            def command(name, options):
                result = execute(workspace, {'command': name, 'options': options})
                receipt['commands'].append({'command': name, 'options': options, 'result': result})
                if result.get('success') is not True or result.get('validation_success') is not True:
                    raise ValueError('public_upstream_' + name + '_failed')
            command('parse', ['--no-partial-parse'])
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            invocation = manifest.get('metadata', {}).get('invocation_id')
            if not invocation or invocation == previous_invocation:
                raise ValueError('fresh_parse_manifest_required')
            identities, closure = ancestor_closure(manifest, roots, missing)
            changed = True
            command('run', ['--threads', '1', '--select', *['+' + name for name in roots], '--exclude', *sorted(missing)])
            results = json.loads((workspace / 'target/run_results.json').read_text(encoding='utf-8'))
            current = json.loads(manifest_path.read_text(encoding='utf-8'))
            if (not results.get('metadata', {}).get('invocation_id')
                    or results['metadata']['invocation_id'] != current.get('metadata', {}).get('invocation_id')
                    or results['metadata']['invocation_id'] == invocation):
                raise ValueError('fresh_run_manifest_receipt_required')
            statuses = {row['unique_id']: row['status'] for row in results['results']}
            if set(statuses) - closure or any(statuses.get(identity) != 'success' for identity in identities):
                raise ValueError('run_receipt_outside_declared_closure')
            if any((workspace / row['suggested_path']).exists() for row in planned['models']):
                raise ValueError('missing_target_unexpectedly_written')
            with duckdb.connect(str(database), read_only=True, config={'threads': 1}) as db:
                db.execute("ATTACH '" + str(before).replace("'", "''") + "' AS original_input (READ_ONLY)")
                originals = db.execute("SELECT table_schema,table_name FROM information_schema.tables "
                                       "WHERE table_catalog='original_input'").fetchall()
                timer = threading.Timer(20, db.interrupt)
                timer.start()
                try:
                    for schema, table in originals:
                        relation = quote(schema) + '.' + quote(table)
                        current_schema = [row[:2] for row in db.execute('DESCRIBE SELECT * FROM ' + relation).fetchall()]
                        original_schema = [row[:2] for row in db.execute('DESCRIBE SELECT * FROM original_input.' + relation).fetchall()]
                        if current_schema != original_schema:
                            raise ValueError('original_input_schema_changed')
                        difference = db.execute('SELECT count(*) FROM ((SELECT * FROM ' + relation
                            + ' EXCEPT ALL SELECT * FROM original_input.' + relation + ') UNION ALL '
                            + '(SELECT * FROM original_input.' + relation + ' EXCEPT ALL SELECT * FROM '
                            + relation + ')) d').fetchone()[0]
                        if difference:
                            raise ValueError('original_input_rows_changed')
                    for identity in identities:
                        node = current['nodes'][identity]
                        db.execute('SELECT * FROM ' + quote(node['schema']) + '.' + quote(node.get('alias') or node['name'])
                                   + ' LIMIT 0')
                finally:
                    timer.cancel()
                    timer.join()
            return {**receipt, 'status': 'prepared', 'reason': '', 'prepared_input_names': roots,
                    'original_relations_unchanged': len(originals), 'original_database_restored': False}
        except (ValueError, KeyError, OSError, duckdb.Error, subprocess.TimeoutExpired) as error:
            # A failed/partial upstream build must not silently change fallback inputs.
            shutil.copy2(before, database)
            return {**receipt, 'reason': str(error)[:800], 'original_database_restored': True,
                    'materialization_attempted': changed}


class MaterializedDependenciesWorklistGenerator(DeclaredDependenciesWorklistGenerator):
    def run(self, task, *, workspace):
        if self.profile != 'enhanced' or self.module_input_mode != 'logical':
            raise ValueError('This experimental route requires explicit enhanced/logical input configuration.')
        self._upstream_checked = False
        return super().run(task, workspace=workspace)

    def _request_action(self, messages, allowed_actions, **kwargs):
        if not self._upstream_checked:
            self._upstream_checked = True
            planned = self.runtime_metadata['public_worklist']
            preparation = self.runtime_metadata['workspace_preparation']
            workspace = self._declared_dependency_workspace
            receipt = prepare_ancestors(workspace, planned, workspace / preparation['database'], self._run_dbt)
            self.runtime_metadata['public_ancestor_preparation'] = receipt
            messages.append({'role': 'user', 'content': 'Supplied-upstream execution receipt:\n' + json.dumps({
                key: value for key, value in receipt.items() if key != 'commands'}) +
                '\nPrepared tables come from supplied SQL, not solved targets or guaranteed business correctness.'})
        return super()._request_action(messages, allowed_actions, **kwargs)
