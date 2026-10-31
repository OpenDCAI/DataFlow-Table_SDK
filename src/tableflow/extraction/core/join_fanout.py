"""Counts-only observations of direct join prefixes, never a SQL repair."""

from copy import deepcopy

import sqlglot
from sqlglot import exp


SCOPE = ('Join-prefix counts before WHERE, GROUP BY, HAVING, QUALIFY, DISTINCT, ordering and limits. '
         'Repeated left rows are preserved. Multiplication can be a legitimate one-to-many relationship; '
         'these counts do not authorize DISTINCT, filtering, aggregation or a change of population, '
         'and do not certify business correctness or output grain.')
COUNTS = ('left_rows', 'matched_left_rows', 'multiplied_left_rows', 'max_right_matches', 'joined_rows')


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _terms(node):
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return [*_terms(node.this), *_terms(node.expression)]
    return [node]


def _table(node):
    if (not isinstance(node, exp.Table) or not isinstance(node.this, exp.Identifier)
            or node.catalog or node.db not in ('', 'main')):
        raise ValueError('only_direct_local_tables')
    if (any(char in node.name for char in ('/', '\\', ':'))
            or node.name.casefold().endswith(('.parquet', '.csv', '.tsv', '.json', '.jsonl', '.ndjson', '.arrow'))):
        raise ValueError('file_like_identifiers_are_not_verified_local_tables')
    if any(value for key, value in node.args.items() if key not in {'this', 'db', 'catalog', 'alias'}):
        raise ValueError('unsupported_table_modifier')
    alias = node.args.get('alias')
    if alias is not None and alias.args.get('columns'):
        raise ValueError('column_alias_lists_are_ambiguous')
    return node.alias_or_name.casefold()


def _column(node):
    if (not isinstance(node, exp.Column) or not isinstance(node.this, exp.Identifier)
            or not node.table or node.db or node.catalog):
        raise ValueError('join_keys_require_qualified_columns')
    return node.table.casefold()


