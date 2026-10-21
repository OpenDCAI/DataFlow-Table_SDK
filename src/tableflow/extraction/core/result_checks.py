"""Observe null origins without changing answers or automatically retrying."""

from __future__ import annotations

from typing import Callable

import sqlglot
from sqlglot import exp


def inspect_null_origins(sql: str, result, tables: list[dict], *,
                         execute_probe: Callable, cache: dict, samples_enabled: bool = True) -> dict:
    if result.empty:
        return {}
    null_columns = {str(column).lower() for column in result.columns if result[column].isna().all()}
    if not null_columns:
        return {}
    try:
        tree = sqlglot.parse_one(sql, read='duckdb')
    except sqlglot.errors.ParseError:
        return {}
    if not isinstance(tree, exp.Select) or tree.args.get('with_'):
        return {}
    sources = {}
    nodes = [tree.args.get('from_').this] if tree.args.get('from_') else []
    nodes.extend(join.this for join in tree.args.get('joins') or [])
    if any(not isinstance(node, exp.Table) for node in nodes):
        return {}
    for node in nodes:
        sources[node.alias_or_name.lower()] = node.name.lower()
    profiles = {str(table.get('name')).lower(): table for table in tables}
    checks = []
    for expression in tree.selects:
        if expression.alias_or_name.lower() not in null_columns:
            continue
        column = expression.unalias()
        if not isinstance(column, exp.Column) or isinstance(column.this, exp.Star):
            continue
        aliases = [column.table.lower()] if column.table else [alias for alias, name in sources.items()
            if any(str(item.get('name')).lower() == column.name.lower()
                   for item in profiles.get(name, {}).get('columns', []))]
        if len(aliases) != 1 or aliases[0] not in sources:
            continue
        alias = aliases[0]
        source = profiles.get(sources[alias], {})
        profile = next((item for item in source.get('columns', [])
                        if str(item.get('name')).lower() == column.name.lower()), None)
        if profile is None:
            continue
        source_all_null = not bool(profile.get('sample_values')) if samples_enabled and source.get('rows', 0) > 0 else None
        checks.append({'output': expression.alias_or_name, 'source_alias': alias,
                       'source_column': column.name, 'source_all_null': source_all_null,
                       'origin': 'source_null' if source_all_null else 'unverified'})
    if not checks:
        return {}
    left_joins = [join for join in tree.args.get('joins') or [] if str(join.side).upper() == 'LEFT']
    joins_to_check = left_joins[:4]
    # Complex scopes need lineage analysis, not a speculative probe rewrite.
    simple = not any(tree.args.get(key) for key in ('group', 'having', 'distinct'))
    simple = simple and not tree.find(exp.AggFunc) and not tree.find(exp.Window) and not tree.find(exp.Subquery)
    probe_status = 'not_needed'
    coverage = {}
    nullable_join_output = any(check['source_alias'] in {join.this.alias_or_name.lower() for join in left_joins}
                               for check in checks)
    if joins_to_check and simple and nullable_join_output:
        if sql not in cache:
            rewritten = tree.copy()
            identifiers = {node.name.lower() for node in tree.find_all(exp.Identifier)}
            identifiers.update(str(column.get('name')).lower() for table in tables
                               for column in table.get('columns', []))
            markers = {}
            for index, join in enumerate(rewritten.args.get('joins') or []):
                if str(join.side).upper() != 'LEFT' or len(markers) >= 4:
                    continue
                table = join.this
                alias = table.alias_or_name
                marker = f'__tf_match_{index}'
                while marker.lower() in identifiers:
                    marker += '_'
                identifiers.add(marker.lower())
                original = table.copy()
                original.set('alias', None)
                right = exp.select('*', exp.alias_(exp.Literal.number(1), marker)).from_(original)
                join.set('this', right.subquery(alias=alias))
                rewritten.append('expressions', exp.alias_(exp.column(marker, table=alias), marker))
                markers[alias.lower()] = marker
            probe = exp.select(*[exp.alias_(exp.Count(this=exp.column(marker)), marker)
                                 for marker in markers.values()]).from_(rewritten.subquery(alias='__tf_observed'))
            try:
                counts = execute_probe(probe.sql(dialect='duckdb'))['data'][0]
                cache[sql] = {'status': 'checked', 'matched_rows': {
                    alias: int(counts[marker]) for alias, marker in markers.items()
                }}
            except Exception as exc:
                cache[sql] = {'status': 'unverified', 'reason': type(exc).__name__}
        probe_status = cache[sql]['status']
        coverage = cache[sql].get('matched_rows') or {}
    elif left_joins:
        probe_status = 'unsupported_scope'
    warnings = []
    for check in checks:
        matches = coverage.get(check['source_alias'])
        if matches is not None:
            check['matched_rows'] = matches
            check['origin'] = 'unmatched_left_join' if matches == 0 else 'matched_rows_null'
            if matches == 0:
                warnings.append(f"{check['output']} is null after an unmatched LEFT JOIN; verify whether unmatched rows were intended.")
    return {'null_origins': checks[:4], 'probe_status': probe_status,
            'join_matches': coverage, 'unchecked_left_joins': max(0, len(left_joins) - 4),
            'warnings': warnings, 'mode': 'observe'}
