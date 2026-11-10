"""Bounded source observations for review, not a business-correctness oracle."""

import hashlib
import json
import re

import duckdb
import pandas as pd
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope


def sql_hash(sql):
    return hashlib.sha256(str(sql).encode("utf-8")).hexdigest()


def _ancestors(node):
    node = node.parent
    while node is not None:
        yield node
        node = node.parent


def inspect_result_shape(question, tree, row_count, rows):
    """Soft, question-grounded shape findings; never prescribe a row cutoff."""
    if not isinstance(question, str) or not isinstance(row_count, int) or row_count <= 1:
        return []
    from .semantic_guard import singular_extremum_requested
    from .query_contract import query_requirements
    observations = []
    if singular_extremum_requested(question):
        observations.append({"kind": "singular_extremum_result_shape", "row_count": row_count,
            "review_required": True,
            "instruction": "A singular extremum request produced multiple rows. Check the requested entity, "
                           "ties and join multiplicity. Do not add LIMIT 1 or DISTINCT merely to reduce the count. "
                           "Multiple rows can be legitimate; retain them only with a question-grounded review."})
    negative = re.search(r"\b(?:not|without|avoid)\s+(?:distinct|unique|different)|do not\s+(?:deduplicate|remove duplicates)",
                         question, re.I)
    if query_requirements(question)['explicit_distinct'] and not negative and isinstance(rows, list):
        fingerprints = [json.dumps(row, sort_keys=True, default=str) for row in rows[:256]]
        duplicates = len(fingerprints) - len(set(fingerprints))
        if duplicates:
            observations.append({"kind": "requested_distinct_observed_duplicates", "sample_rows": len(fingerprints),
                "duplicate_rows_observed": duplicates, "review_required": True,
                "instruction": "Duplicate output rows are observed despite an explicit uniqueness request. "
                               "Determine whether uniqueness applies to entities or output values; do not silently deduplicate."})
    return observations


