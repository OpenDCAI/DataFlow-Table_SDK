"""Observe cross-metric contribution loss without changing a query's population."""

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from .logical_inputs import _query, _stable_definition


def _conjuncts(node):
    return [*_conjuncts(node.this), *_conjuncts(node.expression)] if isinstance(node, exp.And) else [node]


def _identity(column):
    return column.table.casefold(), column.name.casefold()


def cross_metric_filter_plan(sql):
    """Produce at most one local count probe, never a proposed SQL repair.

    Supported: independent AVG(column) expressions over one simple source,
    optionally a transparent CTE/subquery with joins and direct projections.
    Ambiguous lineage, aggregate filters, recursive/complex upstream scopes and
    dynamic reads are not guessed. Complete-case filtering may be intentional.
    """
    try:
        tree, _ = _query(sql)
        _stable_definition(tree)
        if tree.args.get('with_') and tree.args['with_'].args.get('recursive'):
            return None
        scopes = list(traverse_scope(tree))
        for scope_index, scope in enumerate(scopes):
            parent = scope.expression
            if not isinstance(parent, exp.Select) or len(scope.selected_sources) != 1:
                continue
            alias, (_, source) = next(iter(scope.selected_sources.items()))
            averages = [node for node in parent.find_all(exp.Avg)
                        if node.find_ancestor(exp.Select) is parent]
            if not 2 <= len(averages) <= 4 or any(not isinstance(node.this, exp.Column) for node in averages):
                continue
            if any(node.find_ancestor(exp.Filter) is not None for node in averages):
                continue
            if any(node.this.table and node.this.table.casefold() != alias.casefold() for node in averages):
                continue
            upstream = source.expression if isinstance(source, Scope) else parent
            if not isinstance(upstream, exp.Select):
                continue
            if isinstance(source, Scope) and (source.outer_columns or any(upstream.args.get(key) for key in
                    ('group', 'having', 'limit', 'offset', 'qualify', 'distinct'))
                    or any(node.find_ancestor(exp.Select) is upstream for node in upstream.find_all(exp.AggFunc))):
                continue
            where = upstream.args.get('where')
            if where is None:
                continue
            metric_columns, names = [], []
            for average in averages:
                name = average.this.name
                if isinstance(source, Scope):
                    projections = [node.unalias() for node in upstream.selects
                                   if node.alias_or_name.casefold() == name.casefold()]
                    if len(projections) != 1 or not isinstance(projections[0], exp.Column):
                        break
                    metric_columns.append(projections[0])
                else:
                    metric_columns.append(average.this)
                names.append(name)
            if len(metric_columns) != len(averages) or len({_identity(c) for c in metric_columns}) < 2:
                continue
            terms = _conjuncts(where.this)
            filters = [node for node in terms if isinstance(node, exp.Not) and isinstance(node.this, exp.Is)
                       and isinstance(node.this.expression, exp.Null) and isinstance(node.this.this, exp.Column)
                       and _identity(node.this.this) in {_identity(c) for c in metric_columns}]
            if not filters:
                continue
            retained = [node.copy() for node in terms if node not in filters]
            base = upstream.copy()
            base.set('with_', None)
            for key in ('group', 'having', 'order', 'limit', 'offset', 'qualify', 'distinct'):
                base.set(key, None)
            base.set('expressions', [exp.alias_(column.copy(), 'metric_' + str(index), quoted=True)
                                     for index, column in enumerate(metric_columns)])
            base.set('where', exp.Where(this=exp.and_(*retained)) if retained else None)
            filtered = {_identity(node.this.this) for node in filters}
            active = ['p."metric_' + str(index) + '" IS NOT NULL' for index, column in enumerate(metric_columns)
                      if _identity(column) in filtered]
            fields = [f'COALESCE(SUM(CASE WHEN p."metric_{index}" IS NOT NULL AND NOT ('
                      + ' AND '.join(active) + f') THEN 1 ELSE 0 END),0) AS "lost_{index}"'
                      for index in range(len(metric_columns))]
            probe = sqlglot.parse_one('SELECT ' + ', '.join(fields) + ' FROM (' + base.sql(dialect='duckdb') + ') AS p',
                                     read='duckdb')
            if tree.args.get('with_'):
                probe.set('with_', tree.args['with_'].copy())
            # Revalidate the probe against the same local readonly query boundary.
            _query(probe.sql(dialect='duckdb'))
            return {'probe_sql': probe.sql(dialect='duckdb'), 'metric_names': names,
                    'filtered_metric_names': [name for name, column in zip(names, metric_columns) if _identity(column) in filtered],
                    'aggregate_scope_index': scope_index,
                    'upstream_scope_index': scopes.index(source) if isinstance(source, Scope) else scope_index,
                    'removed_predicates': [node.sql(dialect='duckdb') for node in filters],
                    'post_aggregate_inputs': [node.this.sql(dialect='duckdb') for node, column in zip(averages, metric_columns)
                                              if _identity(column) in filtered],
                    'aggregate_inputs': {name: node.this.sql(dialect='duckdb') for name, node in zip(names, averages)},
                    'scope': 'Pre-aggregation contributing rows excluded by shared NULL filters. '
                             'This is not an expected result count or proof of incorrect business logic.'}
    except (ValueError, TypeError, sqlglot.errors.SqlglotError):
        return None
    return None


