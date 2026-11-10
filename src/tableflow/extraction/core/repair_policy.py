"""Opt-in repair observations: public constraints, not benchmark answers."""

import json
from collections import Counter, defaultdict

import pandas as pd
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .metric_equations import documented_row_equations, inspect_documented_metrics
from .output_contract import validate_output_contract


def _physical_binding(scope, column, samples):
    if not isinstance(column, exp.Column) or column.db or column.catalog:
        return None
    choices = []
    for alias, (_, relation) in scope.selected_sources.items():
        if column.table and alias.casefold() != column.table.casefold():
            continue
        if not isinstance(relation, exp.Table) or relation.db or relation.catalog:
            continue
        for table, frame in samples.items():
            names = [name for name in frame.columns if str(name).casefold() == column.name.casefold()]
            if table.casefold() == relation.name.casefold() and len(names) == 1:
                choices.append((table, str(names[0])))
    return choices[0] if len(choices) == 1 else None


def role_evidence(context):
    """Cover output/filter/link roles using cached public samples only."""
    from .evidence_quality import name_tokens
    from .column_alignment import aligned_column_hypotheses
    key = (context.packet.normalized_sql, context.question, tuple(context.required_columns))
    cache = getattr(context, '_role_packet_cache', {})
    if key in cache:
        return cache[key]
    samples = context.core.profile_samples
    output_groups = [name_tokens(name) for name in context.required_columns]
    output_words = set().union(*output_groups)
    words = name_tokens(context.question) - {'the', 'a', 'an', 'of', 'for', 'and', 'or', 'in', 'with', 'to', 'find', 'show', 'list', 'return', 'who', 'which'}
    filter_words = words - output_words
    if words & {'cheapest', 'costliest', 'expensive'}:
        filter_words |= {'price', 'cost'}
    if words & {'oldest', 'youngest'}:
        filter_words |= {'age', 'birth', 'date'}
    bindings = defaultdict(set)
    try:
        scopes = list(traverse_scope(sqlglot.parse_one(context.packet.normalized_sql, read='duckdb')))
        for scope in scopes:
            for column in scope.columns:
                bound = _physical_binding(scope, column, samples)
                if bound is not None:
                    role = ('link' if column.find_ancestor(exp.Join) else 'filter' if column.find_ancestor(exp.Where, exp.Order, exp.Having)
                            else 'output' if scope is scopes[-1] else 'context')
                    bindings[bound].add(role)
    except (ValueError, sqlglot.errors.SqlglotError):
        pass
    referenced = {name for name, _ in bindings}
    ordered = sorted(samples, key=lambda name: (-int(name in referenced), -len(name_tokens(name) & words), name))[:12]
    bounded = {name: samples[name].iloc[:128, :24] for name in ordered}
    counts = {profile['name']: profile.get('rows') for profile in context.core.schema_context.get('tables', [])}
    try:
        hypotheses = aligned_column_hypotheses(bounded, context.question, limit=32, row_counts=counts)
        alignment_status = 'observed_hypotheses_not_declarations'
    except (TypeError, ValueError, KeyError):
        hypotheses, alignment_status = [], 'unverified_unsupported_values'
    labels = {(item['table'], item['physical_column']): item for item in hypotheses}
    rows = []
    for table, frame in bounded.items():
        for column in frame.columns:
            column = str(column)
            hypothesis = labels.get((table, column))
            tokens = name_tokens(hypothesis['candidate_label'] if hypothesis else column)
            roles = set(bindings.get((table, column), set()))
            if any(group and group <= tokens for group in output_groups):
                roles.add('output')
            if tokens & filter_words:
                roles.add('filter')
            if tokens & {'id', 'key', 'identifier', 'code'} or column.lower().startswith('k') and column[1:].isdigit():
                roles.add('link')
            if not roles:
                continue
            row = {'table': table, 'column': column, 'dtype': str(frame[column].dtype),
                'sample_values': [str(value)[:100] for value in frame[column].dropna().head(3)],
                'roles': sorted(roles), 'score': 4 * len(tokens & output_words) + 2 * len(tokens & filter_words)
                    + 3 * len(bindings.get((table, column), set())) + (12 if 'output' in bindings.get((table, column), set()) else 0),
                'binding_basis': 'previous_sql_not_verified' if (table, column) in bindings else 'name_only_not_verified'}
            if hypothesis:
                row['label_hypothesis'] = {field: hypothesis[field] for field in ('candidate_label', 'label_source_table', 'aligned_records', 'comparison')}
            rows.append(row)
    rows.sort(key=lambda row: (-row['score'], row['table'], row['column']))
    selected, seen, per_table = [], set(), Counter()
    for role in ('output', 'filter', 'link', 'context', 'output', 'filter', 'link', 'context'):
        candidates = [row for row in rows if role in row['roles'] and (row['table'], row['column']) not in seen and per_table[row['table']] < 2]
        if candidates:
            row = candidates[0]
            selected.append(row)
            seen.add((row['table'], row['column']))
            per_table[row['table']] += 1
    for row in rows:
        if len(selected) >= 8:
            break
        if (row['table'], row['column']) not in seen and per_table[row['table']] < 2:
            selected.append(row)
            seen.add((row['table'], row['column']))
            per_table[row['table']] += 1
    packet = {'evidence': selected, 'selection': 'role_coverage_with_two_columns_per_table', 'alignment_status': alignment_status,
        'search_scope': {'tables': len(bounded), 'max_columns': 24, 'max_rows': 128,
            'truncated': len(samples) > 12 or any(len(frame.columns) > 24 for frame in samples.values())},
        'instruction': 'Previous SQL bindings and inferred labels are hypotheses, not authoritative sources or foreign keys. '
                       'Use physical values; record alignment does not authorize arithmetic key offsets.'}
    cache[key] = packet
    context._role_packet_cache = cache
    return packet