def inspect_sql_activity(sql, samples, *, maximum_probes=8, question="", result_row_count=None, result_rows=None):
    report = {"status": "observed", "sql_sha256": sql_hash(sql), "observations": [],
              "review_required": False, "model_calls": 0, "data_modified": False,
              "scope": "Cached source samples only, at most128 rows per probe; no full-source absence claim."}
    if not isinstance(sql, str) or len(sql) > 32000:
        return {**report, "status": "unsupported"}
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
        scopes = list(traverse_scope(tree))
    except (ValueError, sqlglot.errors.SqlglotError):
        return {**report, "status": "unsupported"}
    probes = 0
    notes = inspect_result_shape(question, tree, result_row_count, result_rows)

    def source(scope, column):
        if not isinstance(column, exp.Column) or column.db or column.catalog:
            return None
        choices = []
        for alias, (_, relation) in scope.selected_sources.items():
            if column.table and alias.casefold() != column.table.casefold():
                continue
            if isinstance(relation, Scope) or not isinstance(relation, exp.Table) or relation.db or relation.catalog:
                continue
            matches = [(name, frame) for name, frame in samples.items() if name.casefold() == relation.name.casefold()]
            if len(matches) != 1:
                continue
            name, frame = matches[0]
            columns = [name for name in frame.columns if str(name).casefold() == column.name.casefold()]
            if len(columns) == 1:
                choices.append((name, frame, columns[0]))
        return choices[0] if len(choices) == 1 else None

    with duckdb.connect(":memory:", config={"threads": 1, "memory_limit": "64MB"}) as connection:
        for scope in scopes:
            # Never resolve a nested column against the wrong SELECT scope.
            owned = [node for node in scope.expression.walk() if
                next((ancestor for ancestor in _ancestors(node) if isinstance(ancestor, exp.Select)), None) is scope.expression]
            for node in owned:
                if probes >= maximum_probes:
                    break
                if isinstance(node, exp.EQ) and node.find_ancestor(exp.Where) is not None:
                    column, literal = node.this, node.expression
                    if isinstance(column, exp.Literal):
                        column, literal = literal, column
                    if not isinstance(literal, exp.Literal) or not literal.is_string:
                        continue
                    # OR/NOT and collation need a richer evaluator; abstain.
                    if any(isinstance(parent, (exp.Or, exp.Not, exp.Collate)) for parent in _ancestors(node)):
                        continue
                    binding = source(scope, column)
                    if not binding:
                        continue
                    table, frame, name = binding
                    values = [value for value in frame[name].head(128).dropna().tolist() if isinstance(value, str) and len(value) <= 200]
                    text = literal.this
                    if text in values or len(text) > 200:
                        continue
                    variants = sorted({value for value in values if value != text and
                                       value.strip().casefold() == text.strip().casefold()})
                    probes += 1
                    notes.append({"kind": "filter_literal_variant", "table": table, "column": str(name),
                        "literal": text, "observed_variants": variants[:4], "sample_rows": min(128, len(frame)),
                        "review_required": len(variants) == 1,
                        "instruction": "A spelling variant is observed, not an authorized replacement. "
                                       "Check whether the question requires exact matching."})
                elif isinstance(node, exp.TryCast):
                    binding = source(scope, node.this)
                    if not binding or node.args.get('to') is None:
                        continue
                    table, frame, name = binding
                    values = frame[name].head(128).dropna().tolist()
                    if not values:
                        continue
                    probes += 1
                    connection.register("cast_activity_sample", pd.DataFrame({"value": values}))
                    conversion = exp.TryCast(this=exp.column('value'), to=node.args['to'].copy())
                    try:
                        converted = connection.execute(exp.select(conversion).from_("cast_activity_sample").sql(dialect='duckdb')).fetchall()
                        bad = [value for value, (after,) in zip(values, converted) if after is None]
                        notes.append({"kind": "try_cast_value_loss", "table": table, "column": str(name),
                            "expression": node.sql(dialect='duckdb'), "sample_nonnull_rows": len(values),
                            "invalid_nonnull_count": len(bad), "invalid_samples": [str(value)[:120] for value in bad[:4]],
                            "review_required": bool(bad),
                            "instruction": "TRY_CAST converted observed non-NULL inputs into NULL. Check whether missing-value "
                                           "handling is intended; do not drop rows, fill zeros, or certify completeness silently."})
                    except duckdb.Error as exc:
                        notes.append({"kind": "try_cast_value_loss", "status": "unverified",
                                      "error_type": type(exc).__name__, "review_required": False})
                elif isinstance(node, exp.RegexpReplace):
                    binding = source(scope, node.this)
                    pattern, replacement = node.args.get("expression"), node.args.get("replacement")
                    if (not binding or not isinstance(pattern, exp.Literal) or not pattern.is_string
                            or not isinstance(replacement, exp.Literal) or not replacement.is_string
                            or len(pattern.this) > 512 or len(replacement.this) > 512):
                        continue
                    if node.args.get("single_replace") is False or any(value for key, value in node.args.items()
                            if key not in {"this", "expression", "replacement", "single_replace"}):
                        continue
                    table, frame, name = binding
                    values = [value for value in frame[name].head(128).dropna().tolist() if isinstance(value, str) and len(value) <= 2048]
                    if not values:
                        continue
                    probes += 1
                    connection.register("activity_sample", pd.DataFrame({"value": values}))
                    try:
                        matches, changed = connection.execute(
                            "SELECT COUNT(*) FILTER (WHERE regexp_matches(value, ?)), "
                            "COUNT(*) FILTER (WHERE regexp_replace(value, ?, ?) <> value) FROM activity_sample",
                            [pattern.this, pattern.this, replacement.this]).fetchone()
                        note = {"kind": "regex_activity", "table": table, "column": str(name),
                            "expression": node.sql(dialect="duckdb"), "sample_rows": len(values),
                            "pattern_matches": matches, "values_changed": changed, "review_required": False}
                        # A diagnostic counterfactual, never a SQL rewrite. Only
                        # flag a concrete escape discrepancy, not every no-op.
                        reduced = pattern.this.replace("\\\\", "\\")
                        if matches == 0 and reduced != pattern.this:
                            alternative = connection.execute(
                                "SELECT COUNT(*) FILTER (WHERE regexp_matches(value, ?)) FROM activity_sample",
                                [reduced]).fetchone()[0]
                            note.update(escape_diagnostic_pattern=reduced, escape_diagnostic_matches=alternative,
                                        review_required=alternative > 0)
                        note["instruction"] = "No-op can be legitimate. An escape counterfactual is evidence to review, not permission to rewrite."
                        notes.append(note)
                    except duckdb.Error as exc:
                        notes.append({"kind": "regex_activity", "status": "unverified", "error_type": type(exc).__name__,
                                      "review_required": False})
    report.update(observations=notes, probes=probes, probe_budget_reached=probes >= maximum_probes,
                  review_required=any(note.get("review_required") for note in notes))
    report["evidence_sha256"] = sql_hash(json.dumps(notes, sort_keys=True, default=str))
    return report


def saved_activity(result):
    for item in reversed(result.get("sql_history") or []):
        if item.get("sql") == result.get("last_sql"):
            report = (item.get("result_quality") or {}).get("semantic_observations") or {}
            return report if report.get("sql_sha256") == sql_hash(result.get("last_sql")) else {}
    return {}


def activity_review_reasons(result):
    report = saved_activity(result)
    if not report.get("review_required"):
        return []
    receipt = result.get("semantic_review_acceptance") or {}
    if (receipt.get("sql_sha256") == report.get("sql_sha256")
            and receipt.get("evidence_sha256") == report.get("evidence_sha256") and receipt.get("rationale")):
        return []
    return ["semantic_observation_review_required"]
