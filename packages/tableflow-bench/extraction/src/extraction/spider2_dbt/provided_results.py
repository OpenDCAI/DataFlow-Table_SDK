"""Opt-in, provenance-preserving snapshots of publicly provided result tables.

This is data reuse, not SQL reasoning or a semantic correctness certificate.
Capture before project actions; never rediscover generated tables as inputs.
"""

from collections import Counter
import hashlib
import json
from pathlib import Path
import threading

import duckdb
from .engine_budget import bridge_connection_config
import sqlglot
from sqlglot import exp
import yaml

from .module_context import load_public_yaml


def fingerprint(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _contracts(workspace):
    found = {}
    for file in sorted((workspace / 'models').rglob('*')):
        if (file.suffix.lower() not in {'.yml', '.yaml'} or not file.is_file()
                or not file.resolve().is_relative_to(workspace) or file.stat().st_size > 200_000):
            continue
        try:
            payload = load_public_yaml(file)
        except (ValueError, yaml.YAMLError):
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get('models'), list):
            continue
        for contract in payload['models']:
            if isinstance(contract, dict) and isinstance(contract.get('name'), str) and contract['name']:
                found.setdefault(contract['name'].casefold(), []).append(contract)
    return {name: rows[0] for name, rows in found.items() if len(rows) == 1}