def join_fanout_plan(sql, maximum_joins=3):
    """Compile at most three prefix-edge observations into ONE count query.

    Only one direct local-table root SELECT is supported. Joins must be INNER
    or LEFT, with ON consisting solely of AND-connected column equalities from
    the existing left prefix to the new right alias. Composite keys and NULLs
    use ordinary SQL equality. main-qualified tables are allowed; other schemas,
    catalogs, table functions, USING, OR, key expressions and ambiguous aliases
    are refused. All joins are validated, even when only a prefix is observed.

    Original projections/filters are not executed. In particular, a timestamp
    projection does not prevent observing a stable table join. This is not a
    validator for the original query or a uniqueness/foreign-key assertion.
    """
    unsupported = {'status': 'unsupported', 'probe_sql': None, 'edges': [], 'model_calls': 0}
    if type(maximum_joins) is not int or not 1 <= maximum_joins <= 3:
        return {**unsupported, 'reason': 'maximum_joins_must_be_one_to_three'}
    if not isinstance(sql, str):
        return {**unsupported, 'reason': 'sql_must_be_text'}
    try:
        trees = [tree for tree in sqlglot.parse(sql, read='duckdb') if tree is not None]
        if len(trees) != 1 or not isinstance(trees[0], exp.Select):
            raise ValueError('one_root_select_required')
        tree = trees[0]
        if (tree.args.get('with_') or tree.args.get('sample') or tree.args.get('laterals')
                or any(isinstance(node, (exp.Subquery, exp.CTE, exp.DDL, exp.DML, exp.Command, exp.Into))
                       or isinstance(node, exp.Select) and node is not tree for node in tree.walk())):
            raise ValueError('complex_or_mutating_scope')
        source = tree.args.get('from_')
        if source is None or any(value for key, value in source.args.items() if key != 'this'):
            raise ValueError('one_direct_from_required')
        base = source.this
        aliases = {_table(base)}
        joins = tree.args.get('joins') or []
        if not joins:
            raise ValueError('no_join_edges')
        edges, keys_by_edge = [], []
        for index, join in enumerate(joins):
            if any(value for key, value in join.args.items() if key not in {'this', 'on', 'side', 'kind'}):
                raise ValueError('unsupported_join_form')
            side, kind = str(join.side).upper(), str(join.kind).upper()
            if side == 'LEFT' and kind in ('', 'OUTER'):
                join_type = 'LEFT'
            elif not side and kind in ('', 'INNER'):
                join_type = 'INNER'
            else:
                raise ValueError('only_inner_and_left_joins')
            right_alias = _table(join.this)
            if right_alias in aliases:
                raise ValueError('ambiguous_relation_alias')
            if join.args.get('on') is None:
                raise ValueError('explicit_on_required')
            keys = []
            for equality in _terms(join.args['on']):
                if not isinstance(equality, exp.EQ):
                    raise ValueError('only_conjunctive_column_equalities')
                left, right = equality.this, equality.expression
                lalias, ralias = _column(left), _column(right)
                if lalias == right_alias and ralias in aliases:
                    left, right, lalias, ralias = right, left, ralias, lalias
                if lalias not in aliases or ralias != right_alias:
                    raise ValueError('key_must_connect_left_prefix_to_new_right')
                keys.append((left, right))
            if not keys:
                raise ValueError('explicit_join_keys_required')
            edges.append({'edge_index': index, 'join_type': join_type,
                'left_aliases': sorted(aliases), 'right_alias': join.this.alias_or_name,
                'keys': [{'left_alias': left.table, 'left_column': left.name,
                          'right_alias': right.table, 'right_column': right.name} for left, right in keys]})
            keys_by_edge.append(keys)
            aliases.add(right_alias)

        occupied = {node.name.casefold() for node in tree.find_all(exp.Identifier)}

        def fresh(stem):
            while stem.casefold() in occupied:
                stem += '_'
            occupied.add(stem.casefold())
            return stem

        ctes, probes = [], []
        for edge, keys in zip(edges[:maximum_joins], keys_by_edge):
            index = edge['edge_index']
            prefix, frequency = fresh('__tf_jf_left_' + str(index)), fresh('__tf_jf_freq_' + str(index))
            key_names = [fresh('__tf_jf_key_' + str(index) + '_' + str(k)) for k in range(len(keys))]
            match_name = fresh('__tf_jf_matches_' + str(index))
            prefix_query = exp.select(*[exp.alias_(left.copy(), name, quoted=True)
                for (left, _), name in zip(keys, key_names)]).from_(base.copy())
            prefix_query.set('joins', [join.copy() for join in joins[:index]])
            frequency_query = exp.select(*[exp.alias_(right.copy(), name, quoted=True)
                for (_, right), name in zip(keys, key_names)],
                exp.alias_(exp.Count(this=exp.Star()), match_name, quoted=True)).from_(joins[index].this.copy())
            frequency_query = frequency_query.group_by(*[right.copy() for _, right in keys])
            ctes.extend([_quote(prefix) + ' AS (' + prefix_query.sql(dialect='duckdb') + ')',
                         _quote(frequency) + ' AS (' + frequency_query.sql(dialect='duckdb') + ')'])
            matches = 'f.' + _quote(match_name)
            on = ' AND '.join('l.' + _quote(key) + ' = f.' + _quote(key) for key in key_names)
            unmatched = '1' if edge['join_type'] == 'LEFT' else '0'
            probes.append(f'SELECT {index} AS edge_index, COUNT(*) AS left_rows, '
                f'COALESCE(SUM(CASE WHEN {matches} IS NOT NULL THEN 1 ELSE 0 END),0) AS matched_left_rows, '
                f'COALESCE(SUM(CASE WHEN {matches}>1 THEN 1 ELSE 0 END),0) AS multiplied_left_rows, '
                f'COALESCE(MAX({matches}),0) AS max_right_matches, '
                f'COALESCE(SUM(CASE WHEN {matches} IS NULL THEN {unmatched} ELSE {matches} END),0) AS joined_rows '
                f'FROM {_quote(prefix)} AS l LEFT JOIN {_quote(frequency)} AS f ON {on}')
        return {'status': 'planned', 'probe_sql': 'WITH ' + ', '.join(ctes) + ' ' + ' UNION ALL '.join(probes),
                'edges': edges[:maximum_joins], 'unchecked_join_count': max(0, len(edges) - maximum_joins),
                'model_calls': 0, 'scope': SCOPE}
    except (ValueError, TypeError, AttributeError, sqlglot.errors.SqlglotError) as exc:
        return {**unsupported, 'reason': str(exc)[:200] if isinstance(exc, ValueError) else type(exc).__name__}


