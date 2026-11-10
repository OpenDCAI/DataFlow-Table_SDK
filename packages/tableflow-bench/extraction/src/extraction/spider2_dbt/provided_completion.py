"""Public-contract coverage for an explicitly allowed original-database route.

This is a provided-input baseline, never a SQL-generation or freshness proof.
No score metadata, task IDs or expected data values enter this decision.
"""

from collections import defaultdict
from pathlib import Path

import duckdb
import yaml

from .module_context import load_public_yaml
from .provided_results import fingerprint


def trial_proof_ready(proof, completion_mode='off'):
    if proof.get('ready_for_model') is True:
        return True
    receipt = proof.get('provided_completion_probe') or {}
    return (completion_mode == 'all_missing' and proof.get('ready_for_trial') is True
            and proof.get('pipeline') == 'provided_input_database_reuse_baseline'
            and receipt.get('status') == 'ready' and receipt.get('origin') == 'provided_at_start'
            and bool(receipt.get('covered_models')))


def _project_enabled(value):
    return isinstance(value, dict) and any(
        key in {'enabled', '+enabled'} or _project_enabled(child) for key, child in value.items())


def plan_provided_database(workspace, *, allow_reuse=False):
    result = {'status': 'unsupported', 'reason': 'reuse_not_enabled', 'model_calls': 0,
        'sql_reasoning': False, 'semantic_equivalence_certified': False,
        'mechanism': 'provided_input_database_reuse_baseline'}
    if allow_reuse is not True:
        return result
    root = Path(workspace).resolve()
    files, contracts, implementations = {}, defaultdict(list), defaultdict(list)
    try:
        project_file = root / 'dbt_project.yml'
        if project_file.is_symlink() or not project_file.resolve().is_relative_to(root):
            raise ValueError('unsafe_project_file')
        project = load_public_yaml(project_file)
        if not isinstance(project, dict) or _project_enabled(project.get('models')):
            raise ValueError('unsupported_project_configuration')
        files['dbt_project.yml'] = fingerprint(project_file)
        paths = project.get('model-paths', ['models'])
        if not isinstance(paths, list) or not paths or any(not isinstance(path, str) for path in paths):
            raise ValueError('invalid_model_paths')
        seen = set()
        for path in paths:
            directory = root / path
            if directory.is_symlink() or not directory.resolve().is_relative_to(root):
                raise ValueError('unsafe_model_path')
            for file in sorted(directory.rglob('*')):
                if not file.is_file() or file.suffix.lower() not in {'.sql', '.py', '.yml', '.yaml'}:
                    continue
                if file.is_symlink() or not file.resolve().is_relative_to(root):
                    raise ValueError('unsafe_model_file')
                if file.resolve() in seen:
                    raise ValueError('overlapping_model_paths')
                seen.add(file.resolve())
                if len(seen) > 1000 or file.stat().st_size > 1_000_000:
                    raise ValueError('public_metadata_budget')
                relative = file.relative_to(root).as_posix()
                files[relative] = fingerprint(file)
                if file.suffix.lower() in {'.sql', '.py'}:
                    implementations[file.stem.casefold()].append(relative)
                    continue
                body = load_public_yaml(file)
                if not isinstance(body, dict) or not isinstance(body.get('models', []), list):
                    raise ValueError('invalid_public_models')
                for model in body.get('models', []):
                    if not isinstance(model, dict) or not isinstance(model.get('name'), str) or not model['name']:
                        raise ValueError('invalid_public_model_identity')
                    config = model.get('config') or {}
                    if not isinstance(config, dict):
                        raise ValueError('invalid_public_model_configuration')
                    enabled = config.get('enabled', model.get('enabled', True))
                    if enabled is False:
                        continue
                    if enabled is not True or 'versions' in model or any(
                            key in config for key in ('alias', 'schema', 'database')):
                        raise ValueError('unresolved_public_model_configuration')
                    contracts[model['name'].casefold()].append(model)
        if any(len(rows) != 1 for rows in contracts.values()) or any(
                len(implementations[name]) > 1 for name in contracts):
            raise ValueError('ambiguous_public_model_identity')
        missing = [rows[0] for name, rows in sorted(contracts.items()) if not implementations[name]]
        if not missing:
            raise ValueError('no_missing_declared_models')
        databases = list(root.glob('*.duckdb'))
        if len(databases) != 1 or databases[0].is_symlink() or not databases[0].resolve().is_relative_to(root):
            raise ValueError('one_owned_starting_database_required')
        database = databases[0]
        source_hash = fingerprint(database)
        relations = defaultdict(list)
        with duckdb.connect(str(database), read_only=True,
                config={'enable_external_access': 'false', 'threads': '1'}) as connection:
            for schema, table, column in connection.execute(
                    'SELECT table_schema,table_name,column_name FROM information_schema.columns '
                    "WHERE table_catalog=current_database() AND table_schema NOT IN ('information_schema','pg_catalog')"
                    ' ORDER BY table_schema,table_name,ordinal_position').fetchall():
                if not relations[table.casefold()] or relations[table.casefold()][-1]['namespace'] != schema:
                    relations[table.casefold()].append({'namespace': schema, 'columns': []})
                relations[table.casefold()][-1]['columns'].append(column)
        covered = []
        for model in missing:
            declared = model.get('columns')
            if not isinstance(declared, list) or not declared or any(
                    not isinstance(row, dict) or not isinstance(row.get('name'), str) or not row['name'] for row in declared):
                raise ValueError('missing_explicit_column_contract')
            matches = relations[model['name'].casefold()]
            if len(matches) != 1:
                raise ValueError('missing_or_ambiguous_provided_relation')
            available = {name.casefold() for name in matches[0]['columns']}
            if {row['name'].casefold() for row in declared} - available:
                raise ValueError('incomplete_provided_columns')
            covered.append({'name': model['name'], 'namespace': matches[0]['namespace'],
                            'required_columns': [row['name'] for row in declared]})
        if fingerprint(database) != source_hash or any(fingerprint(root / name) != value for name, value in files.items()):
            raise ValueError('provided_inputs_changed_during_planning')
        return {**result, 'status': 'ready', 'reason': 'all_missing_public_contracts_covered',
            'path': database.name, 'sha256': source_hash, 'origin': 'provided_at_start',
            'covered_models': covered, 'public_file_hashes': files,
            'scope': 'Reuse the provided database unchanged. Name/schema coverage alone does not certify '
                     'business equivalence or freshness. Count and report this as a no-model baseline, '
                     'not a SQL-reasoning improvement or a model-produced delivery.'}
    except (ValueError, OSError, yaml.YAMLError, duckdb.Error) as exc:
        return {**result, 'reason': str(exc)[:200] if isinstance(exc, ValueError) else type(exc).__name__}