def observe_join_expressions(context, maximum_edges=3):
    """Profile actual key expressions; never materialize joins or invent conversions."""
    import duckdb
    reports = []
    try:
        scopes = list(traverse_scope(sqlglot.parse_one(context.packet.normalized_sql, read='duckdb')))
    except (ValueError, sqlglot.errors.SqlglotError):
        return []
    allowed = {'CAST', 'TRY_CAST', 'REGEXP_EXTRACT', 'REGEXP_REPLACE', 'LOWER', 'UPPER', 'TRIM', 'REPLACE'}
    with duckdb.connect(':memory:', config={'threads': 1, 'memory_limit': '64MB'}) as connection:
        for scope in scopes:
            for join in scope.expression.args.get('joins') or []:
                condition = join.args.get('on')
                if condition is None:
                    continue
                for equality in condition.find_all(exp.EQ):
                    if equality.find_ancestor(exp.Select) is not scope.expression:
                        continue
                    if len(reports) >= maximum_edges:
                        return reports
                    report = {'expression': equality.sql(dialect='duckdb')[:500], 'status': 'unverified',
                        'scope': 'Unfiltered cached source samples, NOT the actual post-filter join population.',
                        'instruction': 'Value overlap is not a foreign key or business relationship. Never use guessed offsets.'}
                    if equality.find_ancestor(exp.Or, exp.Not):
                        reports.append(report)
                        continue
                    counters, sides = [], []
                    for expression in (equality.this, equality.expression):
                        columns = list(expression.find_all(exp.Column))
                        if (len(columns) != 1 or len(list(expression.walk())) > 48
                            or any(node.sql_name() not in allowed for node in expression.find_all(exp.Func))):
                            break
                        bound = _physical_binding(scope, columns[0], context.core.profile_samples)
                        if bound is None:
                            break
                        table, column = bound
                        values = context.core.profile_samples[table][column].head(128).dropna().tolist()
                        connection.register('key_sample', pd.DataFrame({'value': values}))
                        probe = expression.copy().transform(lambda node: exp.column('value') if isinstance(node, exp.Column) else node)
                        try:
                            converted = [row[0] for row in connection.execute(exp.select(probe).from_('key_sample').sql(dialect='duckdb')).fetchall()]
                            counter = Counter(value for value in converted if value is not None)
                        except (TypeError, duckdb.Error):
                            break
                        origins = defaultdict(set)
                        for before, after in zip(values, converted):
                            if after is not None:
                                origins[after].add((type(before).__name__, str(before)))
                        counters.append(counter)
                        sides.append({'table': table, 'column': column, 'sample_nonnull': len(values),
                            'converted_nulls': sum(value is None for value in converted),
                            'normalization_collision_keys': sum(len(items) > 1 for items in origins.values()),
                            'raw_examples': [str(value)[:60] for value in values[:3]],
                            'converted_examples': [str(value)[:60] for value in converted[:3]]})
                    report['sides'] = sides
                    if len(counters) == 2:
                        left, right = counters
                        overlap = left.keys() & right.keys()
                        report.update(status='sample_observed', matched_left_rows=sum(left[key] for key in overlap),
                            sample_join_rows=sum(left[key] * right[key] for key in overlap),
                            multiplied_left_rows=sum(left[key] for key in overlap if right[key] > 1))
                    reports.append(report)
    return reports