def _observations(plan, response):
    rows = response['data']
    if not isinstance(rows, (list, tuple)) or len(rows) != len(plan['edges']):
        raise ValueError('Require one count row per planned edge.')
    by_index = {}
    for row in rows:
        index = row['edge_index']
        if type(index) is not int or index in by_index:
            raise ValueError('Ambiguous edge count response.')
        counts = {key: row[key] for key in COUNTS}
        if any(type(count) is not int or count < 0 for count in counts.values()):
            raise ValueError('Nonnegative integer counts only.')
        by_index[index] = counts
    if set(by_index) != {edge['edge_index'] for edge in plan['edges']}:
        raise ValueError('Count response identities do not match planned edges.')
    result = []
    for edge in plan['edges']:
        counts = by_index[edge['edge_index']]
        left, matched, multiplied, maximum, joined = (counts[key] for key in COUNTS)
        unmatched = left - matched if edge['join_type'] == 'LEFT' else 0
        if (not 0 <= multiplied <= matched <= left or bool(matched) != bool(maximum)
                or bool(multiplied) != (maximum > 1)
                or not unmatched + matched + multiplied <= joined <= unmatched + matched * maximum):
            raise ValueError('Inconsistent join count response.')
        result.append({**edge, 'counts': counts})
    return result


def inspect_join_fanout(sql, *, execute_probe, cache):
    """At most one callback execution per SQL in an input-context-local cache.

    Callback owns read-only execution, physical bindings and a 2s deadline. It
    returns {'data': [count-dicts]}. Errors are cached as unverified, never as
    incorrect tasks or permission to rewrite SQL. Clear the cache if inputs change.
    """
    plan = join_fanout_plan(sql)
    common = {'model_calls': 0, 'data_modified': False, 'business_correctness_certified': False, 'scope': SCOPE}
    if plan['status'] != 'planned':
        return {**common, 'status': 'unsupported', 'reason': plan['reason'], 'edges': [],
                'warnings': [], 'additional_data_queries': 0}
    key = ('join_fanout', sql)
    queried = key not in cache
    if queried:
        try:
            edges = _observations(plan, execute_probe(plan['probe_sql']))
            cache[key] = {'status': 'observed', 'probe_status': 'checked', 'edges': edges}
        except Exception as exc:
            cache[key] = {'status': 'unverified', 'probe_status': 'unverified', 'reason': type(exc).__name__, 'edges': []}
    result = deepcopy(cache[key])
    warnings = [f"Edge {edge['edge_index']} ({edge['join_type']} JOIN {edge['right_alias']}) has "
        f"{edge['counts']['multiplied_left_rows']} of {edge['counts']['left_rows']} left-prefix rows "
        f"matching multiple right rows (maximum {edge['counts']['max_right_matches']}). "
        'This may be legitimate one-to-many multiplicity; verify the requested relationship and grain, '
        'not an automatic DISTINCT, filter or aggregation.'
        for edge in result['edges'] if edge['counts']['multiplied_left_rows']]
    return {**common, **result, 'warnings': warnings, 'unchecked_join_count': plan['unchecked_join_count'],
            'additional_data_queries': int(queried)}
