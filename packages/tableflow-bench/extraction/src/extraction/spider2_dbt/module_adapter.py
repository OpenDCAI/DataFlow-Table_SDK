"""DBT project harness with mandatory public ExtractionEntry SQL generation.

This is a new paired-module experiment, not the historical project-agent score.
The common outer agent proposes a model edit; only the selected product module
can generate the executable SELECT that is written to the project.
"""

from dataclasses import dataclass, field
from collections import Counter
import hashlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import tempfile
from uuid import uuid4
import yaml

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .runner import OurDbtGenerator, _safe_relative
from .module_context import logical_dependency_context, module_question, module_documentation, load_public_yaml, model_intent_text
from .public_docs import public_documentation_blocks
from .engine_budget import bridge_connection_config


def quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def source_binding_sql(binding: dict) -> str:
    if binding['policy'] == 'existing_raw_relation_ephemeral_passthrough':
        config = "{{ config(materialized='ephemeral') }}"
    elif binding['policy'] == 'existing_raw_relation_introspectable_view':
        alias = binding['relation_alias']
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', alias):
            raise ValueError('Unsafe owned binding alias')
        config = "{{ config(materialized='view', alias='" + alias + "') }}"
    else:
        raise ValueError('Unrecognized source-binding policy')
    return config + '\nSELECT * FROM ' + quote(binding['source_schema']) + '.' + quote(binding['source_table']) + '\n'


def prepare_module_workspace(workspace: Path) -> dict:
    """Bind existing raw relations to unresolved DBT refs, without deriving data."""
    databases = sorted(workspace.glob('*.duckdb'))
    if len(databases) != 1:
        raise ValueError('One unambiguous project database is required.')
    ignored = {'target', 'logs', '.git', '__pycache__'}
    sql_files = [p for p in workspace.rglob('*.sql') if not ignored.intersection(p.relative_to(workspace).parts)]
    names = {p.stem for p in sql_files}
    names.update(p.stem for p in workspace.rglob('*.py')
                 if 'models' in p.relative_to(workspace).parts
                 and not ignored.intersection(p.relative_to(workspace).parts))
    names.update(p.stem for p in workspace.rglob('*.csv') if 'dbt_packages' not in p.parts)
    refs, introspected_refs = set(), set()
    for file in sql_files:
        if 'dbt_packages' in file.relative_to(workspace).parts:
            continue
        text = file.read_text(encoding='utf-8')
        refs.update(re.findall(r'''\bref\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*\)''', text))
        introspected_refs.update(re.findall(
            r'''\bget_column_values\(\s*(?:table\s*=\s*)?ref\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*\)''', text))
    with duckdb.connect(str(databases[0]), read_only=True) as connection:
        relations = connection.execute("SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_catalog=current_database() AND table_schema NOT IN ('information_schema','pg_catalog')").fetchall()
        columns = connection.execute("SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_catalog=current_database() AND table_schema NOT IN ('information_schema','pg_catalog') "
            'ORDER BY table_schema, table_name, ordinal_position').fetchall()
    counts = Counter(name for _, name in relations)
    created = []
    for schema, name in sorted(relations):
        if name not in refs - names or counts[name] != 1:
            continue
        file = workspace / 'models/_tableflow_source_bindings' / (name + '.sql')
        file.parent.mkdir(parents=True, exist_ok=True)
        binding = {'path': file.relative_to(workspace).as_posix(), 'source_schema': schema,
                   'source_table': name, 'policy': 'existing_raw_relation_ephemeral_passthrough'}
        if name in introspected_refs:
            alias = '__tableflow_binding_' + name
            while alias in counts or alias in names or alias in refs:
                alias += '_'
            counts[alias] += 1
            binding.update(policy='existing_raw_relation_introspectable_view', relation_alias=alias)
        file.write_text(source_binding_sql(binding), encoding='utf-8')
        created.append(binding)
    return {'raw_source_bindings': created, 'database': databases[0].name,
            'source_columns': [dict(zip(('schema', 'table', 'column', 'type'), row)) for row in columns]}


def public_project_context(workspace: Path, preparation: dict, *, max_characters: int = 12000,
                           objective: str = '', context_mode: str = 'prefix') -> dict:
    """Batch public discovery, not answer generation, equally for both profiles."""
    allowed = {'.md', '.yml', '.yaml', '.sql'}
    ignored = {'dbt_packages', 'target', 'logs', '.git', '__pycache__'}
    files = sorted(p for p in workspace.rglob('*') if p.is_file() and p.suffix.lower() in allowed
                   and not ignored.intersection(p.relative_to(workspace).parts)
                   and p.resolve().is_relative_to(workspace.resolve()))
    files.sort(key=lambda p: (p.suffix.lower() == '.sql', p.relative_to(workspace).as_posix()))
    if context_mode not in {'prefix', 'task_relevant', 'input_aware'}:
        raise ValueError('Unknown public context mode')
    relevant, input_definitions, parse_errors = None, None, []
    remaining = max_characters
    if context_mode in {'task_relevant', 'input_aware'} and max_characters >= 2:
        from tableflow.extraction.core.context_retrieval import rank_context_documents
        implementations = {file.stem for file in workspace.rglob('*') if file.is_file()
            and file.suffix.lower() in {'.sql', '.py'} and 'models' in file.relative_to(workspace).parts
            and '_tableflow_source_bindings' not in file.relative_to(workspace).parts
            and not ignored.intersection(file.relative_to(workspace).parts)
            and file.resolve().is_relative_to(workspace.resolve())}
        documents = []
        for file in files:
            if file.suffix.lower() not in {'.yaml', '.yml'} or not file.resolve().is_relative_to(workspace.resolve()):
                continue
            try:
                body = load_public_yaml(file)
            except (ValueError, yaml.YAMLError):
                parse_errors.append(file.relative_to(workspace).as_posix())
                continue
            if not isinstance(body, dict) or not isinstance(body.get('models'), list):
                continue
            fingerprint = hashlib.sha256(file.read_bytes()).hexdigest()
            for model in body['models']:
                if not isinstance(model, dict) or not isinstance(model.get('name'), str):
                    continue
                config = model.get('config') if isinstance(model.get('config'), dict) else {}
                documents.append({'name': model['name'], 'path': file.relative_to(workspace).as_posix(),
                    'description': str(model.get('description') or '')[:800], 'source_sha256': fingerprint,
                    'declared_columns': [column['name'] for column in model.get('columns') or []
                        if isinstance(column, dict) and isinstance(column.get('name'), str)],
                    'declared_disabled': config.get('enabled') is False,
                    'has_implementation_in_starting_project': model['name'] in implementations})
        relevant = rank_context_documents(objective, documents,
            maximum_characters=min(3000 if context_mode == 'input_aware' else 6000, max_characters),
            maximum_documents=6)
        remaining -= relevant['encoded_characters']
        if context_mode == 'input_aware' and remaining >= 2:
            from tableflow.extraction.core.context_retrieval import rank_input_definitions
            from .public_inputs import public_input_references
            definitions = []
            for file in files:
                relative = file.relative_to(workspace)
                if (file.suffix.lower() != '.sql' or 'models' not in relative.parts
                        or '_tableflow_source_bindings' in relative.parts):
                    continue
                text = file.read_text(encoding='utf-8', errors='replace')
                descriptions = [row for row in documents if row['name'] == file.stem]
                definitions.append({'name': file.stem, 'path': relative.as_posix(), 'sql': text,
                    'description': '\n'.join(sorted(set(row['description'] for row in descriptions))),
                    'description_provenance': [{'path': row['path'], 'sha256': row['source_sha256']}
                                               for row in descriptions],
                    'source_sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
                    'dependencies': public_input_references(text),
                    'declared_disabled': bool(descriptions) and all(row['declared_disabled'] for row in descriptions)})
            input_definitions = rank_input_definitions(objective, definitions,
                seed_names=[row['name'] for row in relevant['documents']],
                maximum_characters=min(4500, remaining))
            remaining -= input_definitions['encoded_characters']
    snippets = []
    for file in files:
        if remaining <= 0:
            break
        text = file.read_text(encoding='utf-8', errors='replace')
        content = text[:min(2500, remaining)]
        snippets.append({'path': file.relative_to(workspace).as_posix(), 'content': content,
                         'truncated': len(content) != len(text)})
        remaining -= len(content)
    compact = {key: value for key, value in preparation.items() if key != 'source_columns'}
    schema = {}
    for row in preparation.get('source_columns') or []:
        schema.setdefault(row['schema'] + '.' + row['table'], []).append(row['column'] + ':' + row['type'])
    return {**compact, 'source_schema': schema, 'public_file_inventory': [p.relative_to(workspace).as_posix() for p in files],
            'public_file_previews': snippets, 'preview_character_budget': max_characters,
            **({'relevant_public_descriptions': relevant, 'context_mode': context_mode,
                'unparsed_context_metadata': parse_errors,
                'context_budget_used': relevant['encoded_characters'] + sum(len(row['content']) for row in snippets)
                                      + (input_definitions['encoded_characters'] if input_definitions else 0)}
               if relevant is not None else {}),
            **({'relevant_input_definitions': input_definitions} if input_definitions is not None else {}),
            'notice': 'These are public project files and source schemas, not solutions. Read tools remain available. '
                      'Existing raw tables have read-only DBT ref bindings: do not rewrite those files. '
                      'Introspected bindings use private view aliases without replacing raw tables. '
                      'Begin implementation promptly.'}


