"""Specific, observable review triggers; no reference answers or automatic SQL edits."""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .column_alignment import OPAQUE_COLUMN, _number
from .evidence_quality import name_tokens
from .population_contract import diagnose_output_roles, diagnose_population
from .query_contract import query_requirements


EXTREMUM = r'youngest|oldest|cheapest|costliest|highest|lowest|largest|smallest|earliest|latest'


def singular_extremum_requested(question: str) -> bool:
    text = re.sub(r'''"[^"]*"|'[^']*'|`[^`]*`''', '', question.lower())
    direct = re.search(r'\bthe\s+(?:' + EXTREMUM + r')\s+([a-z]+)\b', text)
    singular = (direct and not direct.group(1).endswith('s')) or re.search(
        r'\bthe\s+[a-z -]+\s+(?:who|that|which)\b.*\b(?:' + EXTREMUM + r')\b', text)
    return bool(singular and not re.search(r'\b(?:all|every|each|ties|tied|per|not|except|excluding)\b', text))


def diagnose_semantic_guard(question: str, schema: dict, sql: str, row_count: int,
                            frames: dict | None = None) -> list[dict]:
    try:
        tree = sqlglot.parse_one(sql, read=schema.get('sql_dialect') or 'duckdb')
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Select):
        return []
    scope = next((item for item in traverse_scope(tree) if item.expression is tree), None)
    if scope is None:
        return []
    tables = {table['name']: table for table in schema.get('tables') or []}
    findings = list(diagnose_output_roles(schema, sql))
    joined_columns = {(column.table, column.name) for join in tree.args.get('joins') or []
                      if join.args.get('on') is not None for column in join.args['on'].find_all(exp.Column)}
    for projection in tree.expressions:
        source = projection.unalias()
        if not isinstance(source, exp.Column) or not OPAQUE_COLUMN.fullmatch(source.name):
            continue
        resolved = scope.sources.get(source.table)
        if not source.table and len(scope.sources) == 1:
            resolved = next(iter(scope.sources.values()))
        if not isinstance(resolved, exp.Table):
            continue
        desired = name_tokens(projection.alias_or_name)
        if not desired or desired <= {'value', 'result', 'id', 'key', 'number', 'count'}:
            continue
        frame = (frames or {}).get(resolved.name)
        if (desired & {'name', 'title', 'detail', 'description', 'address'}
                and (source.table or resolved.alias_or_name, source.name) in joined_columns
                and frame is not None and source.name in frame.columns
                and len(frame) == tables.get(resolved.name, {}).get('rows') and 3 <= len(frame) <= 128):
            values = frame[source.name]
            if not values.isna().any() and values.is_unique and all(_number(value) is not None for value in values):
                findings.append({'kind': 'identifier_as_descriptive_property',
                    'output_alias': projection.alias_or_name, 'source_table': resolved.name,
                    'used_column': source.name,
                    'observations': {'used_in_join_equality': True, 'complete_unique_numeric_key': True,
                                     'rows': len(frame)},
                    'issue': 'A descriptive property is projected from a fully observed unique '
                             'numeric/encoded-numeric key already used in a JOIN. Verify the requested '
                             'property against other same-entity attributes, not the identifier. '
                             'Change only the projection when supported; do not invent NULL or modify the relationship.'})
        alternatives = []
        for table, detail in tables.items():
            for column in detail.get('columns') or []:
                label = (column.get('alignment_label_hypothesis') or {}).get('candidate_label') or column['name']
                if (table, column['name']) == (resolved.name, source.name) or name_tokens(label) != desired:
                    continue
                alternatives.append({'table': table, 'column': column['name'],
                    'sample_values': list(column.get('sample_values') or [])[:2]})
        if alternatives:
            findings.append({'kind': 'competing_output_binding', 'output_alias': projection.alias_or_name,
                'source_table': resolved.name, 'used_column': source.name, 'alternatives': alternatives[:3],
                'issue': 'An anonymous output binding has an explicitly named or record-aligned alternative. '
                         'Verify the entity relationship and property; a plausible value is not proof. '
                         'Do not add an unrelated source just for its readable column name.'})
    population = diagnose_population(question, schema, sql)
    if tree.find(exp.Like) or tree.find(exp.ILike):
        selected = {node.name for node in tree.find_all(exp.Table)}
        words = name_tokens(question)
        if not population:
            missing = [name for name in tables if len(name_tokens(name)) >= 2
                       and name_tokens(name) <= words and name not in selected]
            if missing:
                population = [{'candidate_entity_sources': missing, 'issue':
                    'The question names an entity relation absent from the query.'}]
        findings.extend({**finding, 'kind': 'membership_keyword_proxy',
            'issue': finding['issue'] + ' A substring match is not evidence of entity membership.'}
            for finding in population)
    requirements = query_requirements(question)
    simple = not tree.args.get('group') and not any(
        node.find_ancestor(exp.Select) is tree
        for kind in (exp.AggFunc, exp.Window) for node in tree.find_all(kind))
    if row_count > 0 and tree.args.get('distinct') and not requirements['explicit_distinct'] and simple:
        findings.append({'kind': 'unrequested_duplicate_removal',
            'issue': 'DISTINCT removes row multiplicity although uniqueness was not requested. '
                     'Check the requested entity grain; preserve rows unless there is evidence that '
                     'a unique-entity result, rather than source records, was requested.'})
    cap = tree.args.get('limit')
    one_row = (isinstance(cap, exp.Limit) and isinstance(cap.expression, exp.Literal)
               and not cap.expression.is_string and cap.expression.this == '1'
               and not (cap.args.get('limit_options') and cap.args['limit_options'].args.get('percent')))
    if (row_count > 1 and singular_extremum_requested(question) and simple and not one_row
            and not tree.args.get('qualify')):
        findings.append({'kind': 'singular_extremum_multiple_rows', 'observed_rows': row_count,
            'issue': 'A singular extremum request returned multiple rows. Distinguish selecting '
                     'one input entity from limiting the final joined result. Verify ties and '
                     'the requested entity grain; use a stable key if one entity is intended.'})
    return findings[:6]


