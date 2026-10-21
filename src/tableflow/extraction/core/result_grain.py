"""Optional stable-identity tie policy, without changing predicates or values."""

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

from .evidence_quality import name_tokens
from .role_bridge import _equality
from .semantic_guard import singular_extremum_requested


def _joined_identity_keys(tree, alias, sources, tables, frames):
    """Infer a tie key from the existing complete FK, never invent a join."""
    if len(set(sources.values())) != len(sources):
        return []
    target = sources[alias]
    aliases = {table: name for name, table in sources.items()}
    candidates = set()

    def signature(node):
        value = node.copy()
        for identifier in value.find_all(exp.Identifier):
            identifier.set('quoted', False)
        return value.sql(dialect='duckdb', normalize=True)

    for join in tree.args.get('joins') or []:
        if join.args.get('side') or join.args.get('kind') not in {None, '', 'INNER'}:
            continue
        on = join.args.get('on')
        if on is None or on.find(exp.Or) or on.find(exp.Not):
            continue
        for equality in on.find_all(exp.EQ):
            left, right = list(equality.this.find_all(exp.Column)), list(equality.expression.find_all(exp.Column))
            if len(left) != 1 or len(right) != 1:
                continue
            parent, child = (left[0], right[0]) if left[0].table == alias else (right[0], left[0])
            child_table = sources.get(child.table)
            if (parent.table != alias or child.table == alias or child_table not in frames
                    or parent.name not in frames[target].columns or child.name not in frames[child_table].columns
                    or len(frames[child_table]) != tables.get(child_table, {}).get('rows')
                    or not 1 < len(frames[child_table]) <= 128):
                continue
            values = frames[target][parent.name]
            if values.isna().any() or not values.is_unique:
                continue
            evidence = _equality(target, parent.name, child_table, child.name, frames, aliases)
            if evidence is None or evidence[1]['right'] != 1:
                continue
            expected = evidence[0]
            # Only the measured raw/lossless key comparison is supported.
            # Arithmetic, lossy casts and arbitrary functions cannot prove identity.
            pair = (signature(equality.this), signature(equality.expression))
            verified = (signature(expected.this), signature(expected.expression))
            if pair == verified or pair == verified[::-1]:
                candidates.add(parent.name)
    return sorted(candidates)


def singular_identity_candidate(question: str, sql: str, schema: dict, frames: dict) -> dict:
    if (not singular_extremum_requested(question) or schema.get('semantic_context')
            or schema.get('sql_dialect', 'duckdb') != 'duckdb'):
        return {}
    try:
        tree = sqlglot.parse_one(sql, read='duckdb')
    except sqlglot.errors.ParseError:
        return {}
    if (not isinstance(tree, exp.Select) or any(tree.args.get(clause)
            for clause in ('group', 'having', 'qualify', 'limit', 'offset', 'distinct', 'with_'))):
        return {}
    if any(node.find_ancestor(exp.Select) is tree
           for kind in (exp.AggFunc, exp.Window) for node in tree.find_all(kind)):
        return {}
    # Never invent a ranking criterion when the generated query has none.
    where = tree.args.get('where')
    ranked_subquery = where is not None and any(
        select.args.get('order') and select.args.get('limit')
        and isinstance(select.args['limit'].expression, exp.Literal)
        and select.args['limit'].expression.this == '1'
        for select in where.find_all(exp.Select))
    if not tree.args.get('order') and not ranked_subquery and not (where is not None and any(
            where.find(kind) for kind in (exp.Min, exp.Max))):
        return {}
    scope = build_scope(tree)
    if scope is None:
        return {}
    tables = {table['name']: table for table in schema.get('tables') or []}
    sources = {alias: node.name for alias, node in scope.sources.items() if isinstance(node, exp.Table)}
    aliases = set()
    for projection in tree.expressions:
        column = projection.unalias()
        if not isinstance(column, exp.Column) or isinstance(column.this, exp.Star):
            return {}
        matches = [column.table] if column.table else [alias for alias, table in sources.items()
            if table in frames and column.name in frames[table].columns]
        if len(matches) != 1 or matches[0] not in sources:
            return {}
        aliases.add(matches[0])
    if len(aliases) != 1:
        return {}
    alias = next(iter(aliases))
    table = sources[alias]
    if table not in frames or table not in tables:
        return {}
    frame = frames[table]
    if len(frame) != tables[table].get('rows') or not 1 < len(frame) <= 128:
        return {}
    keys = []
    for column in frame.columns:
        tokens = name_tokens(str(column))
        identity = {'id', 'key', 'identifier'}
        if not tokens & identity or tokens - identity != name_tokens(table):
            continue
        values = frame[column]
        if not values.isna().any() and values.is_unique:
            keys.append(str(column))
    basis = 'named_unique_identity'
    if not keys:
        keys = _joined_identity_keys(tree, alias, sources, tables, frames)
        basis = 'existing_join_complete_unique_parent_key'
    if len(keys) != 1:
        return {}
    candidate = tree.copy()
    order = candidate.args.get('order')
    ordered = list(order.expressions) if order is not None else []
    identity = exp.column(keys[0], table=alias, quoted=True)
    if not any(node.this == identity for node in ordered):
        ordered.append(exp.Ordered(this=identity, desc=False, nulls_first=False))
    candidate.set('order', exp.Order(expressions=ordered))
    candidate.set('limit', exp.Limit(expression=exp.Literal.number(1)))
    return {'sql': candidate.sql(dialect='duckdb'), 'source_table': table, 'identity_column': keys[0],
            'identity_basis': basis,
            'policy': 'singular_extremum_lowest_identity',
            'scope': 'Preserve existing predicates and ranking; break unspecified ties by entity identity. '
                     'This convention need not match an underspecified reference tie choice.'}