def promote_source_binding(workspace: Path, model_path: Path, preparation: dict) -> list[dict]:
    """Retire only pristine harness passthroughs replaced by a real project model."""
    root, target = workspace.resolve(), model_path.resolve()
    if not target.is_relative_to(root) or target.suffix.lower() != '.sql' or not target.is_file():
        raise ValueError('A written model inside the isolated workspace is required.')
    removed = []
    for binding in preparation.get('raw_source_bindings', []):
        relative = Path(binding['path'])
        if (relative.parts[:2] != ('models', '_tableflow_source_bindings')
                or relative.stem.casefold() != target.stem.casefold()
                or binding.get('policy') not in {'existing_raw_relation_ephemeral_passthrough',
                                                'existing_raw_relation_introspectable_view'}):
            continue
        file = (root / relative).resolve()
        if not file.is_relative_to(root) or file == target or not file.is_file():
            continue
        expected = source_binding_sql(binding)
        if file.read_text(encoding='utf-8') != expected:
            raise ValueError('Harness source binding was modified; refusing to delete it.')
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        file.unlink()
        removed.append({'removed_path': relative.as_posix(), 'removed_sha256': digest,
                        'replacement_path': target.relative_to(root).as_posix(),
                        'policy': 'real_model_replaces_harness_passthrough_only'})
    return removed


def reconcile_preparation_revision(initial_inputs: dict, promotions: list[dict]) -> None:
    """Retired, unchanged preparation files are not new agent deletions."""
    for row in promotions:
        name = row.get('removed_path')
        if (row.get('policy') == 'real_model_replaces_harness_passthrough_only'
                and initial_inputs.get(name) == row.get('removed_sha256')):
            initial_inputs.pop(name)


def export_sources(workspace: Path, cache: Path, *, unavailable_files=None,
                   owned_relation_aliases=()) -> tuple[list[dict], dict, list[dict]]:
    """Export full relations, with exact DuckDB EXCEPT ALL round-trip checks."""
    databases = sorted(workspace.glob('*.duckdb'))
    if len(databases) != 1:
        raise ValueError('Module bridge requires one unambiguous project DuckDB database.')
    cache.mkdir(parents=True, exist_ok=True)
    specs, bindings, evidence = [], {}, []
    with duckdb.connect(str(databases[0]), read_only=True, config=bridge_connection_config(cache)) as connection:
        tables = connection.execute("SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_catalog=current_database() AND table_schema NOT IN ('information_schema','pg_catalog') "
            'ORDER BY table_schema, table_name').fetchall()
        tables = [(schema, table) for schema, table in tables if table not in owned_relation_aliases]
        counts = Counter(table for _, table in tables)
        for index, (schema, table) in enumerate(tables):
            alias = table if counts[table] == 1 else schema + '__' + table
            while alias in bindings:
                alias += '_' + str(index)
            physical = quote(schema) + '.' + quote(table)
            target = cache / f'source_{index:03d}.parquet'
            escaped = str(target).replace("'", "''")
            connection.execute(f"COPY (SELECT * FROM {physical}) TO '{escaped}' (FORMAT PARQUET)")
            count = connection.execute(f'SELECT COUNT(*) FROM {physical}').fetchone()[0]
            mismatch = connection.execute(
                f"SELECT COUNT(*) FROM ((SELECT * FROM {physical} EXCEPT ALL SELECT * FROM read_parquet('{escaped}')) "
                f"UNION ALL (SELECT * FROM read_parquet('{escaped}') EXCEPT ALL SELECT * FROM {physical}))").fetchone()[0]
            if mismatch:
                raise ValueError(f'Parquet bridge altered relation {physical}')
            bindings[alias] = (schema, table)
            evidence.append({'alias': alias, 'schema': schema, 'table': table, 'rows': count,
                             'roundtrip_mismatches': mismatch})
            specs.append({'name': alias, 'type': 'parquet', 'connection_config': {
                'file_path': str(target), 'table_name': alias}})
        # Some DBT tasks load their business sources from public data/seed files
        # rather than the starting database. Never silently expose lookup-only data.
        ignored = {'dbt_packages', 'target', 'logs', '.git', '__pycache__', '.tableflow-provided'}
        readers = {'.csv': 'read_csv_auto', '.parquet': 'read_parquet', '.json': 'read_json_auto'}
        for file in sorted(workspace.rglob('*')):
            relative = file.relative_to(workspace)
            if (not file.is_file() or file.suffix.lower() not in readers
                    or any(part in ignored for part in relative.parts)):
                continue
            reader = readers[file.suffix.lower()]
            escaped_source = str(file).replace("'", "''")
            relation = f"{reader}('{escaped_source}')"
            alias = file.stem
            while alias in bindings:
                alias = 'file_' + alias
            target = cache / f'file_{len(specs):03d}.parquet'
            escaped_target = str(target).replace("'", "''")
            try:
                connection.execute(f"COPY (SELECT * FROM {relation}) TO '{escaped_target}' (FORMAT PARQUET)")
            except duckdb.InvalidInputException as exc:
                if unavailable_files is None or file.suffix.lower() != '.csv' or 'csv error' not in str(exc).lower():
                    raise
                unavailable_files.append({'path': relative.as_posix(), 'error_type': type(exc).__name__,
                    'error': str(exc)[:1000], 'sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
                    'policy': 'File unavailable: no rows skipped, guessed decoding, or source-file modification.'})
                target.unlink(missing_ok=True)
                continue
            count = connection.execute(f'SELECT COUNT(*) FROM {relation}').fetchone()[0]
            mismatch = connection.execute(
                f"SELECT COUNT(*) FROM ((SELECT * FROM {relation} EXCEPT ALL SELECT * FROM read_parquet('{escaped_target}')) "
                f"UNION ALL (SELECT * FROM read_parquet('{escaped_target}') EXCEPT ALL SELECT * FROM {relation}))").fetchone()[0]
            if mismatch:
                raise ValueError(f'Parquet bridge altered public file {relative}')
            bindings[alias] = ('file:' + reader, relative.as_posix())
            evidence.append({'alias': alias, 'public_file': relative.as_posix(), 'rows': count,
                             'roundtrip_mismatches': mismatch})
            specs.append({'name': alias, 'type': 'parquet', 'connection_config': {
                'file_path': str(target), 'table_name': alias}})
    if not specs:
        raise ValueError('Project database has no exposed relations.')
    return specs, bindings, evidence


