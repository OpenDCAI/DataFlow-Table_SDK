"""Prepare declared relational inputs without reconstructing their semantics.

Definitions are caller-provided read-only SQL, not generated answers. The helper
never calls a model and never silently returns a partially narrowed input set.
"""

from collections import defaultdict
import hashlib
from pathlib import Path
import threading
import time
from uuid import uuid4

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .native_engine import _table_name_from_spec, load_native_tables


def _quote(value):
    return '"' + value.replace('"', '""') + '"'


def _literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _query(sql):
    statements = [tree for tree in sqlglot.parse(sql, read='duckdb') if tree is not None]
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError('Logical inputs require a single read-only query.')
    tree = statements[0]
    if any(isinstance(node, (exp.DDL, exp.DML, exp.Command, exp.Into)) for node in tree.walk()):
        raise ValueError('Logical inputs cannot contain mutations.')
    dependencies = {}
    for scope in traverse_scope(tree):
        for name, _ in scope.references:
            # SQLGlot omits SEMI/ANTI right operands from selected_sources.
            # They remain execution dependencies even though they project no columns.
            source = scope.sources.get(name)
            if not isinstance(source, exp.Table):
                continue
            if not isinstance(source.this, exp.Identifier) or source.catalog or source.db not in {'', 'main'}:
                raise ValueError('Only named local inputs are supported; no file, network or catalog functions.')
            dependencies[source.name.casefold()] = source.db
    return tree, dependencies


def _stable_definition(tree):
    volatile = {'RANDOM', 'RAND', 'RANDN', 'UUID', 'UUIDV4', 'UUIDV7', 'GEN_RANDOM_UUID', 'NEXTVAL',
                'CURRVAL', 'CURRENT_TIMESTAMP', 'CURRENT_DATE', 'CURRENT_TIME', 'NOW', 'GET_CURRENT_TIMESTAMP',
                'CURRENT_SETTING', 'GETVARIABLE', 'CURRENT_USER', 'CURRENT_DATABASE', 'CURRENT_SCHEMA'}
    for node in tree.find_all(exp.Func):
        name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
        if name.upper() in volatile:
            raise ValueError('Volatile or session-dependent inputs require the normal execution path.')


def inline_logical_inputs(sql, definitions, *, maximum_definitions=32):
    """Compile named logical inputs into CTEs without changing a query's shape.

    Namespace generated CTEs so the downstream query's local CTEs, aliases,
    ORDER BY and LIMIT keep their original meaning. Only reachable definitions
    are included. Physical source validation remains the executor's job.
    """
    root, dependencies = _query(sql)
    index = defaultdict(list)
    for definition in definitions:
        index[definition['name'].casefold()].append(definition)
    ordered, parsed, visiting = [], {}, set()

    def visit(name):
        if name not in index or name in parsed:
            return
        if name in visiting:
            raise ValueError('Cyclic logical input definitions.')
        if len(index[name]) != 1:
            raise ValueError('Ambiguous logical input definition.')
        if len(parsed) + len(visiting) >= maximum_definitions:
            raise ValueError('Logical input graph exceeds its declared preparation limit.')
        tree, children = _query(index[name][0]['sql'])
        _stable_definition(tree)
        visiting.add(name)
        for child in children:
            visit(child)
        visiting.remove(name)
        parsed[name] = tree
        ordered.append(name)

    for name in dependencies:
        visit(name)
    if not ordered:
        return root.sql(dialect='duckdb')
    occupied = {node.alias_or_name.casefold() for tree in [root, *parsed.values()]
                for node in tree.find_all(exp.Table, exp.CTE)}
    names = {}
    for name in ordered:
        generated = '__tf_input_' + hashlib.sha256(name.encode()).hexdigest()[:12]
        while generated.casefold() in occupied:
            generated += '_'
        names[name] = generated
        occupied.add(generated.casefold())

    def rebind(tree):
        for scope in traverse_scope(tree):
            aliases = set()
            for name, _ in list(scope.references):
                source = scope.sources.get(name)
                if not isinstance(source, exp.Table) or source.name.casefold() not in names:
                    continue
                alias = source.alias_or_name
                aliases.add(alias.casefold())
                if not source.args.get('alias'):
                    source.set('alias', exp.TableAlias(this=exp.to_identifier(alias)))
                source.set('this', exp.to_identifier(names[source.name.casefold()]))
                source.set('db', None)
            for column in scope.columns:
                if column.table.casefold() in aliases and column.db == 'main':
                    column.set('db', None)
        return tree

    ctes = [exp.CTE(this=rebind(parsed[name]), alias=exp.TableAlias(this=exp.to_identifier(names[name])))
            for name in ordered]
    root = rebind(root)
    existing = root.args.get('with_')
    root.set('with_', exp.With(expressions=ctes + (list(existing.expressions) if existing else []),
                               recursive=bool(existing and existing.args.get('recursive'))))
    return root.sql(dialect='duckdb')