def contract_fingerprint(contract):
    return hashlib.sha256(json.dumps(contract, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _stable_local_view(name, view_sql, tables, catalog, visiting=None):
    from tableflow.extraction.core.logical_inputs import _query, _stable_definition
    visiting = set() if visiting is None else visiting
    if name in visiting or len(visiting) >= 32:
        raise ValueError('cyclic_or_deep_provided_view')
    definition = sqlglot.parse_one(view_sql[name], read='duckdb')
    if not isinstance(definition, exp.Create) or not isinstance(definition.expression, exp.Query):
        raise ValueError('unsupported_provided_view')
    for reference in definition.expression.find_all(exp.Table):
        if reference.catalog:
            if reference.catalog.casefold() != catalog.casefold():
                raise ValueError('view_dependency_not_local')
            reference.set('catalog', None)
    tree, dependencies = _query(definition.expression.sql(dialect='duckdb'))
    _stable_definition(tree)
    if next(tree.find_all(exp.Anonymous), None) is not None:
        raise ValueError('unverified_view_function')
    visiting.add(name)
    for dependency, namespace in dependencies.items():
        identity = (namespace or 'main', dependency)
        if identity not in tables:
            raise ValueError('view_dependency_not_local')
        if tables[identity] == 'VIEW':
            _stable_local_view(identity, view_sql, tables, catalog, visiting)
    visiting.remove(name)


def snapshot_provided_relations(workspace, *, query_timeout_seconds=5.0, maximum_bytes=128_000_000):
    """Freeze eligible initial tables, without modifying the source database.

    Exact identity and documented column coverage are necessary, not sufficient
    for semantic equivalence. Caller explicitly opts into reuse of official
    inputs. Failures remain skips and never silently trigger model calls here.
    """
    root = Path(workspace).resolve()
    if query_timeout_seconds <= 0 or maximum_bytes < 1:
        raise ValueError('Positive snapshot limits are required.')
    destination = root / '.tableflow-provided'
    if destination.exists():
        raise ValueError('Initial snapshots must be captured once in a fresh workspace.')
    databases = list(root.glob('*.duckdb'))
    if len(databases) != 1 or not databases[0].resolve().is_relative_to(root):
        raise ValueError('One owned starting database is required.')
    database = databases[0]
    initial_hash = fingerprint(database)
    contracts = _contracts(root)
    destination.mkdir()
    rows, skips, used = [], [], 0
    execution = {'threads': 1, **bridge_connection_config(destination)}
    with duckdb.connect(str(database), read_only=True, config=execution) as db:
        db.execute('SET enable_external_access=false')
        catalog = db.execute('SELECT current_database()').fetchone()[0]
        tables = db.execute('SELECT table_schema, table_name, table_type FROM information_schema.tables '
            "WHERE table_catalog=current_database() AND table_schema NOT IN ('information_schema','pg_catalog')").fetchall()
        views = {(schema.casefold(), name.casefold()): sql for schema, name, sql in db.execute(
            'SELECT schema_name,view_name,sql FROM duckdb_views() WHERE NOT internal').fetchall()}
        has_user_functions = bool(db.execute('SELECT count(*) FROM duckdb_functions() WHERE NOT internal').fetchone()[0])
    identities = {(schema.casefold(), name.casefold()): kind for schema, name, kind in tables}
    counts = Counter(name.casefold() for _, name, _ in tables)
    for schema, name, kind in sorted(tables):
        contract = contracts.get(name.casefold())
        if contract is None:
            continue
        if counts[name.casefold()] != 1 or kind not in {'BASE TABLE', 'VIEW'}:
            skips.append({'name': name, 'reason': 'ambiguous_identity_or_not_materialized'})
            continue
        if kind == 'VIEW':
            try:
                if has_user_functions:
                    raise ValueError('provided_view_has_unexpanded_user_functions')
                _stable_local_view((schema.casefold(), name.casefold()), views, identities, catalog)
            except (ValueError, KeyError, sqlglot.errors.SqlglotError) as exc:
                skips.append({'name': name, 'reason': str(exc)[:400]})
                continue
        required = [row.get('name') for row in contract.get('columns') or [] if isinstance(row, dict)]
        if not required or any(not isinstance(value, str) or not value for value in required):
            skips.append({'name': name, 'reason': 'missing_explicit_column_contract'})
            continue
        file = destination / (hashlib.sha256((schema + '\0' + name).encode()).hexdigest() + '.parquet')
        relation = _quote(schema) + '.' + _quote(name)
        db = duckdb.connect(str(database), read_only=True, config=execution)
        timer = threading.Timer(query_timeout_seconds, db.interrupt)
        timer.start()
        try:
            types = db.execute('DESCRIBE SELECT * FROM ' + relation).fetchall()
            columns = [row[0] for row in types]
            if len(set(column.casefold() for column in columns)) != len(columns):
                raise ValueError('ambiguous_columns')
            if {value.casefold() for value in required} - {value.casefold() for value in columns}:
                raise ValueError('missing_required_columns')
            # The only external access is to this owned snapshot path. No
            # agent-supplied SQL, paths or views execute in this connection.
            db.execute('COPY (SELECT * FROM ' + relation + ') TO ' + _literal(file.as_posix()) + ' (FORMAT PARQUET)')
            if used + file.stat().st_size > maximum_bytes:
                raise ValueError('snapshot_byte_budget')
            reader = 'read_parquet(' + _literal(file.as_posix()) + ')'
            actual = db.execute('DESCRIBE SELECT * FROM ' + reader).fetchall()
            if [row[0] for row in actual] != columns:
                raise ValueError('snapshot_column_mismatch')
            projections = []
            for original, transported in zip(types, actual):
                column, dtype = original[:2]
                if dtype != transported[1]:
                    # A reversible transport cast is not a business-level guess.
                    # Exact types and every row must still survive round-trip.
                    expression = 'CAST(' + _quote(column) + ' AS ' + dtype + ') AS ' + _quote(column)
                else:
                    expression = _quote(column)
                projections.append(expression)
            projection = ', '.join(projections)
            reader = '(SELECT ' + projection + ' FROM ' + reader + ')'
            restored = db.execute('DESCRIBE SELECT * FROM ' + reader).fetchall()
            if [(row[0], row[1]) for row in restored] != [(row[0], row[1]) for row in types]:
                raise ValueError('snapshot_type_mismatch')
            mismatch = db.execute('SELECT count(*) FROM ((SELECT * FROM ' + relation +
                ' EXCEPT ALL SELECT * FROM ' + reader + ') UNION ALL (SELECT * FROM ' + reader +
                ' EXCEPT ALL SELECT * FROM ' + relation + '))').fetchone()[0]
            if mismatch:
                raise ValueError('snapshot_rowbag_mismatch')
            count = db.execute('SELECT count(*) FROM ' + reader).fetchone()[0]
            rows.append({'name': name, 'namespace': schema, 'input_alias': '__provided_relation',
                'columns': columns, 'types': [row[1] for row in types], 'observed_rows': count,
                'source_relation_type': kind, 'transport_projection': projection,
                'restored_transport_types': [(original[0], transported[1], original[1])
                    for original, transported in zip(types, actual) if original[1] != transported[1]],
                'snapshot_relative_path': file.relative_to(root).as_posix(),
                'contract_sha256': contract_fingerprint(contract),
                'provenance': {'origin': 'provided_at_start', 'source_sha256': initial_hash,
                    'snapshot_sha256': fingerprint(file), 'roundtrip_verified': True}})
            used += file.stat().st_size
        except (ValueError, duckdb.Error, OSError) as exc:
            skips.append({'name': name, 'reason': str(exc)[:400]})
            if file.is_file():
                file.unlink()
        finally:
            timer.cancel()
            timer.join()
            db.close()
    if fingerprint(database) != initial_hash:
        raise ValueError('Starting source changed during snapshot capture.')
    manifest = {'policy': 'explicit_provided_result_reuse_not_sql_reasoning', 'model_calls': 0,
        'source_database': database.name, 'source_sha256': initial_hash,
        'captured_before_project_actions': True, 'relations': rows, 'skips': skips, 'snapshot_bytes': used}
    (destination / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    return manifest


def prepare_snapshot_reuse(workspace, manifest, *, name, contract):
    """Validate a frozen input and return its generic plan plus persistent SQL."""
    from tableflow.extraction.core.provided_relation import prepare_provided_relation

    root = Path(workspace).resolve()
    matches = [row for row in manifest.get('relations', []) if row['name'].casefold() == name.casefold()]
    if not manifest.get('captured_before_project_actions') or len(matches) != 1:
        return {'status': 'unsupported', 'reason': 'no_unambiguous_initial_snapshot', 'model_calls': 0}
    row = matches[0]
    if row['contract_sha256'] != contract_fingerprint(contract):
        return {'status': 'unsupported', 'reason': 'public_contract_changed', 'model_calls': 0}
    file = (root / row['snapshot_relative_path']).resolve()
    if (not file.is_relative_to(root / '.tableflow-provided') or not file.is_file()
            or fingerprint(file) != row['provenance']['snapshot_sha256']):
        return {'status': 'unsupported', 'reason': 'snapshot_missing_or_changed', 'model_calls': 0}
    required = [column.get('name') for column in contract.get('columns') or [] if isinstance(column, dict)]
    plan = prepare_provided_relation(requested_name=name, relations=matches,
                                    required_columns=required, allow_reuse=True)
    if plan['status'] != 'candidate':
        return plan
    return {**plan, 'snapshot': row,
        'datasource': {'name': row['input_alias'], 'type': 'parquet',
            'connection_config': {'file_path': str(file), 'table_name': row['input_alias']}},
        'execution_sql': 'SELECT ' + row['transport_projection'] + ' FROM "' + row['input_alias'] + '"',
        'persistent_sql': "{{ config(materialized='table') }}\nSELECT " + row['transport_projection'] +
                          ' FROM read_parquet(' + _literal(file.as_posix()) + ')'}