def physical_sql(sql: str, bindings: dict) -> str:
    tree = sqlglot.parse_one(sql, read='duckdb')
    if not isinstance(tree, exp.Query):
        raise ValueError('The Extraction module must return a read-only query.')
    # Scope resolution prevents rewriting a CTE that shadows a source alias.
    for scope in traverse_scope(tree):
        for alias, (_, source) in scope.selected_sources.items():
            if not isinstance(source, exp.Table):
                continue
            if isinstance(source.this, exp.GenerateSeries):
                # A pure numeric/date sequence is computation, not another
                # datasource. Preserve its alias and correlated columns.
                allowed = (exp.GenerateSeries, exp.Cast, exp.DataType, exp.DataTypeParam,
                           exp.Column, exp.Identifier, exp.Literal, exp.Interval, exp.Var,
                           exp.Paren, exp.Neg, exp.Add, exp.Sub, exp.Mul, exp.Div)
                if (source.db or source.catalog
                        or any(not isinstance(node, allowed) for node in source.this.walk())):
                    raise ValueError('Unsupported namespace or arguments in a local series function.')
                continue
            if source.db not in {'', 'main'} or source.catalog or source.name not in bindings:
                raise ValueError(f'Unexposed physical relation in module SQL: {source.sql()}')
            schema, name = bindings[source.name]
            if schema.startswith('file:'):
                reader = schema.split(':', 1)[1]
                if reader not in {'read_csv_auto', 'read_parquet', 'read_json_auto'}:
                    raise ValueError('Unsupported public file reader')
                replacement = sqlglot.parse_one("SELECT * FROM " + reader + "('" + name.replace("'", "''") + "')",
                                               read='duckdb').args['from_'].this
            else:
                replacement = exp.Table(this=exp.to_identifier(name, quoted=True),
                    db=exp.to_identifier(schema, quoted=True))
            replacement.set('alias', source.args.get('alias') or exp.TableAlias(this=exp.to_identifier(alias, quoted=True)))
            source.replace(replacement)
    return tree.sql(dialect='duckdb')


def model_contract(workspace: Path, path: Path) -> dict:
    contracts = []
    for suffix in ('*.yml', '*.yaml'):
        for file in (workspace / 'models').rglob(suffix):
            if file.stat().st_size > 200_000:
                continue
            try:
                payload = load_public_yaml(file) or {}
            except yaml.YAMLError:
                # The dependency packet preserves invalid public YAML and its
                # diagnostics; it must not be treated as a parsed field contract.
                continue
            if isinstance(payload, dict):
                contracts.extend(row for row in payload.get('models') or []
                                 if isinstance(row, dict) and row.get('name') == path.stem)
    return contracts[0] if len(contracts) == 1 else {}


def semantic_documentation(contract: dict) -> str:
    """DBT model names/tests are not explicit business-meaning documentation."""
    docs = {'description': contract.get('description') or '',
            'columns': [{'name': row.get('name'), 'description': row['description']}
                        for row in contract.get('columns') or []
                        if isinstance(row, dict) and row.get('description')]}
    return json.dumps(docs, ensure_ascii=False) if docs['description'] or docs['columns'] else ''


def candidate_input_plans(workspace, objective, bindings, primary_plan, *, model_name, cli_vars,
                          excluded_model_names=()):
    """Find at most two public alternatives; do not execute downstream proposals."""
    packet = public_project_context(workspace, {}, objective=objective, context_mode='input_aware')
    from .public_inputs import build_public_input_plan
    from tableflow.extraction.core.logical_inputs import _query
    definitions = list(primary_plan['definitions'])
    existing = {row['name'].casefold(): row['sql'] for row in definitions}
    primary = {name.casefold() for name in primary_plan['requested_inputs']}
    excluded = {model_name.casefold(), *(name.casefold() for name in excluded_model_names)}
    selected, skipped = [], []
    for row in (packet.get('relevant_input_definitions') or {}).get('documents', []):
        name = row['name']
        if name.casefold() in primary or name.casefold() in excluded or len(selected) >= 2:
            continue
        # Re-read full definitions through the safe translator, never execute a
        # truncated preview or a model's proposed answer as an input relation.
        proposal = 'SELECT * FROM {{ ref(' + json.dumps(name) + ') }}'
        context = logical_dependency_context(workspace, proposal, bindings, cli_vars=cli_vars)
        plan = build_public_input_plan(proposal, bindings, context)
        if plan['status'] != 'ready':
            skipped.append({'name': name, 'reason': plan['reason']})
            continue
        referenced = {item['name'].casefold() for item in plan['definitions']}
        referenced.update(name for item in plan['definitions'] for name in _query(item['sql'])[1])
        if referenced.intersection(excluded):
            skipped.append({'name': name, 'reason': 'candidate_depends_on_generated_model'})
            continue
        conflicts = [item['name'] for item in plan['definitions']
                     if item['name'].casefold() in existing and existing[item['name'].casefold()] != item['sql']]
        if conflicts:
            skipped.append({'name': name, 'reason': 'ambiguous_definition', 'conflicts': conflicts})
            continue
        for definition in plan['definitions']:
            if definition['name'].casefold() not in existing:
                definitions.append(definition)
                existing[definition['name'].casefold()] = definition['sql']
        selected.append(name)
    return definitions, selected, skipped