def rank_role_joins(context, candidates):
    from .evidence_quality import name_tokens
    packet = role_evidence(context)
    role_tables = {row['table'] for row in packet['evidence'] if set(row['roles']) & {'output', 'filter'}}
    labels = {(row['table'], row['column']): (row.get('label_hypothesis') or {}).get('candidate_label', row['column'])
              for row in packet['evidence']}
    ranked = []
    for candidate in candidates:
        row = dict(candidate)
        left_table, left_column = row['left'].rsplit('.', 1)
        right_table, right_column = row['right'].rsplit('.', 1)
        left = name_tokens(labels.get((left_table, left_column), left_column))
        right = name_tokens(labels.get((right_table, right_column), right_column))
        keys = {'id', 'key', 'identifier', 'code'}
        mismatch = bool(left & keys and right & keys and left - keys and right - keys and not (left - keys) & (right - keys))
        bonus = 2 * len({left_table, right_table} & role_tables) - (8 if mismatch else 0)
        if not left & keys and not right & keys:
            bonus -= 4
        row.update(rank_score=row['rank_score'] + bonus, role_name_conflict=mismatch,
                   relationship_status='value_evidence_only_not_declared_fk')
        ranked.append(row)
    ranked.sort(key=lambda row: (-row['rank_score'], row['left'], row['right']))
    selected, pairs = [], Counter()
    for row in ranked:
        pair = tuple(sorted((row['left'].rsplit('.', 1)[0], row['right'].rsplit('.', 1)[0])))
        if pairs[pair] < 2:
            selected.append(row)
            pairs[pair] += 1
        if len(selected) == 5:
            break
    return selected


def public_result_checks(result, documentation, *, contract_mode="enforce"):
    """Recompute observations from actual rows; never trust model PASS flags."""
    if contract_mode not in {"enforce", "observe"}:
        raise ValueError("contract_mode must be enforce or observe")
    checks, reasons = {}, []
    try:
        payload = json.loads(documentation or "{}")
    except (TypeError, ValueError, RecursionError):
        payload = {}
    contract = payload.get("explicit_caller_output_contract") if isinstance(payload, dict) else None
    data = result.get("query_result_data")
    if contract is not None and contract_mode == "enforce":
        try:
            report = validate_output_contract(data, contract)
        except (ValueError, TypeError) as exc:
            report = {"status": "unverified", "error": str(exc), "data_modified": False}
        checks["output_contract"] = report
        if report["status"] in {"violated", "unverified"}:
            reasons.append("public_output_contract_" + report["status"])
    if isinstance(data, dict) and documented_row_equations(documentation):
        # Only the bounded equation observer uses previews; passing is not a
        # certification of the uninspected population.
        rows, columns = data.get("data"), data.get("columns")
        if isinstance(rows, list) and isinstance(columns, list):
            try:
                report = inspect_documented_metrics(pd.DataFrame(rows[:10000], columns=columns), documentation)
            except (TypeError, ValueError) as exc:
                report = {"status": "unverified", "error": str(exc), "data_modified": False}
            checks["documented_metrics"] = report
            if any(item.get("violating_rows", 0) > 0 for item in report.get("documented_metric_equations", [])):
                reasons.append("documented_metric_inconsistent")
    return reasons, checks


def adaptive_failure_class(fast_result, reasons, fallback):
    error = str(fast_result.get("error") or "").lower()
    if any(str(reason).startswith("public_output_contract_") or reason == "documented_metric_inconsistent"
           for reason in reasons):
        return "public_result_violation"
    if "semantic_observation_review_required" in reasons:
        return "semantic_observation"
    if any(marker in error for marker in ("group by", "grouping", "aggregate function", "window function")):
        return "aggregation_or_order"
    return fallback


