"""Conservative diagnostics for an explicitly requested entity population."""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .evidence_quality import name_tokens


def diagnose_population(question: str, schema: dict, sql: str) -> list[dict]:
    text = re.sub(r'''"[^"]*"|(?<!\w)'[^']*'(?!\w)|`[^`]*`''', '', question)
    match = re.search(r'\b(?:names?|identifiers?|details|information)\s+(?:of|for)\s+'
                      r'(?:(?:the|all)\s+)*([A-Za-z][\w-]*)', text, re.I)
    if not match:
        return []
    entity = name_tokens(match.group(1))
    providers = set()
    for table in schema.get('tables') or []:
        if entity <= name_tokens(table['name']) or any(
                entity <= name_tokens(column['name']) for column in table.get('columns') or []):
            providers.add(table['name'])
    named_providers = set(providers)
    providers.update(table['name'] for table in schema.get('tables') or [] if any(
        (column.get('alignment_label_hypothesis') or {}).get('label_source_table') in named_providers
        and int((column.get('alignment_label_hypothesis') or {}).get('aligned_records') or 0) >= 3
        for column in table.get('columns') or []))
    if not providers:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=schema.get('sql_dialect') or 'duckdb')
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Query):
        return []
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    selected = {table.name.lower() for table in tree.find_all(exp.Table) if table.name.lower() not in ctes}
    if not selected or selected & {name.lower() for name in providers}:
        return []
    return [{'kind': 'unverified_requested_population', 'requested_entity': match.group(1),
             'candidate_entity_sources': sorted(providers), 'selected_tables': sorted(selected),
             'issue': 'The query selects a broader population without accessing any observed source '
                      'whose schema names the requested entity. Verify membership rather than '
                      'assuming every row with a name belongs to the requested population.',
             'scope': 'A lexical discrepancy, not a verified foreign key or a replacement SQL plan.'}]


def _relationship_pairs(tree):
    scopes = list(traverse_scope(tree))
    by_expression = {id(scope.expression): scope for scope in scopes}

    def physical(column, scope):
        source = scope.sources.get(column.table) if column.table else None
        if source is None and not column.table:
            bases = [value for value in scope.sources.values() if isinstance(value, exp.Table)]
            if len(bases) == 1:
                source = bases[0]
        return source.name if isinstance(source, exp.Table) else None

    for scope in scopes:
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        for equality in select.find_all(exp.EQ):
            if equality.find_ancestor(exp.Select) is not select:
                continue
            left, right = list(equality.this.find_all(exp.Column)), list(equality.expression.find_all(exp.Column))
            if len(left) == len(right) == 1:
                yield left[0], physical(left[0], scope), right[0], physical(right[0], scope)
        for predicate in select.find_all(exp.In):
            if predicate.find_ancestor(exp.Select) is not select:
                continue
            subquery = predicate.args.get('query')
            inner = subquery.this if isinstance(subquery, exp.Subquery) else None
            inner_scope = by_expression.get(id(inner))
            if not isinstance(inner, exp.Select) or inner_scope is None or len(inner.expressions) != 1:
                continue
            left, right = list(predicate.this.find_all(exp.Column)), list(inner.expressions[0].find_all(exp.Column))
            if len(left) == len(right) == 1:
                yield left[0], physical(left[0], scope), right[0], physical(right[0], inner_scope)


