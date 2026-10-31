"""Preserve current local-view expressions when replacing a dependent view."""

from collections import defaultdict
import hashlib

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


def protect_view_writeback(sql, *, views, relations, target_names, catalog, default_schema='main',
                           maximum_views=32, maximum_characters=128000, verified_builtins=()):
    """Inline only dependency paths reaching a same-named destination view.

    Supplied definitions must come from the caller's current local catalog.
    Clock expressions remain live SQL, not sampled values. Arbitrary functions,
    dynamic reads, ambiguous names and cycles are unsupported, not guessed.
    This is writeback binding safety, not a query or business-logic repair.
    """
    result = {'status': 'unchanged', 'sql': sql, 'model_calls': 0, 'data_values_frozen': False,
              'business_logic_modified': False, 'expanded_views': []}
    if (not isinstance(sql, str) or type(maximum_views) is not int or maximum_views < 1
            or type(maximum_characters) is not int or not 0 < len(sql) <= maximum_characters):
        return {**result, 'status': 'unsupported', 'sql': None, 'reason': 'invalid_writeback_limits_or_sql'}
    names = {name.casefold() for name in target_names if isinstance(name, str) and name}
    builtins = {name.casefold() for name in verified_builtins}
    index = defaultdict(list)
    for row in views:
        index[(row['schema'].casefold(), row['name'].casefold())].append(row)
    collisions = {identity for identity in index if identity[1] in names}
    if not collisions:
        return result
    local = {(schema.casefold(), name.casefold()) for schema, name in relations}
    parsed, touches, visiting = {}, {}, set()
    expanded = []

    def query(text):
        statements = [item for item in sqlglot.parse(text, read='duckdb') if item is not None]
        if len(statements) != 1 or not isinstance(statements[0], exp.Query):
            raise ValueError('single_readonly_query_required')
        tree = statements[0]
        if any(isinstance(node, (exp.DDL, exp.DML, exp.Command, exp.Into)) for node in tree.walk()):
            raise ValueError('mutating_view_definition')
        return tree

    def identity(source, *, definition_schema=None):
        if not isinstance(source.this, exp.Identifier):
            raise ValueError('dynamic_view_dependencies_unsupported')
        if source.catalog and source.catalog.casefold() != catalog.casefold():
            raise ValueError('view_dependency_not_in_local_catalog')
        if not source.db and definition_schema not in (None, default_schema.casefold()):
            raise ValueError('unresolved_view_creation_search_path')
        value = ((source.db or default_schema).casefold(), source.name.casefold())
        if value not in local:
            raise ValueError('view_dependency_not_in_local_relations')
        return value

    def references(tree):
        for scope in traverse_scope(tree):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table):
                    yield source

    def visit(value):
        if value not in index:
            return False
        if value in visiting:
            raise ValueError('cyclic_view_definition')
        if value in touches:
            return touches[value]
        if len(index[value]) != 1 or len(parsed) >= maximum_views:
            raise ValueError('ambiguous_or_over_budget_view_catalog')
        row = index[value][0]
        raw = row['sql']
        if not isinstance(raw, str) or len(raw) > maximum_characters:
            raise ValueError('view_definition_text_budget')
        statements = [item for item in sqlglot.parse(raw, read='duckdb') if item is not None]
        if (len(statements) != 1 or not isinstance(statements[0], exp.Create)
                or str(statements[0].args.get('kind') or '').upper() != 'VIEW'
                or not isinstance(statements[0].expression, exp.Query)):
            raise ValueError('literal_create_view_required')
        declaration = statements[0].this
        if isinstance(declaration, exp.Schema):
            raise ValueError('view_column_alias_list_not_supported')
        if (not isinstance(declaration, exp.Table) or declaration.name.casefold() != value[1]
                or declaration.db and declaration.db.casefold() != value[0]
                or declaration.catalog and declaration.catalog.casefold() != catalog.casefold()):
            raise ValueError('view_definition_identity_mismatch')
        tree = query(statements[0].expression.sql(dialect='duckdb'))
        children = [identity(source, definition_schema=value[0]) for source in references(tree)]
        for function in tree.find_all(exp.Func):
            name = function.name if isinstance(function, exp.Anonymous) else function.sql_name()
            if (isinstance(function, exp.Anonymous) and name.casefold() not in builtins) or name.upper() in {
                    'RAND', 'RANDOM', 'UUID', 'UUIDV4', 'UUIDV7', 'NEXTVAL', 'CURRVAL',
                    'CURRENT_SETTING', 'GETVARIABLE', 'CURRENT_USER', 'CURRENT_DATABASE', 'CURRENT_SCHEMA'}:
                raise ValueError('unverified_or_volatile_view_function')
        parsed[value] = tree
        visiting.add(value)
        dependent = [visit(child) for child in children]
        visiting.remove(value)
        touches[value] = value in collisions or any(dependent)
        return touches[value]

    def rebind(tree, *, definition_schema=None):
        for scope in list(traverse_scope(tree)):
            for _, source in list(scope.selected_sources.values()):
                if not isinstance(source, exp.Table):
                    continue
                # The root query was already executed by its normal executor.
                # Public file readers unrelated to local views need no rewrite.
                if definition_schema is None and not isinstance(source.this, exp.Identifier):
                    continue
                value = identity(source, definition_schema=definition_schema)
                if value not in touches or not touches[value]:
                    if definition_schema is not None:
                        # A stored view's physical names must not bind to an
                        # unrelated CTE in the query receiving its definition.
                        source.set('db', exp.to_identifier(value[0], quoted=True))
                        source.set('catalog', None)
                        for column in scope.columns:
                            if column.table.casefold() == source.alias_or_name.casefold():
                                column.set('catalog', None)
                    continue
                body = rebind(parsed[value].copy(), definition_schema=value[0])
                alias = source.alias_or_name
                source.replace(body.subquery(alias=alias))
                for column in scope.columns:
                    if column.table.casefold() == alias.casefold():
                        column.set('db', None)
                        column.set('catalog', None)
                if value not in expanded:
                    expanded.append(value)
        return tree

    try:
        root = query(sql)
        for source in references(root):
            if not isinstance(source.this, exp.Identifier):
                continue
            visit(identity(source))
        rewritten = rebind(root)
        if not expanded:
            return result
        text = rewritten.sql(dialect='duckdb')
        if len(text) > maximum_characters:
            raise ValueError('expanded_writeback_text_budget')
        return {**result, 'status': 'rewritten', 'sql': text,
                'expanded_views': [{'schema': schema, 'name': name,
                    'definition_sha256': hashlib.sha256(index[(schema, name)][0]['sql'].encode()).hexdigest()}
                    for schema, name in expanded]}
    except (ValueError, TypeError, KeyError, RecursionError, sqlglot.errors.SqlglotError) as error:
        return {**result, 'status': 'unsupported', 'sql': None, 'reason': str(error)[:400]}
