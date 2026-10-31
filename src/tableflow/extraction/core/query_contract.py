"""Public-question requirements; only unambiguous omissions block execution."""

from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp


SQL_GENERATION_GUIDANCE = (
    'Preserve row multiplicity unless the user explicitly requests distinct, '
    'unique, or different values. Do not add DISTINCT to hide an uncertain JOIN. '
    'Choose JOIN keys using schema and measured value evidence, not name similarity alone. '
    'Treat totals already present in a column as stored values unless aggregation is requested. '
    'For ranked or recent records, preserve the requested entity grain and exact row limit. '
    'When values require cleaning, verify the column and expression against the exposed samples.'
    ' For a singular superlative request, select one matching entity using a stable available '
    'key to break ties. Preserve tied entities when the question requests all, plural or tied entities.'
    ' Check whether a superlative ranks all source entities or only participants in the requested '
    'relationship; a subquery must preserve that population.'
)


def sql_fingerprint(sql: str, dialect: str = 'duckdb') -> str:
    try:
        return sqlglot.parse_one(sql, read=dialect).sql(normalize=True, comments=False)
    except sqlglot.errors.ParseError:
        return sql.strip()


def query_requirements(question: str) -> dict[str, Any]:
    text = str(question or '')
    # Quoted literals, time windows and string slices are not result row caps.
    text = re.sub(r'''"[^"]*"|(?<!\w)'[^']*'(?!\w)|`[^`]*`''', '', text)
    limit = re.search(
        r'\b(?:top|first|last)\s+(\d+)\b'
        r'(?!\s*(?:%|percent\b|per\s+cent\b|years?\b|months?\b|weeks?\b|days?\b|hours?\b|minutes?\b|seconds?\b|characters?\b|letters?\b|digits?\b|words?\b|bytes?\b|strings?\b|substrings?\b))',
        text, re.I,
    )
    limit = limit or re.search(r'前\s*(\d+)\s*(?:条|行|名)(?![A-Za-z0-9_])', text)
    # Counting a top-N subset does not request N output rows. Nor does
    # "at least the first N" prescribe an exact output cap.
    if limit and (re.search(r'\b(?:how many|count|number of)\b', text[:limit.start()], re.I)
                  or re.search(r'\bat least\s+(?:the\s+)?$', text[:limit.start()], re.I)):
        limit = None
    grouped = bool(re.search(r'\b(?:per|each|every)\b|每(?:个|组|类|位|种|一)', text, re.I))
    ordering = bool(re.search(
        r'\b(?:sort(?:ed)?|ascending|descending|alphabetically|alphabetical order|order\s+by)\b|升序|降序|排序',
        text, re.I,
    ))
    if re.search(r'\b(?:without sorting|do not sort|don\x27t sort|unsorted)\b|不(?:用|要|必)排序', text, re.I):
        ordering = False
    return {
        'explicit_limit': int(limit.group(1)) if limit else None,
        'limit_scope': 'per_group' if limit and grouped else 'result',
        'explicit_order': ordering,
        'explicit_distinct': bool(re.search(r'\b(?:distinct|unique|different)\b|去重|不重复|唯一', text, re.I)),
        'required_grain': 'derive from the user question; preserve duplicates unless uniqueness is requested',
    }


def _literal_integer(value: Any) -> int | None:
    if isinstance(value, exp.Literal) and not value.is_string:
        try:
            return int(value.this)
        except ValueError:
            pass
    return None