def diagnose_relationship_roles(schema: dict, sql: str) -> list[dict]:
    try:
        tree = sqlglot.parse_one(sql, read=schema.get('sql_dialect') or 'duckdb')
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Query):
        return []
    tables = {table['name']: table for table in schema.get('tables') or []}
    findings, seen = [], set()
    for left, ltable, right, rtable in _relationship_pairs(tree):
            for column, source, other, target in ((left, ltable, right, rtable), (right, rtable, left, ltable)):
                if source not in tables or not target or source == target:
                    continue
                physical = next((item for item in tables[source].get('columns') or []
                                 if item['name'] == column.name), {})
                correspondence = physical.get('alignment_label_hypothesis') or {}
                if (correspondence.get('label_source_table') == target
                        and name_tokens(correspondence.get('candidate_label', '')) != name_tokens(other.name)):
                    for candidate in tables[source].get('columns') or []:
                        alternative = candidate.get('alignment_label_hypothesis') or {}
                        if (alternative.get('label_source_table') == target
                                and name_tokens(alternative.get('candidate_label', '')) == name_tokens(other.name)):
                            key = ('record_alignment', source, column.name, target, candidate['name'])
                            if key not in seen:
                                seen.add(key)
                                findings.append({'kind': 'record_aligned_column_role_conflict',
                                    'source_table': source, 'used_column': column.name, 'related_table': target,
                                    'related_column': other.name, 'candidate_column': candidate['name'],
                                    'observed_role': correspondence.get('candidate_label'),
                                    'alignment_evidence': alternative,
                                    'issue': 'The equality pairs a field with a different record-aligned role '
                                             'in a copy. Another physical column corresponds to the exact '
                                             'named field on the same aligned records. Verify that role pair '
                                             'instead of accepting coincidental overlap between counters.',
                                    'scope': 'A corroborated column correspondence, not an automatic SQL rewrite.'})
                current = name_tokens(column.name)
                identity = {'id', 'key', 'identifier'}
                entity = current - identity
                target_words = name_tokens(target)
                other_column = next((col for col in tables.get(target, {}).get('columns', []) if col['name'] == other.name), {})
                expected_label = (other_column.get('alignment_label_hypothesis') or {}).get('candidate_label')
                if not current & identity or not entity or entity & target_words:
                    continue
                parent_label = expected_label or other.name
                parent_words = name_tokens(parent_label)
                if (entity <= name_tokens(source) and parent_words & identity
                        and parent_words - identity and not entity & (parent_words - identity)):
                    opaque = [item['name'] for item in tables[source].get('columns') or []
                              if re.fullmatch(r'(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+|extra[_-]?\d+)',
                                              item['name'], re.I)]
                    if opaque:
                        findings.append({'kind': 'named_parent_key_role_conflict',
                            'source_table': source, 'used_column': column.name,
                            'related_table': target, 'related_column': other.name,
                            'parent_label': parent_label, 'candidate_columns': opaque[:32],
                            'issue': 'The child own-record ID is joined to a different entity key. '
                                     'Check whether a repeated child reference, rather than its own ID, '
                                     'has complete inclusion into the unique parent domain.',
                            'scope': 'No replacement without independently supported parent identity, '
                                     'complete samples, and an unambiguous many-to-one reference.'})
                for candidate in tables[source].get('columns') or []:
                    alignment = candidate.get('alignment_label_hypothesis') or {}
                    label_name = alignment.get('candidate_label') or candidate['name']
                    label = name_tokens(label_name)
                    matches_other_role = bool(expected_label and label == name_tokens(expected_label)
                                              and current != label)
                    matches_target = bool((label - identity) & target_words)
                    if candidate['name'] == column.name or not label & identity or not (matches_other_role or matches_target):
                        continue
                    key = (source, column.name, target, candidate['name'])
                    if key in seen:
                        continue
                    seen.add(key)
                    aligned_alternatives = []
                    for other_table, detail in tables.items():
                        for other_candidate in detail.get('columns') or []:
                            hypothesis = other_candidate.get('alignment_label_hypothesis') or {}
                            if (other_table != source and hypothesis.get('label_source_table') == source
                                    and name_tokens(hypothesis.get('candidate_label', '')) == label):
                                aligned_alternatives.append({'table': other_table, 'column': other_candidate['name'],
                                    'comparison': hypothesis.get('comparison'),
                                    'record_anchor': hypothesis.get('record_anchor'),
                                    'aligned_records': hypothesis.get('aligned_records')})
                    findings.append({'kind': 'competing_relationship_key_role', 'source_table': source,
                        'used_column': column.name, 'related_table': target, 'candidate_column': candidate['name'],
                        'alignment_evidence': alignment or {'other_column_label_hypothesis': expected_label,
                                                           'candidate_physical_name': candidate['name']},
                        'aligned_source_alternatives': aligned_alternatives[:3],
                        'issue': 'The chosen named ID describes a different entity. Another physical column '
                                 'names, or has a record-aligned label for, the related entity ID. Compare these roles '
                                 'instead of accepting coincidental numeric overlap. If the named copy has '
                                 'incompatible keys, compare the record-aligned alternatives rather than '
                                 'forcing a JOIN to that copy or inventing an arithmetic offset.',
                        'scope': 'A targeted hypothesis to verify; not an automatic key substitution.'})
    return findings[:4]