@dataclass
class ModuleDbtGenerator(OurDbtGenerator):
    profile: str = 'enhanced'
    source_root: Path = Path('.')
    module_calls: list[dict] = field(default_factory=list, init=False)
    request_budget_state: dict = field(default_factory=dict)
    artifact_dir: Path | None = None
    module_request_timeout_seconds: float = 180.0
    module_candidate_mode: str = 'off'
    module_quality_preset: str = 'profile'
    module_context_mode: str = 'prefix'
    module_input_mode: str = 'all'
    module_output_contracts: dict = field(default_factory=dict)
    module_output_contract_mode: str = 'enforce'
    module_plan_mode: str = 'model'
    module_provided_relation_mode: str = 'off'
    provided_completion_mode: str = 'off'
    module_generation_mode: str = 'proposal'
    module_repair_policy_mode: str = 'legacy'

    def __post_init__(self):
        super().__post_init__()
        if self.module_repair_policy_mode not in {'legacy', 'adaptive_evidence'}:
            raise ValueError('Unknown module repair policy mode')
        if self.profile not in {'control', 'enhanced'}:
            raise ValueError('Unknown module profile')
        if self.module_context_mode not in {'prefix', 'task_relevant', 'input_aware'}:
            raise ValueError('Unknown module context mode')
        if self.module_input_mode not in {'all', 'logical', 'logical_catalog'}:
            raise ValueError('Unknown module input mode')
        if self.module_output_contract_mode not in {'observe', 'enforce'}:
            raise ValueError('Unknown module output contract mode')
        if self.module_plan_mode not in {'model', 'compiled_first'}:
            raise ValueError('Unknown module plan mode')
        if self.module_generation_mode not in {'proposal', 'contract_first'}:
            raise ValueError('Unknown module generation mode')
        if self.module_generation_mode == 'contract_first' and (
                self.agent_mode != 'project_actions' or self.module_input_mode not in {'all', 'logical'}
                or self.module_plan_mode != 'model'):
            raise ValueError('Contract-first requires the ordinary planner and all or explicit logical inputs.')
        if self.module_provided_relation_mode not in {'off', 'initial_snapshot'}:
            raise ValueError('Unknown provided relation mode')
        if self.provided_completion_mode not in {'off', 'all_missing'}:
            raise ValueError('Unknown provided completion mode')
        if not isinstance(self.module_output_contracts, dict):
            raise ValueError('Output contracts must be supplied explicitly by model path.')
        if self.profile == 'enhanced' and self.module_output_contracts:
            from tableflow.extraction.core.output_contract import normalize_output_contract
            normalized_paths = set()
            normalized_contracts = {}
            for name, contract in self.module_output_contracts.items():
                relative = PurePosixPath(name) if isinstance(name, str) else None
                if (relative is None or relative.anchor or PureWindowsPath(name).anchor or '\\' in name or '..' in relative.parts
                        or relative.suffix.lower() != '.sql' or relative.as_posix() != name):
                    raise ValueError('Output contract paths must be canonical relative SQL paths.')
                canonical = os.path.normcase(name)
                if canonical in normalized_paths:
                    raise ValueError('Ambiguous output contracts for the same local model path.')
                normalized_paths.add(canonical)
                normalized_contracts[name] = normalize_output_contract(contract)
            self.module_output_contracts = normalized_contracts
        from tableflow.extraction import ExtractionEntry
        actual = Path(inspect.getfile(ExtractionEntry)).resolve()
        expected = self.source_root.resolve() / 'tableflow/extraction/extraction_entry.py'
        if actual != expected:
            raise RuntimeError(f'Wrong product entry loaded: {actual}; expected {expected}')
        self.runtime_metadata.update({'pipeline': 'project_harness_with_public_extraction_module',
            'module_generation_mode': self.module_generation_mode,
            'module_profile': self.profile, 'module_entry_file': str(actual),
            'module_source_hashes': {str(p.relative_to(self.source_root)): hashlib.sha256(p.read_bytes()).hexdigest()
                                     for p in sorted((self.source_root / 'tableflow/extraction').rglob('*.py'))},
            'historical_scores_comparable': False})

    def _request_action(self, messages, allowed_actions: set[str], **kwargs):
        if self.module_generation_mode == 'contract_first':
            write_description = (
                'For SQL with an explicit public model contract, choose {path, model_intent, dependency_refs?}; ExtractionEntry generates SQL. '
                'model_intent is a concise current-model purpose and output grain, not the entire project objective. '
                'dependency_refs is at most12 names of existing public upstream model definitions, not SQL or a mandatory input filter. '
                'Do not invent a draft. If a tool reports no unambiguous contract, use {path, content} as an explicit '
                'proposal fallback. Non-SQL writes still require content and may not evade the public contract.')
            if not getattr(self, '_module_contract_added', False):
                for message in messages:
                    if message.get('role') != 'user' or not isinstance(message.get('content'), str):
                        continue
                    try:
                        content = json.loads(message['content'])
                    except ValueError:
                        continue
                    if isinstance(content, dict) and 'allowed_actions' in content:
                        content['allowed_actions']['write_file'] = write_description
                        message['content'] = json.dumps(content, ensure_ascii=False)
        if not getattr(self, '_module_contract_added', False):
            messages[0]['content'] += ((
                ' Contract-first SQL generation is enabled. Choose model targets and dependency order normally, '
                'but SQL write_file should give the path and a concise model_intent for a model with an explicit public contract. '
                'State this model\'s purpose, entities and grain in model_intent; do not replace it with the whole project goal. '
                'You may add dependency_refs naming relevant existing public upstream definitions so their exact code '
                'can reach the module without inventing a SQL draft. Do not reference the output model itself. '
                'The real ExtractionEntry generates the complete SQL without an outer SQL draft. '
                'If the tool reports that the contract is unavailable, supply a complete SQL proposal for that target '
                'as a documented fallback; do not invent YAML declarations to force eligibility. '
            ) if self.module_generation_mode == 'contract_first' else (
                ' SQL write_file content is a proposal: a separate ExtractionEntry generates and validates '
                'the actual SELECT before writing it. Supply the complete model intent and SQL. '
            )) + (
                'Read tool feedback: the SQL may be changed or rejected. Model generations and project '
                'actions share the same request budget. Do not evade the module by creating models in YAML, '
                  'CSV, or command arguments. If initial public parse diagnostics name a malformed project or '
                  'vendored dependency YAML file, you may inspect and repair that named file; do not broadly '
                  'search dependencies. These are public input defects, not permission to replace SQL with YAML. '
                  'If an upstream-scoped edit lacks an input, write_file may include input_scope="all" '
                  'to use every original source instead; this does not grant additional model requests.')
            self._module_contract_added = True
            if self.profile == 'enhanced' and self.module_provided_relation_mode == 'initial_snapshot':
                messages[0]['content'] += (
                    ' Explicit provided-result reuse is enabled: a matching original public relation may be '
                    'retrieved from a validated pre-action snapshot instead of regenerating it. This is data '
                    'reuse, not new SQL reasoning. Other writes use normal generation and the same shared budget.')
            messages.append({'role': 'user', 'content': 'Batched public project inspection:\n' + json.dumps(self._public_context, ensure_ascii=False)})
        if self.request_budget_state:
            remaining = self.request_budget_state['limit'] - self.request_budget_state['used']
            messages.append({'role': 'user', 'content': f'Shared HTTP model budget remaining: {remaining}. '
                'This next action and every ExtractionEntry generation/repair each consume a request. '
                'The original action allowance is not an additional budget. Prioritize required SQL writes and dbt validation.'})
        decision, usage = super()._request_action(messages, allowed_actions, **kwargs)
        if self.artifact_dir is not None:
            self.artifact_dir.mkdir(parents=True, exist_ok=True)
            with (self.artifact_dir / 'project_decisions.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps({'decision': decision, 'usage': usage,
                                         'request_budget': dict(self.request_budget_state)}, ensure_ascii=False) + '\n')
        return decision, usage

    def _write_provided_relation(self, workspace, path, arguments):
        if self.profile != 'enhanced' or self.module_provided_relation_mode != 'initial_snapshot':
            return None
        from .provided_results import prepare_snapshot_reuse
        from tableflow.extraction import ExtractionEntry
        contract = model_contract(workspace, path)
        plan = prepare_snapshot_reuse(workspace, self.runtime_metadata.get('provided_relations') or {},
                                      name=path.stem, contract=contract)
        attempt = {key: value for key, value in plan.items() if key not in {'datasource', 'persistent_sql'}}
        self.runtime_metadata.setdefault('provided_relation_attempts', []).append(attempt)
        if plan['status'] != 'candidate':
            return None
        columns = [row['name'] for row in contract.get('columns') or [] if isinstance(row, dict) and row.get('name')]
        relative = path.relative_to(workspace).as_posix()
        output_contract = next((value for name, value in self.module_output_contracts.items()
                                if os.path.normcase(name) == os.path.normcase(relative)), None)
        extra = ({'output_contract': output_contract, 'output_contract_mode': self.module_output_contract_mode}
                 if output_contract is not None else {})
        result = ExtractionEntry(model_name=self.model, fast_model_name=self.model,
            fast_api_base=self.api_base, fast_api_key=self.api_key, pipeline_mode='hybrid').extract(
                question=module_question(self._objective, relative, contract),
                datasource_specs=[plan['datasource']], required_columns=columns,
                semantic_context=semantic_documentation(contract), declared_sql=plan['execution_sql'],
                declared_fallback=False, **extra)
        if not result.get('success') or result.get('llm_usage_history'):
            # A validated snapshot is a zero-model path, not an extra repair
            # allowance. Keep an explicit receipt before normal fallback.
            attempt.update(status='execution_failed', error=result.get('error'))
            return None
        sql = plan['persistent_sql']
        response = super()._write(workspace, {**arguments, 'content': sql})
        if not response.get('success'):
            return response
        promotions = promote_source_binding(workspace, path, self.runtime_metadata.get('workspace_preparation') or {})
        if promotions:
            self.runtime_metadata.setdefault('source_binding_promotions', []).extend(promotions)
        log = {'profile': self.profile, 'entry_file': self.runtime_metadata['module_entry_file'],
            'model_path': relative, 'status': 'completed', 'success': True, 'last_sql': sql,
            'input_tokens': 0, 'output_tokens': 0, 'provided_relation': attempt,
            'mechanism': 'provided_result_reuse_not_sql_reasoning',
            'declared_plan_attempt': result.get('declared_plan_attempt'), 'source_bridge': []}
        self.module_calls.append(log)
        self.runtime_metadata['extraction_module_calls'] = list(self.module_calls)
        if self.artifact_dir is not None:
            target = self.artifact_dir / 'sql' / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(sql, encoding='utf-8')
            receipt = self.artifact_dir / 'provided-relations' / (str(len(self.module_calls)) + '.json')
            receipt.parent.mkdir(parents=True, exist_ok=True)
            receipt.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding='utf-8')
        return {**response, 'module_invoked': True, 'written_sql': sql,
                'mechanism': log['mechanism'], 'provided_relation': attempt}

    def _write(self, workspace: Path, arguments: dict) -> dict:
        path = _safe_relative(workspace, str(arguments.get('path') or ''))
        if path.relative_to(workspace).parts[:1] == ('.tableflow-provided',):
            raise ValueError('Initial source snapshots are harness-owned and read-only.')
        if path.relative_to(workspace).parts[:2] == ('models', '_tableflow_source_bindings'):
            raise ValueError('Raw-source bindings are harness-owned, already complete and read-only; edit target models instead.')
        if path.suffix.lower() != '.sql':
            return super()._write(workspace, arguments)
        proposal = str(arguments.get('content') or '')
        if self.module_generation_mode == 'contract_first':
            budget = self.request_budget_state
            if (not isinstance(budget, dict) or budget.get('limit') != 20
                    or type(budget.get('used')) is not int or not 0 <= budget['used'] < 20):
                raise ValueError('Contract-first uses the existing shared20 HTTP budget; no extra allowance.')
            contract = model_contract(workspace, path)
            columns = contract.get('columns') or []
            names = [row.get('name') for row in columns if isinstance(row, dict)]
            config = contract.get('config') or {}
            eligible = (bool(columns) and len(names) == len(columns)
                        and all(isinstance(name, str) and name.strip() for name in names)
                        and len({name.casefold() for name in names}) == len(names)
                        and isinstance(config, dict) and config.get('enabled', contract.get('enabled', True)) is True)
            if eligible:
                refs = arguments.get('dependency_refs') or []
                if (not isinstance(refs, list) or len(refs) > 12
                        or any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', name) for name in refs)
                        or len({name.casefold() for name in refs}) != len(refs)
                        or path.stem.casefold() in {name.casefold() for name in refs}):
                    raise ValueError('Dependency references must be bounded unique public upstream names, not the output or SQL.')
                return self._write_model(workspace, path, arguments, None)
            if not proposal.strip():
                return {'success': False, 'contract_first_eligible': False,
                        'error': 'No unambiguous eligible public contract/scoped plan. Supply a complete explicit SQL '
                                 'proposal for this target using the SAME remaining request budget; do not add declarations.'}
        if not proposal.strip():
            raise ValueError('Missing SQL proposal')
        return self._write_model(workspace, path, arguments, proposal)

    def generate_from_public_contract(self, workspace: Path, model_path: str, *, objective: str) -> dict:
        """Opt-in single-model entry, not a task runner or a budget allocator.

        The caller must verify its metadata plan and install the SAME shared
        HTTP budget. No outer SQL proposal, inferred dependency order, automatic
        fallback, or additional request allowance is supplied by this method.
        """
        workspace = workspace.resolve()
        path = _safe_relative(workspace, model_path)
        if (path.suffix.lower() != '.sql' or path.exists()
                or path.relative_to(workspace).parts[:2] == ('models', '_tableflow_source_bindings')
                or path.relative_to(workspace).parts[:1] == ('.tableflow-provided',)):
            raise ValueError('Contract-first generation requires one new public model SQL path.')
        contract = model_contract(workspace, path)
        columns = contract.get('columns') or []
        names = [row.get('name') for row in columns if isinstance(row, dict)]
        if (not contract or not columns or len(names) != len(columns)
                or any(not isinstance(name, str) or not name.strip() for name in names)
                or len({name.casefold() for name in names}) != len(names)):
            raise ValueError('An unambiguous public model and explicit column contract are required.')
        if not isinstance(objective, str) or not objective.strip():
            raise ValueError('The complete public task objective is required.')
        config = contract.get('config') or {}
        if not isinstance(config, dict):
            raise ValueError('Unresolved public model configuration.')
        enabled = config.get('enabled', contract.get('enabled', True))
        if enabled is not True:
            raise ValueError('A disabled or unresolved model is not eligible for contract-first generation.')
        budget = self.request_budget_state
        if (not isinstance(budget, dict) or budget.get('limit') != 20
                or type(budget.get('used')) is not int or not 0 <= budget['used'] < 20):
            raise ValueError('The caller must retain an available shared20 HTTP budget; no new allowance is created.')
        if self.module_input_mode != 'all' or self.module_plan_mode != 'model':
            raise ValueError('A missing caller proposal cannot define a compiled or scoped input plan.')
        self._objective = objective
        if 'workspace_preparation' not in self.runtime_metadata:
            self.runtime_metadata['workspace_preparation'] = prepare_module_workspace(workspace)
        if 'initial_dbt_inputs' not in self.runtime_metadata:
            from .runner import _materialization_revision, _snapshot
            self.runtime_metadata['initial_dbt_inputs'] = _materialization_revision(
                _snapshot(workspace, include_databases=False))['inputs']
        return self._write_model(workspace, path, {'path': model_path}, None)

    def _augment_model_context(self, workspace, path, columns, source_documentation):
        return source_documentation

    def _write_model(self, workspace: Path, path: Path, arguments: dict, proposal: str | None) -> dict:
        intent = model_intent_text(arguments.get('model_intent'))
        reused = self._write_provided_relation(workspace, path, arguments)
        if reused is not None:
            return reused
        from tableflow.extraction import ExtractionEntry
        with tempfile.TemporaryDirectory(prefix='tableflow-dbt-module-') as directory:
            unavailable = []
            preparation = self.runtime_metadata.get('workspace_preparation') or {}
            private_aliases = {row['relation_alias'] for row in preparation.get('raw_source_bindings', [])
                               if row.get('policy') == 'existing_raw_relation_introspectable_view'}
            specs, bindings, evidence = export_sources(workspace, Path(directory), unavailable_files=unavailable,
                                                       owned_relation_aliases=private_aliases)
            contract = model_contract(workspace, path)
            documentation = semantic_documentation(contract)
            documented_blocks = public_documentation_blocks(workspace, documentation)
            columns = [row['name'] for row in contract.get('columns') or [] if isinstance(row, dict) and row.get('name')]
            column_provenance = 'public_model_contract' if columns else 'unspecified'
            if self.module_generation_mode == 'contract_first' and not columns and proposal is not None:
                from tableflow.extraction.core.output_contract import declared_projection_columns
                columns = declared_projection_columns(proposal)
                if columns:
                    column_provenance = 'caller_explicit_projection_interface_not_business_semantics'
            options = {'model_name': self.model, 'fast_model_name': self.model, 'fast_api_base': self.api_base,
                'fast_api_key': self.api_key, 'pipeline_mode': 'hybrid', 'repair_mode': 'evidence_v2',
                'fast_context_mode': 'format_adaptive', 'fast_request_timeout_seconds': self.module_request_timeout_seconds}
            if self.profile == 'enhanced' or self.module_quality_preset == 'enhanced':
                options.update(fast_column_alignment=True, fast_role_bridge=True,
                               fast_singular_grain=True, fast_descriptive_binding=True)
            if self.profile == 'enhanced':
                if self.module_candidate_mode != 'off':
                    options['fast_candidate_mode'] = self.module_candidate_mode
            if self.module_repair_policy_mode == 'adaptive_evidence':
                options.update(repair_policy_mode='adaptive_evidence', repair_max_evidence_calls=2)
            entry = ExtractionEntry(**options)
            refs = (arguments.get('dependency_refs') or []) if proposal is None else []
            # Resolve public definitions only; this seed is never executed as SQL.
            dependency_seed = (' '.join('{{ ref(' + json.dumps(name) + ') }}' for name in refs)
                               if proposal is None else proposal)
            dependencies = logical_dependency_context(workspace, dependency_seed or '', bindings,
                cli_vars=None if self.runtime_metadata.get('cli_variable_override_seen') else {})
            input_mode = arguments.get('input_scope', self.module_input_mode) if self.profile == 'enhanced' else 'all'
            if input_mode not in {'all', 'logical', 'logical_catalog'}:
                raise ValueError('Unknown input scope override')
            input_log, scoped, generated_definitions = {'effective_mode': 'all'}, specs, []
            catalog_context = None
            if input_mode in {'logical', 'logical_catalog'}:
                from .public_inputs import build_public_input_plan
                from tableflow.extraction.core.logical_inputs import prepare_logical_inputs
                plan = build_public_input_plan(proposal, bindings, dependencies,
                    requested_inputs=refs if proposal is None else None)
                input_log = {'requested_mode': 'logical', 'effective_mode': 'all',
                             'plan_status': plan['status'], 'reason': plan['reason'], 'all_sources_available': True}
                if plan['status'] == 'ready':
                    if input_mode == 'logical_catalog':
                        from tableflow.extraction import prepare_input_catalog, rank_input_definitions
                        definitions, candidates, skipped = candidate_input_plans(workspace,
                            self._objective + ' ' + path.stem + ' ' + ' '.join(columns), bindings, plan,
                            model_name=path.stem,
                            cli_vars=None if self.runtime_metadata.get('cli_variable_override_seen') else {},
                            excluded_model_names=[Path(call['model_path'].replace('\\', '/')).stem
                                                  for call in self.module_calls])
                        prepared = prepare_input_catalog(specs, definitions, plan['requested_inputs'],
                            candidate_inputs=candidates, cache_directory=Path(directory) / 'logical_inputs')
                        input_log['input_catalog'] = prepared['input_catalog']
                        input_log['candidate_translation_skips'] = skipped
                        accepted = set(prepared['input_catalog']['selected_candidates'])
                        catalog_context = rank_input_definitions(self._objective,
                            [item for item in definitions if item['name'] in accepted], seed_names=sorted(accepted),
                            maximum_characters=2000, maximum_documents=2, maximum_definition_characters=1000)
                    else:
                        prepared = prepare_logical_inputs(specs, plan['definitions'], plan['requested_inputs'],
                            cache_directory=Path(directory) / 'logical_inputs')
                    input_log.update(preparation_status=prepared['status'], reason=prepared['reason'],
                                     evidence=prepared['evidence'])
                    if prepared['status'] == 'prepared':
                        scoped = prepared['preferred_datasources']
                        generated_definitions = prepared.get('prepared_definitions') or []
                        input_log.update(effective_mode='logical', requested_inputs=plan['requested_inputs'])
            scoped_names = [source['connection_config']['table_name'] for source in scoped]
            is_scoped = input_log['effective_mode'] == 'logical'
            question = module_question(self._objective, str(path.relative_to(workspace)), contract,
                                       prepared_inputs=scoped_names if is_scoped else None, model_intent=intent)
            visible_bindings = ({name: bindings.get(name, ('main', name)) for name in scoped_names}
                                if is_scoped else bindings)
            source_documentation = module_documentation(contract, visible_bindings, proposal,
                                                       dependencies,
                                                       unavailable_public_sources=unavailable,
                                                       documentation_blocks=documented_blocks,
                                                       prepared_inputs=scoped_names if is_scoped else None,
                                                       model_intent=intent, project_background=self._objective)
            if catalog_context and catalog_context['documents']:
                payload = json.loads(source_documentation)
                payload['optional_input_candidates'] = catalog_context
                payload['candidate_scope'] = ('These extra computed inputs are optional public alternatives. '
                    'Verify which business entities the request means; the caller proposal and prior input '
                    'choice may be wrong. Do not force use of an alternative or silently drop unmatched rows.')
                source_documentation = json.dumps(payload, ensure_ascii=False)
            source_documentation = self._augment_model_context(workspace, path, columns, source_documentation)
            log = {'entry_file': self.runtime_metadata['module_entry_file'], 'profile': self.profile,
                   'generation_input_mode': 'public_contract' if proposal is None else 'caller_proposal',
                   'public_dependency_references': list(refs),
                   'model_path': str(path.relative_to(workspace)), 'status': 'started', 'source_bridge': evidence,
                   'explicit_semantic_documentation': True,
                   'public_model_description_present': bool(documentation),
                   'model_intent_supplied': intent is not None,
                   'project_objective_scope': 'background' if intent else 'legacy_full_question',
                   'required_column_provenance': column_provenance,
                   'requested_flags': sorted(options.keys())}
            log['input_scope'] = input_log
            declared_output_contract = (next((contract for name, contract in self.module_output_contracts.items()
                if os.path.normcase(name) == os.path.normcase(path.relative_to(workspace).as_posix())), None)
                if self.profile == 'enhanced' else None)
            output_contract_options = ({'output_contract': declared_output_contract,
                                        'output_contract_mode': self.module_output_contract_mode}
                                       if declared_output_contract is not None else {})
            if declared_output_contract is None and column_provenance.startswith('caller_explicit_projection'):
                output_contract_options = {'output_contract': {'required_columns': columns},
                                           'output_contract_mode': 'enforce'}
            declared_options = {}
            if self.profile == 'enhanced' and self.module_plan_mode == 'compiled_first':
                from sqlglot.errors import SqlglotError
                from .public_inputs import compile_public_select, _root_variable_values
                from tableflow.extraction.core.declared_plan import prepare_declared_candidate
                declared = {'status': 'unsupported', 'reason': 'requires_verified_prepared_input_scope'}
                if is_scoped:
                    try:
                        compiled = compile_public_select(proposal, bindings,
                            dependencies.get('public_sources') or [],
                            relation_variables=_root_variable_values(dependencies))
                        declared = prepare_declared_candidate(compiled,
                            available_inputs=[spec['name'] for spec in scoped], required_columns=columns)
                    except (ValueError, TypeError, SyntaxError, SqlglotError) as exc:
                        declared = {'status': 'unsupported', 'reason': str(exc)[:400]}
                    if declared['status'] == 'candidate':
                        declared_options['declared_sql'] = declared['sql']
                log['declared_plan_preparation'] = declared
            log['caller_output_contract_supplied'] = declared_output_contract is not None
            log['unavailable_public_sources'] = unavailable
            log['documentation_context'] = {
                'blocks': [{key: row[key] for key in ('name', 'path', 'sha256', 'truncated', 'ambiguous_name')}
                           for row in documented_blocks.get('blocks', [])],
                'unavailable_names': documented_blocks.get('unavailable_names', []),
                'truncated': documented_blocks.get('truncated', False)}
            log['dependency_context'] = {'files': [{key: row[key] for key in ('name', 'path', 'sha256', 'truncated')}
                                                   for row in dependencies.get('definitions', [])],
                'variable_names': sorted(dependencies.get('public_dbt_vars', {})),
                'variable_config_sources': [{'path': path, 'sha256': digest} for path, digest in sorted({
                    (candidate['defined_in'], candidate['source_sha256'])
                    for candidates in dependencies.get('public_dbt_vars', {}).values() for candidate in candidates
                    if candidate.get('defined_in') and candidate.get('source_sha256')})],
                'source_mappings': dependencies.get('public_sources', []),
                'macro_files': [{key: row[key] for key in ('name', 'path', 'sha256', 'truncated')}
                                for row in dependencies.get('public_macros', [])],
                'unparsed_metadata': [{key: row[key] for key in ('path', 'sha256', 'error_type', 'truncated')}
                                      for row in dependencies.get('public_unparsed_metadata', [])],
                'metadata_error_count': dependencies.get('metadata_error_count', 0),
                'truncated': dependencies.get('truncated', False)}
            self.module_calls.append(log)
            self.runtime_metadata['extraction_module_calls'] = list(self.module_calls)
            request_packet = {'question': question, 'required_columns': columns or None,
                'semantic_context': source_documentation,
                'output_contract_options': output_contract_options,
                'model_path': path.relative_to(workspace).as_posix(),
                'input_aliases': [spec.get('name') for spec in scoped],
                'input_scope': input_log.get('effective_mode', 'all'), **declared_options}
            serialized_packet = json.dumps(request_packet, ensure_ascii=False, sort_keys=True)
            log['module_request'] = {'required_columns': list(columns),
                'sha256': hashlib.sha256(serialized_packet.encode('utf-8')).hexdigest(),
                'characters': len(serialized_packet), 'snapshot_path': None}
            if self.artifact_dir is not None:
                # Preserve the actual public API boundary before a failing or
                # killed model call, not a later reconstruction of its project.
                packet_path = self.artifact_dir / 'module-requests' / f'{len(self.module_calls):04d}-{uuid4().hex}.json'
                packet_path.parent.mkdir(parents=True, exist_ok=True)
                with packet_path.open('x', encoding='utf-8') as stream:
                    stream.write(serialized_packet)
                    stream.flush()
                    os.fsync(stream.fileno())
                log['module_request']['snapshot_path'] = str(packet_path.relative_to(self.artifact_dir))
            print('EXTRACTION_MODULE_START ' + json.dumps({key: log[key] for key in
                  ('entry_file', 'profile', 'model_path', 'explicit_semantic_documentation')}), flush=True)
            try:
                result = entry.extract(question=question, datasource_specs=scoped, required_columns=columns or None,
                    semantic_context=source_documentation, **output_contract_options, **declared_options)
            except Exception as exc:
                log.update(status='error', error_type=type(exc).__name__)
                raise
            log.update(status='completed', success=bool(result.get('success')),
                       last_sql=result.get('last_sql'), error=result.get('error'),
                       semantic_review_history=result.get('semantic_review_history') or [],
                       candidate_selection_history=result.get('candidate_selection_history') or [],
                       input_tokens=result.get('llm_input_tokens', 0), output_tokens=result.get('llm_output_tokens', 0))
            log['hybrid_metrics'] = result.get('hybrid_metrics') or {}
            log['public_constraint_receipt'] = result.get('public_constraint_receipt')
            log['semantic_review_acceptance'] = result.get('semantic_review_acceptance')
            # Only the chosen SQL's observation belongs in caller feedback;
            # a discarded attempt must not diagnose the final answer.
            quality = next((row['result_quality'] for row in reversed(result.get('sql_history') or [])
                if row.get('sql') == result.get('last_sql') and row.get('result_quality')), None)
            quality_feedback = None
            if quality:
                quality_feedback = {key: quality[key] for key in
                    ('mode', 'probe_status', 'null_origins', 'partial_null_outputs',
                     'fully_null_required_outputs', 'documented_metric_equations', 'warnings') if key in quality}
                log['result_quality'] = quality_feedback
            if result.get('output_contract_validation'):
                log['output_contract_validation'] = result['output_contract_validation']
            if result.get('output_contract_repair_evidence'):
                log['output_contract_repair_evidence'] = result['output_contract_repair_evidence']
            if result.get('extraction_failure_evidence'):
                log['extraction_failure_evidence'] = result['extraction_failure_evidence']
            if result.get('declared_plan_attempt'):
                log['declared_plan_attempt'] = result['declared_plan_attempt']
            if not result.get('success'):
                return {'success': False, 'error': result.get('error'), 'module_invoked': True,
                        **({'output_contract_validation': result['output_contract_validation']}
                           if result.get('output_contract_validation') else {}),
                        **({'output_contract_repair_evidence': result['output_contract_repair_evidence']}
                           if result.get('output_contract_repair_evidence') else {}),
                        **({'extraction_failure_evidence': result['extraction_failure_evidence']}
                           if result.get('extraction_failure_evidence') else {}),
                        **({'input_scope_hint': 'All original sources remain available. If the caller input plan '
                            'omitted a needed source, resubmit with input_scope="all".'} if is_scoped else {})}
            logical_sql = result['last_sql']
            if generated_definitions:
                from tableflow.extraction.core.logical_inputs import inline_logical_inputs
                logical_sql = inline_logical_inputs(logical_sql, generated_definitions)
            sql = physical_sql(logical_sql, bindings)
            from .writeback import protect_model_writeback
            writeback = protect_model_writeback(workspace, path, sql, contract)
            if writeback['status'] != 'unchanged':
                log['writeback_binding'] = {key: value for key, value in writeback.items() if key != 'sql'}
            if writeback['status'] == 'unsupported':
                log['status'] = 'writeback_refused'
                return {'success': False, 'module_invoked': True,
                        'error': 'Cannot safely replace a view that reads the destination. '
                                 'Use its underlying local sources instead; no project file was changed.',
                        'writeback_binding': log['writeback_binding']}
            sql = writeback['sql']
        response = super()._write(workspace, {**arguments, 'content': sql})
        if response.get('success'):
            promotions = promote_source_binding(
                workspace, path, self.runtime_metadata.get('workspace_preparation') or {})
            if promotions:
                self.runtime_metadata.setdefault('source_binding_promotions', []).extend(promotions)
                initial = self.runtime_metadata.get('initial_dbt_inputs')
                if isinstance(initial, dict):
                    reconcile_preparation_revision(initial, promotions)
        if self.artifact_dir is not None:
            target = self.artifact_dir / 'sql' / path.relative_to(workspace)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(sql, encoding='utf-8')
        return {**response, 'module_invoked': True, 'written_sql': sql,
                **({'module_result_quality': quality_feedback} if quality_feedback else {}),
                **({'input_scope_warning': {
                    'requested_mode': 'logical', 'effective_mode': 'all',
                    'reason': input_log.get('reason'), 'upstream_scope_verified': False,
                    'instruction': 'Upstream preparation was unavailable; generation used all original sources. '
                        'Do not assume the public upstream filters were preserved. Verify the generated SQL '
                        'against the task and those definitions before claiming completion.'}}
                   if input_mode in {'logical', 'logical_catalog'} and not is_scoped else {})}

    def _run_dbt(self, workspace: Path, arguments: dict) -> dict:
        options = arguments.get('options') or []
        if isinstance(options, list) and any(isinstance(option, str) and (
                option == '--vars' or option.startswith('--vars=')) for option in options):
            # Do not prohibit legitimate DBT options or guess whether a later
            # command will repeat them. Keep variable-backed preparation unknown.
            self.runtime_metadata['cli_variable_override_seen'] = True
        return super()._run_dbt(workspace, arguments)

    def run(self, task, *, workspace):
        for key in ('last_actions', 'dbt_materialization_checkpoint', 'last_dbt_materialization_attempt',
                    'initial_dbt_inputs', 'step_budget_exhausted'):
            self.runtime_metadata.pop(key, None)
        self._objective = task.instruction
        self._module_contract_added = False
        self.module_calls = []
        self.runtime_metadata['pipeline'] = 'project_harness_with_public_extraction_module'
        for key in ('provided_relations', 'provided_relation_attempts', 'workspace_preparation',
                    'harness_finalization', 'provided_completion_plan', 'source_binding_promotions',
                    'public_context_policy', 'extraction_module_calls', 'cli_variable_override_seen'):
            self.runtime_metadata.pop(key, None)
        self.runtime_metadata.pop('provided_database_delivery', None)
        if self.profile == 'enhanced' and self.provided_completion_mode == 'all_missing':
            from .provided_completion import plan_provided_database
            completed = plan_provided_database(workspace, allow_reuse=True)
            self.runtime_metadata['provided_completion_plan'] = completed
            if completed['status'] == 'ready':
                self.runtime_metadata.update(provided_database_delivery=completed,
                    pipeline='provided_input_database_reuse_baseline', extraction_module_calls=[],
                    step_budget_exhausted=False)
                self.runtime_metadata.pop('model_step_budget', None)
                return completed['path'], {'input_tokens': 0, 'output_tokens': 0, 'cached_input_tokens': 0}, [
                    {'action': 'reuse_provided_database', 'response': {
                        'path': completed['path'], 'sha256': completed['sha256'],
                        'mechanism': completed['mechanism'], 'model_calls': 0}}]
        self.runtime_metadata.pop('cli_variable_override_seen', None)
        preparation = prepare_module_workspace(workspace)
        self.runtime_metadata.pop('provided_relations', None)
        self.runtime_metadata.pop('provided_relation_attempts', None)
        if self.profile == 'enhanced' and self.module_provided_relation_mode == 'initial_snapshot':
            from .provided_results import snapshot_provided_relations
            self.runtime_metadata['provided_relations'] = snapshot_provided_relations(workspace)
        mode = self.module_context_mode if self.profile == 'enhanced' else 'prefix'
        self._public_context = public_project_context(workspace, preparation, objective=task.instruction, context_mode=mode)
        if self.runtime_metadata.get('provided_relations'):
            self._public_context['provided_result_reuse'] = {
                'scope': 'Original public relations only; not model-generated results or semantic correctness claims.',
                'relations': [{'name': row['name'], 'namespace': row['namespace'], 'columns': row['columns']}
                              for row in self.runtime_metadata['provided_relations']['relations']]}
        self.runtime_metadata['public_context_policy'] = {'effective_mode': mode,
            'preview_character_budget': self._public_context['preview_character_budget'],
            'retrieved_descriptions': len((self._public_context.get('relevant_public_descriptions') or {}).get('documents', [])),
            'retrieved_input_definitions': len((self._public_context.get('relevant_input_definitions') or {}).get('documents', []))}
        if self.runtime_metadata.get('initial_public_project_diagnostic'):
            self._public_context['initial_public_project_diagnostic'] = self.runtime_metadata['initial_public_project_diagnostic']
        self.runtime_metadata['workspace_preparation'] = preparation
        try:
            result = super().run(task, workspace=workspace)
            if not self.module_calls:
                raise RuntimeError('No public ExtractionEntry call: refusing to label this as a module evaluation.')
            return result
        except RuntimeError:
            if self.runtime_metadata.get('step_budget_exhausted') and self.module_calls:
                return '', self.runtime_metadata.get('last_usage') or {}, self.runtime_metadata.get('last_actions') or []
            raise
        finally:
            self.runtime_metadata['extraction_module_calls'] = list(self.module_calls)
