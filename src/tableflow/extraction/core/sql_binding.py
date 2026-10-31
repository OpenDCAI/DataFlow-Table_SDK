"""Scope-local SQL binding observations; never rewrite the executable query."""

from __future__ import annotations

import sqlglot
import inspect
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope


def inspect_sql_bindings(tree, table_columns):
    known = {name.lower(): {column.lower() for column in columns}
             for name, columns in table_columns.items()}
    report = {name: [] for name in ('unknown_tables', 'unbound_table_qualifiers',
                                   'unknown_columns', 'ambiguous_unqualified_columns',
                                   'binding_analysis_warnings')}
    try:
        # Qualification handles dialect-specific alias visibility and USING.
        # Only this diagnostic copy is expanded, never the submitted SQL.
        # SQLGlot 30 removed infer_schema; older versions still expose it.
        options = {'infer_schema': False} if 'infer_schema' in inspect.signature(qualify).parameters else {}
        normalized = qualify(tree.copy(), dialect='duckdb',
            schema={name: {column: 'UNKNOWN' for column in columns} for name, columns in known.items()},
            validate_qualify_columns=False, allow_partial_qualification=True, **options)
        scopes = list(traverse_scope(normalized))
        selected = {id(scope): {name.lower(): value[1] for name, value in scope.selected_sources.items()}
                    for scope in scopes}
    except sqlglot.errors.OptimizeError as exc:
        # Unsupported scopes are not proof of a wrong binding. The normal
        # read-only execution boundary remains authoritative.
        report['binding_analysis_warnings'].append('Scope analysis unavailable: ' + str(exc)[:240])
        return report

    def columns(source):
        if isinstance(source, exp.Table):
            if not isinstance(source.this, exp.Identifier):
                return None
            return known.get(source.name.lower()) or None
        if isinstance(source, Scope):
            if source.outer_columns:
                return {name.lower() for name in source.outer_columns}
            names = source.expression.named_selects
            if not names or any(name == '*' or name.startswith('_col_') for name in names):
                return None
            return {name.lower() for name in names}
        return None

    def levels(scope):
        yield selected[id(scope)]
        while scope.can_be_correlated and scope.parent is not None:
            scope = scope.parent
            yield selected.get(id(scope), {})

    for scope in scopes:
        local = selected[id(scope)]
        for source in local.values():
            if (isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)
                    and source.name.lower() not in known):
                report['unknown_tables'].append(source.name)
        for column in scope.columns:
            name, qualifier = column.name, column.table
            if column.is_star:
                continue
            if qualifier:
                source = next((sources[qualifier.lower()] for sources in levels(scope)
                               if qualifier.lower() in sources), None)
                if source is None:
                    report['unbound_table_qualifiers'].append(qualifier)
                    continue
                available = columns(source)
                if available is None:
                    report['binding_analysis_warnings'].append('Unverified columns for: ' + qualifier)
                elif name.lower() not in available:
                    report['unknown_columns'].append(qualifier + '.' + name)
                continue
            resolved = False
            for sources in levels(scope):
                schemas = [columns(source) for source in sources.values()]
                matches = sum(schema is not None and name.lower() in schema for schema in schemas)
                if matches > 1:
                    report['ambiguous_unqualified_columns'].append(name)
                    resolved = True
                    break
                if any(schema is None for schema in schemas):
                    report['binding_analysis_warnings'].append('Unverified unqualified column: ' + name)
                    resolved = True
                    break
                if matches:
                    resolved = True
                    break
            if not resolved:
                if '.' in name:
                    table, field = name.split('.', 1)
                    if field.lower() in known.get(table.lower(), set()):
                        name += ' (quoted qualified identifier)'
                report['unknown_columns'].append(name)
    return {key: sorted(set(values)) for key, values in report.items()}
