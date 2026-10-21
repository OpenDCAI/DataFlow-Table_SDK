"""Conservative role repairs through fully observed, corroborated record copies."""

from __future__ import annotations

import pandas as pd
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

from .column_alignment import _comparison, _number
from .evidence_quality import _raw_key, join_sample_evidence, normalized_key_expression, sample_key_profile
from .evidence_quality import name_tokens


def _equality(left_table, left_column, right_table, right_column, frames, aliases):
    if left_column not in frames[left_table].columns or right_column not in frames[right_table].columns:
        return None
    left = frames[left_table][left_column]
    right = frames[right_table][right_column]
    if left.isna().any() or right.isna().any():
        return None
    lprofile, rprofile = sample_key_profile(left, 128), sample_key_profile(right, 128)
    evidence = join_sample_evidence(lprofile, rprofile, key_like=True)
    coverage = evidence['coverage']
    if not ((coverage['left_unique'] and coverage['right'] == 1)
            or (coverage['right_unique'] and coverage['left'] == 1)):
        return None
    if coverage['comparison'] == 'normalized_candidate':
        lhs = normalized_key_expression(aliases[left_table], left_column, lprofile)
        rhs = normalized_key_expression(aliases[right_table], right_column, rprofile)
        if not lhs or not rhs:
            return None
        condition = sqlglot.parse_one(lhs + ' = ' + rhs, dialect='duckdb')
    else:
        condition = exp.EQ(this=exp.column(left_column, table=aliases[left_table], quoted=True),
                           expression=exp.column(right_column, table=aliases[right_table], quoted=True))
    return condition, coverage


def _record_pairing(source, bridge, source_anchor, bridge_anchor, excluded_source, excluded_bridge):
    left, right = source[source_anchor], bridge[bridge_anchor]
    if len(left) < 3 or len(left) != len(right) or left.isna().any() or right.isna().any():
        return None
    left_keys, right_keys = list(map(_raw_key, left)), list(map(_raw_key, right))
    if len(set(left_keys)) != len(left) or set(left_keys) != set(right_keys):
        return None
    right_positions = {key: index for index, key in enumerate(right_keys)}
    positions = [right_positions[key] for key in left_keys]
    matches = []
    for scol in source.columns:
        if scol in {source_anchor, *excluded_source}:
            continue
        lvalues = source[scol].tolist()
        for bcol in bridge.columns:
            if bcol in {bridge_anchor, *excluded_bridge}:
                continue
            rvalues = bridge[bcol].iloc[positions].tolist()
            comparison = _comparison(lvalues, rvalues)
            if comparison in {'equal_on_aligned_records', 'constant_numeric_difference_on_aligned_records'}:
                matches.append((comparison != 'equal_on_aligned_records', str(scol), str(bcol), comparison))
    used_left, used_right, patterns, confirmed = set(), set(), set(), []
    for _, scol, bcol, comparison in sorted(matches):
        values = source[scol].tolist()
        numbers = [_number(value) for value in values]
        pattern = tuple(value - numbers[0] for value in numbers) if all(
            value is not None for value in numbers) else tuple(map(str, values))
        if scol in used_left or bcol in used_right or pattern in patterns:
            continue
        patterns.add(pattern)
        used_left.add(scol)
        used_right.add(bcol)
        confirmed.append({'source_column': scol, 'copy_column': bcol, 'comparison': comparison})
    if len(confirmed) < 2 or not any(row['comparison'] == 'equal_on_aligned_records' for row in confirmed):
        return None
    return {'aligned_records': len(left), 'corroborating_attributes': confirmed}