def independent_average_candidate(sql, *, decision, evidence_quote='', documentation='', require_non_null_metrics=()):
    """Optional rewrite after a caller-owned, evidenced semantic decision.

    This does not decide intent, call a model or execute SQL. Independent AVG
    retains groups with missing metrics. HAVING is added only for explicit
    caller non-null requirements, never inferred from an existing bad WHERE.
    Shared CTEs are refused because changing another consumer is out of scope.
    """
    kept = {'status': 'kept', 'sql': sql, 'model_calls': 0, 'data_modified': False}
    if decision != 'independent':
        return {**kept, 'reason': 'complete_case_or_uncertain'}
    if (not isinstance(evidence_quote, str) or not 12 <= len(evidence_quote.strip()) <= 600
            or evidence_quote.strip() not in documentation):
        return {**kept, 'reason': 'unsupported_requirement_quote'}
    plan = cross_metric_filter_plan(sql)
    if plan is None:
        return {**kept, 'reason': 'unsupported_scope'}
    if (not isinstance(require_non_null_metrics, (list, tuple))
            or any(name not in plan['aggregate_inputs'] for name in require_non_null_metrics)):
        raise ValueError('Non-null aggregate requirements must be explicit observed metric names.')
    tree, _ = _query(sql)
    scopes = list(traverse_scope(tree))
    parent_scope = scopes[plan['aggregate_scope_index']]
    upstream_scope = scopes[plan['upstream_scope_index']]
    if parent_scope is not upstream_scope:
        consumers = sum(source is upstream_scope for scope in scopes
                        for _, source in scope.selected_sources.values())
        if consumers != 1:
            return {**kept, 'reason': 'shared_upstream_scope'}
    upstream, parent = upstream_scope.expression, parent_scope.expression
    removed = set(plan['removed_predicates'])
    retained = [node.copy() for node in _conjuncts(upstream.args['where'].this)
                if node.sql(dialect='duckdb') not in removed]
    upstream.set('where', exp.Where(this=exp.and_(*retained)) if retained else None)
    conditions = [exp.GT(this=exp.Count(this=sqlglot.parse_one(plan['aggregate_inputs'][name], read='duckdb')),
                         expression=exp.Literal.number(0)) for name in dict.fromkeys(require_non_null_metrics)]
    if conditions:
        if parent.args.get('having'):
            conditions.insert(0, parent.args['having'].this.copy())
        parent.set('having', exp.Having(this=exp.and_(*conditions)))
    candidate = tree.sql(dialect='duckdb')
    _query(candidate)
    return {'status': 'candidate', 'reason': 'explicit_independent_average_population', 'sql': candidate,
            'evidence_quote': evidence_quote.strip(), 'removed_pre_aggregate_predicates': plan['removed_predicates'],
            'explicit_non_null_aggregate_requirements': list(require_non_null_metrics),
            'model_calls': 0, 'data_modified': False,
            'scope': 'Candidate only; execution, explicit output requirements and semantic intent still need validation.'}


def inspect_aggregate_population(sql, *, execute_probe, cache):
    """Caller owns immutable input identity and the probe's execution deadline.

    Cache is task/input-context local. At most one count query per SQL. Query
    failure is unverified, never a failed task. No data or SQL is rewritten.
    """
    plan = cross_metric_filter_plan(sql)
    if plan is None:
        return {}
    key = ('aggregate_population', sql)
    if key not in cache:
        try:
            values = execute_probe(plan['probe_sql'])['data'][0]
            lost = [values['lost_' + str(index)] for index in range(len(plan['metric_names']))]
            if any(type(count) is not int or count < 0 for count in lost):
                raise ValueError('Unverified count response.')
            cache[key] = {'probe_status': 'checked', 'lost_non_null_contributions': dict(zip(plan['metric_names'], lost))}
        except Exception as exc:
            cache[key] = {'probe_status': 'unverified', 'reason': type(exc).__name__}
    result = {**cache[key], 'filtered_metric_names': plan['filtered_metric_names'], 'model_calls': 0,
              'data_modified': False, 'scope': plan['scope'], 'warnings': []}
    losses = {name: count for name, count in result.get('lost_non_null_contributions', {}).items() if count > 0}
    if losses:
        result['warnings'] = ['Shared pre-aggregation NULL filters discard valid non-NULL contributions for '
            'separate averages: ' + ', '.join(name + '=' + str(count) for name, count in losses.items())
            + '. Verify whether a complete-case population was requested. Independent averages normally ignore '
              'their own NULLs; output non-NULL requirements belong after aggregation. Do not change a requested population blindly.']
    return result
