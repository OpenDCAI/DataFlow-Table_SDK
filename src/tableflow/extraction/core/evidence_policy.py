"""Cheap evidence selection; the complete base schema remains available."""

from __future__ import annotations

import re
from typing import Any, Sequence


def _identifier(value: Any) -> str:
    return re.sub(r'[^\w]+|_', '', str(value).lower())


def planning_evidence_policy(
    question: str, required_columns: Sequence[str], tables: Sequence[dict],
    join_hints: Sequence[str], mode: str = 'adaptive',
) -> dict:
    if mode == 'off':
        return {'aspects': [], 'reasons': ['disabled']}
    if mode == 'full':
        return {'aspects': ['intent', 'semantics', 'datasources'], 'reasons': ['explicit_full_mode']}
    columns = [column for table in tables for column in table.get('columns', [])
               if isinstance(column, dict)]
    names = [str(column.get('name') or '') for column in columns]
    reasons = []
    if any(re.fullmatch(r'(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+|extra[_-]?\d+)', name, re.I)
           for name in names):
        reasons.append('opaque_column_names')
    normalized = [_identifier(name) for name in names]
    for alias in required_columns:
        # Aggregate output aliases need not be physical column names.
        if re.match(r'^(?:count|sum|avg|average|min|max|total)(?:_|\b)', alias, re.I):
            continue
        matches = normalized.count(_identifier(alias))
        if matches != 1:
            reasons.append('ambiguous_output_binding' if matches > 1 else 'unresolved_output_binding')
            break
    aspects = ['intent']
    if reasons:
        aspects.append('semantics')
    question_words = set(re.findall(r'\w+', question.lower()))
    mentioned = [table for table in tables if (
        set(re.findall(r'\w+', str(table.get('name') or '').lower())) & question_words
    )]
    needs_join = len(mentioned) > 1 or bool(re.search(r'\bjoin(?:ed|ing)?\b|关联|联结', question, re.I))
    # Existing schema hints already serve simple joins; only uncertain routes
    # need the more expensive datasource-set planner on the initial attempt.
    if len(tables) > 1 and (reasons or (needs_join and len(join_hints) != 1)):
        aspects.append('datasources')
        reasons.append('uncertain_join_route')
    return {'aspects': aspects, 'reasons': reasons or ['base_schema_sufficient']}


def compact_planning_evidence(payload: dict, policy: dict) -> dict:
    evidence = payload.get('evidence') or {}
    semantics = evidence.get('semantics') or {}
    datasource_set = (evidence.get('datasources') or {}).get('datasource_set_evidence') or {}
    plan = payload.get('recommended_plan_evidence') or {}
    dependencies = plan.get('query_dependency_coverage') or {}
    join_rows = list(datasource_set.get('join_candidates') or [])
    alternatives = []
    for source in (evidence.get('datasources') or {}).get('ranked_datasources') or []:
        for candidate in source.get('join_candidates') or []:
            if candidate.get('normalization_sql') and candidate not in join_rows and candidate not in alternatives:
                alternatives.append(candidate)
    # Preserve a format-compatible route even when lexical source ranking has
    # put an easier-looking but unrelated source first. Keep the same row cap.
    alternatives = sorted(alternatives, key=lambda row: float(row.get('confidence') or 0), reverse=True)[:2]
    join_rows = [*join_rows[:6 - len(alternatives)], *alternatives]

    def rows(values: list, keys: tuple[str, ...], limit: int) -> list[dict]:
        result = []
        for row in values:
            if not isinstance(row, dict):
                continue
            item = {key: row[key] for key in keys if key in row}
            if isinstance(item.get('sample_values'), list):
                item['sample_values'] = item['sample_values'][:2]
            if item not in result:
                result.append(item)
            if len(result) >= limit:
                break
        return result

    return {
        'selection': policy,
        'intent': evidence.get('intent') or {},
        'column_candidates': rows(semantics.get('column_candidates') or [],
            ('table', 'physical_column', 'matched_required_column', 'confidence', 'sample_values', 'risk'), 8),
        'predicate_candidates': rows(semantics.get('predicate_candidates') or [],
            ('table', 'physical_column', 'operator', 'value', 'confidence'), 6),
        'recommended_plan': {
            **{key: plan[key] for key in (
                'selected_datasources', 'output_mappings', 'missing_requirements', 'join_path_risk'
            ) if key in plan and plan[key]},
            **({'query_dependencies': {
                'covered_count': len(dependencies.get('covered') or []),
                'missing': (dependencies.get('missing') or [])[:4],
                'missing_count': len(dependencies.get('missing') or []),
                'semantic_completeness': 'unverified',
            }} if dependencies else {}),
        },
        'join_candidates': [
            {**row, 'coverage': {key: row['coverage'][key] for key in (
                'left', 'right', 'left_unique', 'right_unique', 'left_fanout', 'right_fanout',
                'left_complete', 'right_complete', 'complete', 'comparison'
            ) if key in row['coverage']}} if row.get('coverage') else row
            for row in rows(join_rows,
                ('left', 'left_column', 'right', 'right_column', 'confidence', 'coverage', 'requires_normalization', 'normalization_sql', 'name_role_evidence'), 6)
        ],
        'evidence_is_advisory': True,
    }