def role_bridge_candidates(schema: dict, frames: dict, sql: str, diagnostics: list[dict]) -> list[dict]:
    """Propose bounded read-only rewrites; callers still validate and execute them."""
    if schema.get('sql_dialect', 'duckdb') != 'duckdb' or schema.get('semantic_context'):
        return []
    try:
        tree = sqlglot.parse_one(sql, read='duckdb')
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Select):
        return []
    scope = build_scope(tree)
    if scope is None:
        return []
    alias_to_table = {alias: table.name for alias, table in scope.sources.items() if isinstance(table, exp.Table)}
    if len(set(alias_to_table.values())) != len(alias_to_table):
        return []
    aliases = {table: alias for alias, table in alias_to_table.items()}
    counts = {table['name']: table.get('rows') for table in schema.get('tables') or []}
    schemas = {table['name']: table for table in schema.get('tables') or []}

    def complete(names):
        return all(name in frames and len(frames[name]) == counts.get(name) and 0 < len(frames[name]) <= 128
                   for name in names)

    results, seen = [], set()
    joins = list(tree.args.get('joins') or [])
    if not joins and len(aliases) == 1 and not tree.find(exp.AggFunc):
        target = next(iter(aliases))
        for finding in diagnostics:
            if finding.get('kind') != 'unverified_requested_population' or not complete([target]):
                continue
            providers = set(finding.get('candidate_entity_sources') or [])
            target_words = name_tokens(target)
            for provider, table in schemas.items():
                if provider == target or not complete([provider]):
                    continue
                for column in table.get('columns') or []:
                    hypothesis = column.get('alignment_label_hypothesis') or {}
                    label = hypothesis.get('candidate_label') or column['name']
                    words = name_tokens(label)
                    if not words & {'id', 'identifier', 'key'} or not (words - {'id', 'identifier', 'key'}) & target_words:
                        continue
                    origin = hypothesis.get('label_source_table')
                    support = None
                    if hypothesis:
                        if origin not in providers or not complete([origin]):
                            continue
                        anchor = hypothesis.get('record_anchor') or {}
                        scol, bcol = anchor.get('other_column'), anchor.get('column')
                        if scol not in frames[origin].columns or bcol not in frames[provider].columns:
                            continue
                        support = _record_pairing(frames[origin], frames[provider], scol, bcol,
                            {label}, {column['name']})
                        if not support:
                            continue
                    elif provider not in providers:
                        continue
                    alias = '__membership'
                    while alias in alias_to_table:
                        alias += '_'
                    new_aliases = {**aliases, provider: alias}
                    for key in schemas[target].get('columns') or []:
                        tokens = name_tokens((key.get('alignment_label_hypothesis') or {}).get('candidate_label') or key['name'])
                        key_like = (bool(tokens & {'id', 'identifier', 'key'})
                                    or key['name'].lower().startswith('k') and key['name'][1:].isdigit())
                        values = frames[target][key['name']]
                        if not key_like or values.isna().any() or not values.is_unique:
                            continue
                        relationship = _equality(provider, column['name'], target, key['name'], frames, new_aliases)
                        if relationship is None:
                            continue
                        candidate = tree.copy()
                        candidate.set('joins', [exp.Join(this=exp.alias_(exp.to_table(provider, quoted=True),
                            alias, table=True), on=relationship[0], kind='SEMI')])
                        proposed = candidate.sql(dialect='duckdb')
                        if proposed not in seen:
                            seen.add(proposed)
                            results.append({'sql': proposed, 'kind': 'verified_membership_filter',
                                'bridge': {'table': provider, 'support': support},
                                'join_coverage': relationship[1], 'trigger': finding,
                                'tables': sorted([target, provider]), 'join_predicates': [relationship[0].sql(dialect='duckdb')]})
    for finding in diagnostics:
        proof_trigger = finding
        source, target = finding.get('source_table'), finding.get('related_table')
        if source not in aliases or target not in aliases or not complete([source, target]):
            continue
        for join_index, join in enumerate(joins):
            if not isinstance(join.this, exp.Table) or join.args.get('side') or join.args.get('kind') not in {None, '', 'INNER'}:
                continue
            on = join.args.get('on')
            if on is None:
                continue
            for eq_index, equality in enumerate(on.find_all(exp.EQ)):
                left = list(equality.this.find_all(exp.Column))
                right = list(equality.expression.find_all(exp.Column))
                if len(left) != 1 or len(right) != 1 or any(equality.find(kind) for kind in (exp.Add, exp.Sub, exp.Mul, exp.Div)):
                    continue
                pair = {alias_to_table.get(left[0].table): left[0], alias_to_table.get(right[0].table): right[0]}
                if (set(pair) != {source, target} or pair[source].name != finding.get('used_column')
                        or join.this.name not in {source, target}):
                    continue
                if finding.get('kind') == 'named_parent_key_role_conflict':
                    if pair[target].name != finding.get('related_column'):
                        continue
                    parent = next((row for row in schemas[target].get('columns') or []
                                   if row['name'] == pair[target].name), {})
                    hypothesis = parent.get('alignment_label_hypothesis') or {}
                    support = {'basis': 'physical_parent_label'}
                    if hypothesis:
                        origin = hypothesis.get('label_source_table')
                        label = hypothesis.get('candidate_label')
                        anchor = hypothesis.get('record_anchor') or {}
                        scol, bcol = anchor.get('other_column'), anchor.get('column')
                        if (origin not in frames or not complete([origin])
                                or scol not in frames[origin].columns or bcol not in frames[target].columns):
                            continue
                        support = _record_pairing(frames[origin], frames[target], scol, bcol,
                                                  {label}, {pair[target].name})
                        if not support:
                            continue
                    parent_values = frames[target][pair[target].name]
                    if parent_values.isna().any() or not parent_values.is_unique or len(parent_values) < 3:
                        continue
                    paths = []
                    for candidate_column in finding.get('candidate_columns') or []:
                        values = frames[source][candidate_column]
                        if candidate_column == finding['used_column'] or values.is_unique or values.isna().any():
                            continue
                        replacement = _equality(source, candidate_column, target, pair[target].name, frames, aliases)
                        if replacement and replacement[1]['left'] == 1:
                            paths.append((None, replacement, None))
                    proof_trigger = {**finding, 'parent_role_support': support}
                elif finding.get('kind') == 'record_aligned_column_role_conflict':
                    if pair[target].name != finding.get('related_column'):
                        continue
                    hypothesis = next((column.get('alignment_label_hypothesis') or {}
                        for column in schemas[source].get('columns') or []
                        if column['name'] == finding['candidate_column']), {})
                    if (hypothesis.get('label_source_table') != target
                            or hypothesis.get('candidate_label') != pair[target].name
                            or int(hypothesis.get('aligned_records') or 0) < 3):
                        continue
                    replacement = _equality(source, finding['candidate_column'], target, pair[target].name, frames, aliases)
                    paths = [(None, replacement, None)] if replacement else []
                elif finding.get('kind') == 'competing_relationship_key_role':
                    paths = []
                    # The queried copy may already contain the corroborated FK;
                    # do not require an additional copy merely to use that key.
                    column = next((row for row in schemas[source].get('columns') or []
                                   if row['name'] == finding['candidate_column']), {})
                    hypothesis = column.get('alignment_label_hypothesis') or {}
                    origin = hypothesis.get('label_source_table')
                    label = hypothesis.get('candidate_label')
                    anchor = hypothesis.get('record_anchor') or {}
                    scol, bcol = anchor.get('other_column'), anchor.get('column')
                    if (origin != source and origin in frames and complete([origin])
                            and label in frames[origin].columns
                            and scol in frames[origin].columns and bcol in frames[source].columns
                            and (name_tokens(label) - {'id', 'key', 'identifier'}) & name_tokens(target)):
                        supported = _record_pairing(frames[origin], frames[source], scol, bcol,
                            {label, finding['used_column']}, {finding['candidate_column'], finding['used_column']})
                        replacement = _equality(source, finding['candidate_column'], target,
                                                pair[target].name, frames, aliases) if supported else None
                        if replacement:
                            paths.append((None, replacement, None))
                    for alternative in finding.get('aligned_source_alternatives') or []:
                        bridge = alternative['table']
                        if bridge in aliases or not complete([bridge]):
                            continue
                        anchor = alternative.get('record_anchor') or {}
                        scol, bcol = anchor.get('other_column'), anchor.get('column')
                        if scol not in frames[source].columns or bcol not in frames[bridge].columns:
                            continue
                        supported = _record_pairing(frames[source], frames[bridge], scol, bcol,
                            {finding['used_column'], finding['candidate_column']}, {alternative['column']})
                        if not supported:
                            continue
                        bridge_alias = '__role_bridge'
                        while bridge_alias in alias_to_table:
                            bridge_alias += '_'
                        new_aliases = {**aliases, bridge: bridge_alias}
                        natural = _equality(source, scol, bridge, bcol, frames, new_aliases)
                        foreign = _equality(bridge, alternative['column'], target, pair[target].name, frames, new_aliases)
                        if natural and foreign:
                            paths.append(({'table': bridge, 'alias': bridge_alias, 'support': supported},
                                          foreign if join.this.name == target else natural,
                                          natural if join.this.name == target else foreign))
                else:
                    continue
                for bridge, replacement, prior in paths:
                    candidate = tree.copy()
                    copied = list(candidate.args['joins'])
                    old_on = copied[join_index].args['on']
                    old_eq = list(old_on.find_all(exp.EQ))[eq_index]
                    if old_eq is old_on:
                        copied[join_index].set('on', replacement[0])
                    else:
                        old_eq.replace(replacement[0])
                    if bridge:
                        copied.insert(join_index, exp.Join(this=exp.alias_(exp.to_table(bridge['table'], quoted=True),
                            bridge['alias'], table=True), on=prior[0], kind='INNER'))
                    candidate.set('joins', copied)
                    proposed = candidate.sql(dialect='duckdb')
                    if proposed not in seen:
                        seen.add(proposed)
                        results.append({'sql': proposed, 'kind': 'verified_record_role_repair', 'bridge': bridge,
                            'join_coverage': replacement[1], 'trigger': proof_trigger,
                            'tables': sorted({*aliases, *([bridge['table']] if bridge else [])}),
                            'join_predicates': [item.args['on'].sql(dialect='duckdb') for item in copied if item.args.get('on')]})
    return results[:2]