def inspect_repair(context, focus):
    """Bounded observations over cached source samples, with no full-table load."""
    packet = context.packet
    tree, parse_error = None, ""
    try:
        tree = sqlglot.parse_one(packet.normalized_sql, read="duckdb")
    except sqlglot.errors.SqlglotError as exc:
        parse_error = str(exc)
    result = {"success": True, "diagnostic_status": "inconclusive", "focus": focus,
              "execution_error": packet.execution_error, "parse_error": parse_error,
              "ast_diagnostics": packet.ast_diagnostics, "candidate_repairs": [],
              "instruction": "Observations are not a correct answer. Preserve requested populations, NULL semantics "
                             "and public contracts. Do not replace literals, drop rows or deduplicate merely to pass."}
    reasons, checks = public_result_checks(context.fast_result, context.semantic_context,
        contract_mode=context.output_contract_mode)
    result["public_result_checks"] = checks
    from .semantic_observations import saved_activity
    result["semantic_observations"] = saved_activity(context.fast_result)
    if reasons:
        result["diagnostic_status"] = "issue_observed"
    if parse_error:
        result["diagnostic_status"] = "issue_observed"
        return result
    if tree is None:
        return result
    if packet.failure_class in {'semantic_observation', 'weak_join_path', 'column_provider_mismatch'}:
        from .semantic_observations import sql_hash
        result['ast_diagnostics'] = {key: packet.ast_diagnostics.get(key) for key in
            ('parseable', 'unknown_tables', 'unknown_columns', 'blocking_issues')}
        result.update(diagnostic_focus='source_roles_and_actual_join_expressions', diagnostic_sql_sha256=sql_hash(packet.normalized_sql),
                      source_roles=role_evidence(context), join_observations=observe_join_expressions(context))
        return result
    groups = []
    for select in list(tree.find_all(exp.Select))[:8]:
        projections = list(select.selects)
        groups.append({"projection": [item.sql(dialect="duckdb") for item in projections][:16],
            "group_by": [item.sql(dialect="duckdb") for item in
                         (select.args.get("group").expressions if select.args.get("group") else [])][:16],
            "aggregate_expressions": [item.sql(dialect="duckdb") for item in projections
                                      if item.find(exp.AggFunc) is not None][:16],
            "nonaggregate_projections": [item.sql(dialect="duckdb") for item in projections
                                         if item.find(exp.AggFunc) is None and item.find(exp.Column) is not None][:16]})
    result["select_grains"] = groups
    profiles = list(context.core.schema_context.get("tables") or [])
    aliases = {table.alias_or_name.casefold(): table.name for table in tree.find_all(exp.Table)}
    samples = context.core.profile_samples
    casts = []
    import duckdb
    for cast in list(tree.find_all(exp.Cast))[:8]:
        column = cast.this
        item = {"expression": cast.sql(dialect="duckdb"), "status": "unverified"}
        if isinstance(column, exp.Column):
            providers = [profile for profile in profiles if
                (not column.table or profile["name"].casefold() == aliases.get(column.table.casefold(), "").casefold())
                and any(c["name"].casefold() == column.name.casefold() for c in profile.get("columns", []))]
            if len(providers) == 1:
                profile = providers[0]
                frame = samples.get(profile["name"])
                if frame is not None and column.name in frame.columns:
                    frame = frame[[column.name]].head(128)
                    query = exp.select(exp.TryCast(this=exp.column(column.name, quoted=True),
                        to=cast.args["to"].copy()).as_("converted")).from_("sample")
                    try:
                        with duckdb.connect(":memory:") as connection:
                            connection.register("sample", frame)
                            converted = connection.execute(query.sql(dialect="duckdb")).fetchdf()["converted"]
                        bad = frame[column.name].notna().to_numpy() & converted.isna().to_numpy()
                        item.update(status="sample_observed", table=profile["name"], sample_rows=len(frame),
                            invalid_nonnull_count=int(bad.sum()),
                            invalid_samples=[str(value)[:120] for value in frame.loc[bad, column.name].head(5)],
                            complete=profile.get("rows") == len(frame))
                        if bad.any():
                            result["diagnostic_status"] = "issue_observed"
                    except duckdb.Error as exc:
                        item["diagnostic_error"] = str(exc)[:500]
        casts.append(item)
    result["cast_observations"] = casts
    # A different focus is a separately budgeted fallback. It can discover a
    # missing source without an unrestricted file scan or a full join.
    if focus == "source_search":
        import re
        terms = set(re.findall(r"[a-z0-9]{2,}", context.question.lower()))
        terms.update(value.this.lower() for value in tree.find_all(exp.Literal) if value.is_string)
        hits = []
        for profile in profiles[:64]:
            frame = samples.get(profile["name"])
            for column in profile.get("columns", [])[:32]:
                name = column["name"]
                values = ([str(value)[:120] for value in frame[name].head(128).dropna().unique()]
                          if frame is not None and name in frame.columns else column.get("sample_values", [])[:5])
                values.sort(key=lambda value: sum(term in str(value).lower() for term in terms), reverse=True)
                values = values[:5]
                score = sum(term in (str(name) + " " + " ".join(map(str, values))).lower() for term in terms)
                if score:
                    hits.append({"table": profile["name"], "column": name, "samples": values, "score": score})
        result["source_hits"] = sorted(hits, key=lambda hit: hit["score"], reverse=True)[:8]
        result["search_scope"] = {"max_tables": 64, "max_columns_per_table": 32, "max_sample_rows": 128,
                                  "truncated": len(profiles) > 64 or any(len(p.get("columns", [])) > 32 for p in profiles)}
    if packet.failure_class == "aggregation_or_order" and packet.execution_error:
        result["diagnostic_status"] = "issue_observed"
    return result