def explicit_operator_diagnostics(question: str, sql: str, *, dialect: str = 'duckdb') -> list[dict]:
    """Advisory evidence for a narrow, explicit text-matching requirement.

    Missing syntax is not proof of a wrong answer: a materialized source may
    already implement the operation. Only a model review can propose a change.
    """
    text = re.sub(r'''"[^"]*"|(?<!\w)'[^']*'(?!\w)|`[^`]*`''', '', str(question or ''))
    matches = list(re.finditer(r'\b(?:partial|substring)\s+(?:[a-z]+\s+){0,3}match(?:es|ing)?\b', text, re.I))
    requested = [m for m in matches if not re.search(
        r'\b(?:no|not|without|avoid)\s+(?:[a-z]+\s+){0,2}$', text[max(0, m.start() - 35):m.start()], re.I)]
    if not requested:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Query):
        return []
    match_nodes = tuple(getattr(exp, name) for name in (
        'Like', 'ILike', 'RegexpLike', 'StrPosition', 'Contains', 'StartsWith', 'EndsWith') if hasattr(exp, name))
    if any(isinstance(node, match_nodes) for node in tree.walk()):
        return []
    if any(node.name.lower() in {'contains', 'instr', 'strpos', 'regexp_matches'} for node in tree.find_all(exp.Anonymous)):
        return []
    phrase = requested[0].group(0)
    return [{'kind': 'explicit_partial_match_not_observed', 'public_requirement': phrase,
             'issue': 'The public question explicitly requests ' + phrase + ', but the query has no '
                      'observed substring/pattern predicate. Equality, including LOWER(a)=LOWER(b), '
                      'does not implement partial matching. Check whether a documented precomputed '
                      'source already supplies it; otherwise correct only that relationship. '
                      'Do not choose direction, wildcards, or case rules using a hidden answer.',
             'certainty': 'advisory_syntax_observation_not_semantic_proof'}]


def _ranked_cutoff(tree: exp.Query, limit: int, *, per_group: bool = False) -> bool:
    aliases = set()
    windows = []
    for window in tree.find_all(exp.Window):
        if isinstance(window.this, (exp.RowNumber, exp.Rank, exp.DenseRank)):
            if per_group and not window.args.get('partition_by'):
                continue
            windows.append(window)
            if isinstance(window.parent, exp.Alias):
                aliases.add(window.parent.alias)
    for clause in [*tree.find_all(exp.Where), *tree.find_all(exp.Qualify)]:
        for predicate in clause.walk():
            if isinstance(predicate, (exp.LTE, exp.LT, exp.EQ)):
                left = predicate.this
                rank = left in windows or (isinstance(left, exp.Column) and left.name in aliases)
                upper = _literal_integer(predicate.expression)
                expected = limit + 1 if isinstance(predicate, exp.LT) else limit
                if rank and upper == expected and (not isinstance(predicate, exp.EQ) or limit == 1):
                    return True
    return False


def inspect_query_contract(question: str, sql: str, *, dialect: str = 'duckdb') -> dict[str, Any]:
    requirements = query_requirements(question)
    report = {'requirements': requirements, 'blocking_violations': [], 'warnings': []}
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.ParseError:
        return report
    if not isinstance(tree, exp.Query):
        return report
    grouped_order = requirements['limit_scope'] == 'per_group' and any(
        window.args.get('order') for window in tree.find_all(exp.Window)
    )
    if requirements['explicit_order'] and not tree.args.get('order') and not grouped_order:
        scalar_aggregate = isinstance(tree, exp.Select) and not tree.args.get('group') and all(
            isinstance(selection.unalias(), exp.AggFunc) for selection in tree.selects
        )
        if scalar_aggregate:
            report['warnings'].append('The result is a scalar aggregate; verify whether requested ordering belongs inside its input subset.')
        else:
            report['blocking_violations'].append('Explicit ordering was requested but the final query has no ORDER BY.')
    limit = requirements['explicit_limit']
    cap = tree.args.get('limit')
    if limit is not None:
        if requirements['limit_scope'] == 'per_group':
            if not _ranked_cutoff(tree, limit, per_group=True):
                report['warnings'].append('A per-group top-N request needs a group-specific cutoff; a global LIMIT alone is insufficient.')
        elif cap is not None:
            count = _literal_integer(cap.args.get('count') if isinstance(cap, exp.Fetch) else cap.expression)
            options = cap.args.get('limit_options')
            if options and options.args.get('percent'):
                report['blocking_violations'].append('An explicit row-count request uses a percentage cutoff instead.')
            elif count is not None and count != limit:
                report['blocking_violations'].append(f'An explicit top/first/last {limit} request uses a row limit of {count}.')
        elif not _ranked_cutoff(tree, limit):
            if tree.find(exp.Subquery) or tree.find(exp.CTE):
                report['warnings'].append('Check the nested top-N cutoff; no verified final row cap was found.')
            else:
                report['blocking_violations'].append(f'An explicit top/first/last {limit} request has no LIMIT or ranked cutoff.')
    if tree.args.get('distinct') and not requirements['explicit_distinct']:
        report['warnings'].append('DISTINCT was not explicitly requested; verify that duplicate output rows are not meaningful.')
    return report