def review_scope_violations(original_sql: str, proposed_sql: str, diagnostics: list[dict]) -> list[str]:
    """A field correction cannot silently change filters, ranking or multiplicity."""
    try:
        before = sqlglot.parse_one(original_sql, read='duckdb')
        after = sqlglot.parse_one(proposed_sql, read='duckdb')
    except sqlglot.errors.ParseError:
        return ['unparseable_review']
    if not isinstance(before, exp.Select) or not isinstance(after, exp.Select):
        return ['unsupported_review_scope']
    kinds = {finding['kind'] for finding in diagnostics}
    allowed = set()
    if 'unrequested_duplicate_removal' in kinds:
        allowed.add('distinct')
    if 'singular_extremum_multiple_rows' in kinds:
        allowed.update({'order', 'limit'})
    if 'membership_keyword_proxy' in kinds:
        allowed.add('where')
    grain_only = kinds <= {'unrequested_duplicate_removal', 'singular_extremum_multiple_rows'}
    errors = []
    clauses = ['where', 'group', 'having', 'qualify', 'order', 'limit', 'offset', 'distinct', 'with_']
    if grain_only:
        clauses.extend(['expressions', 'from_', 'joins'])
    elif kinds <= {'identifier_as_descriptive_property'}:
        clauses.extend(['from_', 'joins'])
    for clause in clauses:
        def value(tree):
            node = tree.args.get(clause)
            if isinstance(node, list):
                return [item.sql(normalize=True) for item in node]
            return node.sql(normalize=True) if isinstance(node, exp.Expression) else str(node)
        if clause not in allowed and value(before) != value(after):
            errors.append('unrelated_' + clause + '_change')
    if any(isinstance(selection.unalias(), exp.Null) for selection in after.expressions):
        errors.append('fabricated_null_projection')
    return errors
