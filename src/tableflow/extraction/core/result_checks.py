"""Observe null origins without changing answers or automatically retrying."""

from __future__ import annotations

from typing import Callable

import sqlglot
from sqlglot import exp


def inspect_required_nulls(result, required_columns, *, alias_renames=None, maximum_columns=4):
    """Observe completely NULL requested outputs, even for complex SQL scopes.

    Requested columns need not be NOT NULL. This is bounded feedback only and
    does not assign a cause, reject SQL, change data or initiate a model call.
    """
    if result.empty or len({str(name).casefold() for name in result.columns}) != len(result.columns):
        return {}
    renames = alias_renames or {}
    names = {str(renames.get(name, name)).casefold(): name for name in result.columns}
    if len(names) != len(result.columns):
        return {}
    rows, observed, seen = len(result), [], set()
    for requested in required_columns:
        normalized = str(requested).strip().casefold()
        if normalized in seen or normalized not in names:
            continue
        seen.add(normalized)
        if bool(result[names[normalized]].isna().all()):
            observed.append({'column': str(requested), 'null_rows': rows, 'observed_rows': rows,
                'scope': 'returned_result_only', 'cause': 'unverified', 'not_null_constraint': False})
        if len(observed) >= maximum_columns:
            break
    if not observed:
        return {}
    return {'mode': 'observe', 'fully_null_required_outputs': observed, 'warnings': [
        f"Requested output {item['column']} is NULL in all {rows} returned rows. "
        'Check source values, transformations and whether NULLs are intended. This is not a NOT NULL rule; '
        'do not fill values, drop rows or change joins solely to silence this observation.' for item in observed]}


def inspect_null_origins(sql: str, result, tables: list[dict], *,
                         execute_probe: Callable, cache: dict, samples_enabled: bool = True) -> dict:
    if result.empty or len({str(column).lower() for column in result.columns}) != len(result.columns):
        return {}
    null_counts = {str(column).lower(): int(result[column].isna().sum()) for column in result.columns}
    null_columns = {column for column, count in null_counts.items() if count == len(result)}
    if not any(null_counts.values()):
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
    left_aliases = {join.this.alias_or_name.lower() for join in tree.args.get('joins') or []
                    if str(join.side).upper() == 'LEFT'}
    partial = []
    checks = []
    for expression in tree.selects:
        output = expression.alias_or_name.lower()
        if not null_counts.get(output):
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
        if output not in null_columns:
            if alias in left_aliases and len(partial) < 4:
                partial.append({'output': expression.alias_or_name,
                    'source_alias': alias, 'source_column': column.name,
                    'null_rows': null_counts[output], 'observed_rows': len(result),
                    'scope': 'returned_result_only', 'origin': 'unverified',
                    'note': 'May be source NULLs or unmatched rows; no join-coverage probe was requested.'})
            continue
        source = profiles.get(sources[alias], {})
        profile = next((item for item in source.get('columns', [])
                        if str(item.get('name')).lower() == column.name.lower()), None)
        if profile is None:
            continue
        source_all_null = not bool(profile.get('sample_values')) if samples_enabled and source.get('rows', 0) > 0 else None
        checks.append({'output': expression.alias_or_name, 'source_alias': alias,
                       'source_column': column.name, 'source_all_null': source_all_null,
                       'origin': 'source_null' if source_all_null else 'unverified'})
    if not checks and not partial:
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
    elif left_joins and checks:
        probe_status = 'unsupported_scope'
    warnings = [f"{check['output']} is null in {check['null_rows']}/{check['observed_rows']} returned rows "
                'from a LEFT JOIN. Verify source values and whether unmatched rows are intended; '
                'this observation does not authorize filtering, filling NULLs or changing the join.'
                for check in partial]
    for check in checks:
        matches = coverage.get(check['source_alias'])
        if matches is not None:
            check['matched_rows'] = matches
            check['origin'] = 'unmatched_left_join' if matches == 0 else 'matched_rows_null'
            if matches == 0:
                warnings.append(f"{check['output']} is null after an unmatched LEFT JOIN; verify whether unmatched rows were intended.")
    return {'null_origins': checks[:4], 'partial_null_outputs': partial, 'probe_status': probe_status,
            'join_matches': coverage, 'unchecked_left_joins': max(0, len(left_joins) - len(coverage)),
            'warnings': warnings, 'mode': 'observe'}