def prepare_logical_inputs(datasource_specs, definitions, requested_inputs, *, cache_directory,
                           timeout_seconds=30, maximum_definitions=32):
    """Materialize a bounded input graph, preserving duplicates, NULLs and types.

    Each definition is ``{name, sql}``; ``requested_inputs`` lists the intended
    function inputs, not all relations mentioned in a project. On ambiguity,
    unsupported SQL, timeout or failed roundtrip, return the original sources.
    The caller decides whether and when to use that explicit fallback.
    """
    original = list(datasource_specs)
    fallback = {'status': 'unsupported', 'original_datasources': original,
                'preferred_datasources': original, 'evidence': [], 'model_calls': 0}
    created = []
    cache = None
    started = time.monotonic()
    try:
        cache = Path(cache_directory).resolve()
        if timeout_seconds <= 0 or maximum_definitions < 1:
            raise ValueError('Preparation limits must be positive.')
        if (not requested_inputs or any(not isinstance(name, str) or not name for name in requested_inputs)
                or len({name.casefold() for name in requested_inputs}) != len(requested_inputs)):
            raise ValueError('Declare distinct nonempty logical input names.')
        physical = defaultdict(list)
        for source in original:
            if not isinstance(source, dict):
                raise ValueError('Physical source specifications must be mappings.')
            if str(source.get('type', '')).lower() not in {'csv', 'sqlite', 'parquet'}:
                continue
            if str(source.get('type', '')).lower() == 'sqlite' and not (source.get('connection_config') or {}).get('table_name'):
                continue  # Implicit SQLite discovery is not an unambiguous logical binding.
            physical[_table_name_from_spec(source).casefold()].append(source)
        logical = defaultdict(list)
        for definition in definitions:
            if not isinstance(definition, dict) or not isinstance(definition.get('name'), str) or not definition['name']:
                raise ValueError('Logical definitions require a nonempty name.')
            logical[str(definition['name']).casefold()].append(definition)
        ordered, parsed, visiting, leaves = [], {}, set(), set()

        def visit(name):
            key = name.casefold()
            if physical.get(key):
                if len(physical[key]) != 1 or logical.get(key):
                    raise ValueError('Ambiguous physical/logical input: ' + name)
                leaves.add(key)
                return
            if key in visiting:
                raise ValueError('Cyclic logical inputs: ' + name)
            if key in parsed:
                return
            if len(logical.get(key, [])) != 1:
                raise ValueError('Missing or ambiguous logical definition: ' + name)
            if len(parsed) + len(visiting) >= maximum_definitions:
                raise ValueError('Logical input graph exceeds its declared preparation limit.')
            definition = logical[key][0]
            tree, dependencies = _query(definition['sql'])
            _stable_definition(tree)
            visiting.add(key)
            for dependency, qualifier in dependencies.items():
                if qualifier and dependency in logical:
                    raise ValueError('Virtual inputs must be referenced without a catalog qualifier.')
                visit(dependency)
            visiting.remove(key)
            parsed[key] = (definition, tree)
            ordered.append(key)

        for name in requested_inputs:
            visit(name)
        if not ordered:
            return {**fallback, 'status': 'prepared', 'reason': '',
                    'preferred_datasources': [physical[name.casefold()][0] for name in requested_inputs]}
        cache.mkdir(parents=True, exist_ok=True)
        outputs = {name.casefold(): cache / (uuid4().hex + '.parquet') for name in requested_inputs
                   if name.casefold() in parsed}
        if any(path.exists() for path in outputs.values()):
            raise ValueError('Refusing to overwrite an existing cache file.')
        frames = load_native_tables([physical[name][0] for name in sorted(leaves)]) if leaves else {}
        ctes = ', '.join(_quote(parsed[key][0]['name']) + ' AS (' + parsed[key][1].sql(dialect='duckdb') + ')'
                         for key in ordered)
        evidence, preferred = [], []
        with duckdb.connect(config={'threads': '1', 'memory_limit': '512MB'}) as db:
            db.execute('SET allowed_paths=[' + ','.join(_literal(path) for path in outputs.values()) + ']')
            # Trusted input loading is finished before any supplied SQL executes.
            for index, (name, frame) in enumerate(frames.items()):
                temporary = '__tf_load_' + str(index)
                while temporary.casefold() in physical or temporary.casefold() in logical:
                    temporary += '_'
                db.register(temporary, frame)
                db.execute('CREATE TEMP TABLE ' + _quote(name) + ' AS SELECT * FROM ' + _quote(temporary))
                db.unregister(temporary)
            db.execute('SET enable_external_access=false')
            db.execute('BEGIN TRANSACTION')
            for index, name in enumerate(requested_inputs):
                key = name.casefold()
                if key not in parsed:
                    preferred.append(physical[key][0])
                    continue
                remaining = timeout_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError('Logical input preparation timed out.')
                timer = threading.Timer(remaining, db.interrupt)
                timer.daemon = True
                timer.start()
                try:
                    table = '__tf_result_' + str(index)
                    while table.casefold() in physical or table.casefold() in logical:
                        table += '_'
                    query = 'WITH ' + ctes + ' SELECT * FROM ' + _quote(parsed[key][0]['name'])
                    columns = [column[0] for column in db.execute('DESCRIBE ' + query).fetchall()]
                    if len({column.casefold() for column in columns}) != len(columns):
                        raise ValueError('Logical inputs require unambiguous output column names.')
                    db.execute('CREATE TEMP TABLE ' + _quote(table) + ' AS ' + query)
                    path = outputs[key]
                    created.append(path)
                    db.execute('COPY ' + _quote(table) + ' TO ' + _literal(path) + ' (FORMAT PARQUET)')
                    temporary = 'SELECT * FROM ' + _quote(table)
                    parquet = 'SELECT * FROM read_parquet(' + _literal(path) + ')'
                    mismatch = db.execute('SELECT count(*) FROM ((' + temporary + ' EXCEPT ALL ' + parquet +
                        ') UNION ALL (' + parquet + ' EXCEPT ALL ' + temporary + ')) differences').fetchone()[0]
                    if mismatch:
                        raise ValueError('Logical input cache roundtrip changed values or multiplicity.')
                    source_spec = {'name': name, 'type': 'parquet',
                                   'connection_config': {'file_path': str(path), 'table_name': name}}
                    # Validate the actual native loader too, not just the Parquet file.
                    # For example, a dataframe loader can collapse NaN into NULL.
                    loaded = load_native_tables([source_spec])[name]
                    with duckdb.connect(config={'threads': '1', 'memory_limit': '512MB'}) as check:
                        check.register('__loaded', loaded)
                        stored = 'SELECT * FROM read_parquet(' + _literal(path) + ')'
                        schema = check.execute('DESCRIBE ' + stored).fetchall()
                        restored = 'SELECT ' + ','.join('CAST(' + _quote(column[0]) + ' AS ' + column[1] + ') AS '
                            + _quote(column[0]) for column in schema) + ' FROM __loaded'
                        native_mismatch = check.execute('SELECT count(*) FROM ((' + stored + ' EXCEPT ALL '
                            + restored + ') UNION ALL (' + restored + ' EXCEPT ALL ' + stored + ')) d').fetchone()[0]
                    if native_mismatch:
                        raise ValueError('Native loader roundtrip changed logical input values or multiplicity.')
                    if time.monotonic() - started > timeout_seconds:
                        raise TimeoutError('Logical input preparation timed out during roundtrip validation.')
                    evidence.append({'name': name, 'rows': db.execute('SELECT count(*) FROM ' + _quote(table)).fetchone()[0],
                        'roundtrip_mismatches': mismatch, 'native_loader_mismatches': native_mismatch,
                        'sql_sha256': hashlib.sha256(query.encode()).hexdigest(),
                        'definition_sha256': hashlib.sha256(parsed[key][0]['sql'].encode()).hexdigest(),
                        'source_aliases': sorted(leaves)})
                    preferred.append(source_spec)
                finally:
                    timer.cancel()
                    timer.join()
            db.execute('COMMIT')
        return {**fallback, 'status': 'prepared', 'reason': '', 'preferred_datasources': preferred,
                'evidence': evidence, 'prepared_definitions': [parsed[key][0] for key in ordered],
                'elapsed_seconds': time.monotonic() - started}
    except (ValueError, TypeError, KeyError, OSError, TimeoutError, duckdb.Error, sqlglot.errors.SqlglotError) as exc:
        cleanup_errors = []
        for path in created:
            if path.resolve().is_relative_to(cache) and path.exists():
                try:
                    path.unlink()
                except OSError as cleanup_error:
                    cleanup_errors.append({'path': str(path), 'error_type': type(cleanup_error).__name__})
        return {**fallback, 'reason': str(exc)[:800], 'error_type': type(exc).__name__,
                'cleanup_errors': cleanup_errors, 'elapsed_seconds': time.monotonic() - started}