def diagnose_output_roles(schema: dict, sql: str) -> list[dict]:
    try:
        tree = sqlglot.parse_one(sql, read=schema.get('sql_dialect') or 'duckdb')
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Select):
        return []
    scopes = list(traverse_scope(tree))
    scope = next((item for item in scopes if item.expression is tree), None)
    if scope is None:
        return []
    tables = {table['name']: table for table in schema.get('tables') or []}
    findings = []
    for projection in tree.expressions:
        alias = projection.alias_or_name
        words = name_tokens(alias)
        if not words & {'name', 'title', 'label', 'detail', 'description', 'address', 'code', 'hour'}:
            continue
        source = projection.this if isinstance(projection, exp.Alias) else projection
        if not isinstance(source, exp.Column) or not re.fullmatch(
                r'(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+|extra[_-]?\d+)', source.name, re.I):
            continue
        table = scope.sources.get(source.table) if source.table else None
        if not source.table and len(scope.sources) == 1:
            table = next(iter(scope.sources.values()))
        if not isinstance(table, exp.Table) or table.name not in tables:
            continue
        columns = tables[table.name].get('columns') or []
        physical = next((column for column in columns if column['name'] == source.name), {})
        if not re.search(r'int|float|decimal|double', str(physical.get('dtype')), re.I):
            continue
        alternatives = [column['name'] for column in columns if column['name'] != source.name
                        and re.search(r'str|object|text', str(column.get('dtype')), re.I)
                        and column.get('sample_values')]
        if alternatives:
            findings.append({'kind': 'unverified_descriptive_output_binding', 'output_alias': alias,
                'source_table': table.name, 'used_column': source.name, 'textual_candidates': alternatives[:4],
                'issue': 'A descriptive output is bound to an anonymous numeric column while the same '
                         'source exposes textual attributes. Check samples and the requested property '
                         'before treating a counter or noise measure as the answer.',
                'scope': 'A targeted ambiguity check, not a type rule. Codes may legitimately be numeric; '
                         'keep the query when supported. Do not manufacture NULL or invent field meanings.'})
    return findings[:3]


def diagnose_unsupported_key_shifts(schema: dict, sql: str, *, has_format_alternative: bool,
                                   question: str = '') -> list[dict]:
    if not has_format_alternative or schema.get('semantic_context') or re.search(
            r'\b(?:offset|shift|subtract|add)\b', question, re.I):
        return []
    try:
        tree = sqlglot.parse_one(sql, read=schema.get('sql_dialect') or 'duckdb')
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Query):
        return []
    transformations = []
    for join in tree.find_all(exp.Join):
        on = join.args.get('on')
        if on is None:
            continue
        for node in on.walk():
            if not isinstance(node, (exp.Add, exp.Sub)):
                continue
            columns, numbers = list(node.find_all(exp.Column)), list(node.find_all(exp.Literal))
            key_like = len(columns) == 1 and (bool(name_tokens(columns[0].name) & {'id', 'key', 'identifier'})
                                             or bool(re.fullmatch(r'k\d+', columns[0].name, re.I)))
            if not key_like or len(numbers) != 1 or numbers[0].is_string:
                continue
            try:
                nonzero = float(numbers[0].this) != 0
            except ValueError:
                continue
            if nonzero:
                transformations.append(node.sql())
    if not transformations:
        return []
    return [{'kind': 'undocumented_identifier_shift', 'expressions': list(dict.fromkeys(transformations))[:4],
             'issue': 'The JOIN fits numeric shifts to identifier columns without user documentation, '
                      'although this input has an observed format-compatible relationship. Verify the '
                      'relationship observations and source identity before relying on arithmetic alignment.',
             'scope': 'A targeted review trigger, not an automatic rewrite or a ban on documented transformations.'}]
