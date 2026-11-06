"""OpenAI-compatible SQL extraction agent used for gateway diagnostics.

This backend keeps the same datasource tools and result schema as the Claude
SDK path, but performs the SQL repair loop directly through chat completions.
"""

from __future__ import annotations

import json
import hashlib
from collections import Counter
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

import requests
import pandas as pd

from ..config import ExtractionConfig
from ..tools.core_tools import CoreToolContext
from ..core.model_output import generation_plan, json_object, request_json_completion
from ..core.evidence_policy import compact_planning_evidence, planning_evidence_policy
from ..core.query_contract import SQL_GENERATION_GUIDANCE, query_requirements, sql_fingerprint


GPT41_INPUT_PER_1M = 2.0
GPT41_OUTPUT_PER_1M = 8.0


def _json_from_text(text: str) -> Dict[str, Any]:
    try:
        return json_object(text)
    except ValueError:
        return {}


def _tool_text(tool_result: Dict[str, Any]) -> str:
    content = tool_result.get("content") or []
    if content and isinstance(content[0], dict):
        return str(content[0].get("text") or "")
    return json.dumps(tool_result, ensure_ascii=False, default=str)


def _usage_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    if model.startswith("gpt-4.1"):
        return round(input_tokens * GPT41_INPUT_PER_1M / 1_000_000 + output_tokens * GPT41_OUTPUT_PER_1M / 1_000_000, 8)
    return 0.0


@dataclass
class OpenAISQLAgent:
    config: ExtractionConfig
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    validate_result_repair: bool = False

    def run(
        self,
        *,
        question: str,
        datasource_specs: Optional[Sequence[Dict[str, Any]]] = None,
        required_columns: Optional[Sequence[str]] = None,
        semantic_context: str = "",
        runtime: Optional[CoreToolContext] = None,
    ) -> Dict[str, Any]:
        if self.config.fast_semantic_planning and self.config.fast_semantic_review:
            raise ValueError('Enable semantic planning or semantic review, not both.')
        if runtime is None:
            if datasource_specs is None:
                raise ValueError(
                    "datasource_specs are required when no SQL runtime is supplied."
                )
            ctx: CoreToolContext = CoreToolContext(
                question=question,
                datasource_specs=datasource_specs,
                required_columns=list(required_columns or []),
                semantic_context=str(semantic_context or ""),
                preview_rows=self.config.preview_rows,
                sample_values=self.config.sample_values,
                semantic_contract_mode=self.config.semantic_contract_mode,
                semantic_observation_mode="review" if self.config.repair_policy_mode == "adaptive_evidence" else "off",
            )
        else:
            ctx = runtime
        ctx.resolved_tool_policy = "direct_fast"
        schema_context = self._schema_context(ctx)
        planning_evidence = self._planning_evidence(ctx)
        evidence_route = ('grounded' if self._use_grounded_evidence(ctx) else
                          'candidates' if self.config.fast_context_mode == 'format_adaptive' else
                          self.config.fast_context_mode)
        usage_history: List[Dict[str, Any]] = []
        semantic_plan = {}
        if self.config.fast_semantic_planning and self._needs_semantic_review(ctx):
            response = self._plan_semantics(ctx, schema_context, planning_evidence)
            usage_history.append(response['usage'])
            proposal = _json_from_text(response['content'])
            if self._valid_semantic_plan(proposal, schema_context, ctx.required_columns):
                semantic_plan = proposal
                planning_evidence = dict(planning_evidence)
                if 'recommended_plan' in planning_evidence:
                    planning_evidence['heuristic_source_hint'] = planning_evidence.pop('recommended_plan')
                planning_evidence['semantic_hypothesis'] = proposal
                planning_evidence['hypothesis_scope'] = 'A proposed interpretation; verify physical fields and values before SQL.'
        candidate_enabled = self.config.fast_candidate_mode == 'adaptive' and (
            len(schema_context.get('tables') or []) > 1
            or bool(ctx.semantic_context.strip()))
        messages = [
            {
                "role": "system",
                "content": self._system_prompt(
                    str(schema_context.get("sql_dialect") or "duckdb"),
                    evidence_checks=self._needs_evidence_checks(ctx),
                    candidate_mode=candidate_enabled,
                ),
            },
            {
                "role": "user",
                "content": (
                    "Question:\n"
                    f"{question}\n\n"
                    "Schema context JSON:\n"
                    f"{json.dumps(schema_context, ensure_ascii=False, default=str)}\n\n"
                    "Deterministic planning evidence JSON:\n"
                    f"{json.dumps(planning_evidence, ensure_ascii=False, default=str)}\n\n"
                    "Query requirements derived only from the user question:\n"
                    f"{json.dumps(query_requirements(question), ensure_ascii=False)}\n\n"
                    "Return JSON only."
                ),
            },
        ]
        if candidate_enabled:
            messages[0]['content'] += (
                ' Candidate policy: keep sql as your preferred query. For conditional rules, windows, '
                'grouped aggregation, multiple joins, or compound filters, also provide alternative_sql '
                'using a second construction: derive one from the source relationships and the other '
                'from the output requirements and relational steps. Both must implement the SAME complete '
                'documented task, not competing guessed business rules. State candidate_rationale in one '
                'brief sentence. Do not omit the second construction merely because you are confident; '
                'omit it for simple queries or when its length would prevent a complete JSON response. '
                'At most one alternative; no cosmetic rewrites or deliberately incorrect alternatives. '
                'Respect documented rules and preserve reference logic unless a specific public requirement '
                'or observed value contradicts it. When unambiguous, omit both extra fields. '
                'Keep a local intermediate result faithful to its own documented population: do not apply '
                'downstream final-result filters to a reusable upstream result unless explicitly requested '
                'for that result. Join-key normalization does not authorize changing returned source values '
                'unless the output description also requests that transformation.')
        final_payload: Dict[str, Any] = {}
        failed_sql: set[str] = set()
        review_history: List[Dict[str, Any]] = []
        candidate_history: List[Dict[str, Any]] = []

        for attempt in range(max(1, self.config.max_turns)):
            response = (self._chat(messages) if self.config.fast_max_output_tokens == 1200 else
                        self._chat(messages, max_tokens=self.config.fast_max_output_tokens))
            usage_history.append(response["usage"])
            text = response["content"]
            final_payload = _json_from_text(text)
            sql = self._normalize_sql_aliases(
                str(final_payload.get("sql") or "").strip(),
                ctx.required_columns,
            )
            if not sql:
                messages.append({"role": "assistant", "content": text})
                messages.append(
                    {
                        "role": "user",
                        "content": "No SQL was returned. Return JSON with a non-empty sql field.",
                    }
                )
                continue

            fingerprint = sql_fingerprint(sql, str(schema_context.get("sql_dialect") or "duckdb"))
            if fingerprint in failed_sql:
                result = {"content": [{"type": "text", "text": json.dumps({
                    "success": False, "error_type": "unchanged_failed_sql",
                    "error": ctx.last_error,
                    "instruction": "This exact SQL already failed. Change the failed assumption rather than resubmitting it.",
                })}]}
            else:
                result = ctx.execute_sql(sql)
                if candidate_enabled and attempt == 0 and final_payload.get('alternative_sql'):
                    final_payload, candidate_report = self._select_candidate(
                        ctx, schema_context, messages, final_payload, usage_history)
                    candidate_history.append(candidate_report)
                    sql = str(final_payload.get('sql') or sql)
            result_text = _tool_text(result)
            validation_error = self._validation_error(ctx) if self.validate_result_repair else ""
            if ctx.last_success and not validation_error:
                if candidate_enabled and attempt == 0:
                    from ..core.query_contract import explicit_operator_diagnostics
                    obligations = explicit_operator_diagnostics(ctx.question, ctx.last_success['sql'],
                        dialect=str(schema_context.get('sql_dialect') or 'duckdb'))
                    already_compared = any(row.get('review_requests', 0) or row.get('candidates_executed', 1) >= 2
                                           for row in candidate_history)
                    if obligations and not already_compared:
                        original = (ctx.last_success, ctx.last_sql, ctx.last_error)
                        review = self._review_query(ctx, schema_context, diagnostics=obligations, constrained=True)
                        usage_history.append(review.pop('usage'))
                        if review.get('accepted') and explicit_operator_diagnostics(ctx.question, ctx.last_success['sql'],
                                dialect=str(schema_context.get('sql_dialect') or 'duckdb')):
                            ctx.last_success, ctx.last_sql, ctx.last_error = original
                            review.update(accepted=False, outcome='rejected_unresolved_public_requirement')
                        if review.get('accepted'):
                            final_payload = review['payload']
                        review_history.append(review)
                        candidate_history.append({'policy': 'explicit_public_operator_review',
                            'review_requests': 1, 'selected': 'alternative' if review.get('accepted') else 'primary',
                            'outcome': review['outcome'], 'trigger': obligations})
                    compared = any(row.get('review_requests', 0) or row.get('candidates_executed', 1) >= 2
                                   for row in candidate_history)
                    if not compared:
                        final_payload, contract_report = self._contract_candidate(
                            ctx, schema_context, final_payload, usage_history)
                        if contract_report:
                            candidate_history.append(contract_report)
                            review_history.append(contract_report)
                diagnostics = []
                if self.config.fast_population_review or self.config.fast_role_bridge:
                    from ..core.population_contract import (
                        diagnose_population, diagnose_relationship_roles, diagnose_unsupported_key_shifts,
                        diagnose_output_roles,
                    )
                    self._grounded_evidence(ctx)
                    diagnostics = [
                        *diagnose_population(ctx.question, schema_context, ctx.last_success['sql']),
                        *diagnose_relationship_roles(schema_context, ctx.last_success['sql']),
                        *(diagnose_output_roles(schema_context, ctx.last_success['sql'])
                          if self.config.fast_evidence_checks else []),
                        *diagnose_unsupported_key_shifts(schema_context, ctx.last_success['sql'],
                            has_format_alternative=ctx.grounded_format_bridge_supported, question=ctx.question),
                    ]
                if diagnostics and self.config.fast_role_bridge and not review_history:
                    local = self._repair_record_roles(ctx, schema_context, diagnostics)
                    if local:
                        final_payload = {**final_payload, 'sql': ctx.last_success['sql'],
                            'selected_tables': local['tables'], 'join_keys': local['join_predicates']}
                        review_history.append({**local, 'payload': final_payload})
                if not review_history and ((diagnostics and self.config.fast_population_review) or (
                        self.config.fast_semantic_review and self._needs_semantic_review(ctx))):
                    review = (self._review_query(ctx, schema_context, diagnostics=diagnostics) if diagnostics else
                              self._review_query(ctx, schema_context))
                    usage_history.append(review.pop('usage'))
                    review_history.append(review)
                    if review.get('accepted'):
                        final_payload = review['payload']
                break
            failed_sql.add(fingerprint)

            messages.append({"role": "assistant", "content": (
                json.dumps({'sql': final_payload.get('sql')}, ensure_ascii=False)
                if self.config.fast_candidate_mode == 'adaptive' else text)})
            if validation_error:
                feedback = validation_error
            else:
                feedback = f"SQL execution failed on attempt {attempt + 1}. Tool result JSON:\n{result_text}"
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"{feedback}\n\n"
                        "Repair the SQL using only listed tables/columns. Return JSON only."
                        + (' Repair only sql against the reported error; do not generate alternative_sql '
                           'or re-explore business interpretations on this repair turn.'
                           if self.config.fast_candidate_mode == 'adaptive' else '')
                    ),
                }
            )

        usage_total = self._sum_usage(usage_history)
        if ctx.last_success:
            return {
                "success": True,
                "final_answer": str(final_payload.get("final_answer") or ""),
                "last_sql": ctx.last_success["sql"],
                "query_result_data": {
                    "data": ctx.last_success["data"],
                    "columns": ctx.last_success["columns"],
                    "row_count": ctx.last_success["row_count"],
                },
                "error": "",
                "generation_plan": self._generation_plan(final_payload),
                "sql_history": list(ctx.sql_history),
                "tool_call_history": list(ctx.tool_call_history),
                "semantic_judge_history": list(ctx.semantic_judge_history),
                "llm_usage_history": usage_history,
                "resolved_tool_policy": ctx.resolved_tool_policy,
                "semantic_review_history": review_history,
                "candidate_selection_history": candidate_history,
                "semantic_plan": semantic_plan,
                "evidence_route": evidence_route,
                "evidence_check": final_payload.get('evidence_check') or {},
                **usage_total,
            }
        return {
            "success": False,
            "final_answer": str(final_payload.get("final_answer") or ""),
            "last_sql": ctx.last_sql,
            "query_result_data": None,
            "error": ctx.last_error or "No successful SQL execution.",
            "generation_plan": self._generation_plan(final_payload),
            "sql_history": list(ctx.sql_history),
            "tool_call_history": list(ctx.tool_call_history),
            "semantic_judge_history": list(ctx.semantic_judge_history),
            "llm_usage_history": usage_history,
            "candidate_selection_history": candidate_history,
            "resolved_tool_policy": ctx.resolved_tool_policy,
            "evidence_route": evidence_route,
            "evidence_check": final_payload.get('evidence_check') or {},
            **usage_total,
        }

    @staticmethod
    def _repair_record_roles(ctx: CoreToolContext, schema: dict, diagnostics: list[dict]) -> dict:
        from ..core.role_bridge import role_bridge_candidates
        from ..core.population_contract import diagnose_relationship_roles, diagnose_population
        original, old_sql, old_error = ctx.last_success, ctx.last_sql, ctx.last_error
        candidates = role_bridge_candidates(schema, ctx.profile_samples, original['sql'], diagnostics)
        if len(candidates) != 1:
            return {}
        candidate = candidates[0]
        response = json.loads(_tool_text(ctx.execute_sql(candidate['sql'])))
        if (response.get('success') and ctx.last_success and int(ctx.last_success.get('row_count') or 0) > 0
                and not diagnose_relationship_roles(schema, ctx.last_success['sql'])
                and not diagnose_population(ctx.question, schema, ctx.last_success['sql'])):
            return {**candidate, 'accepted': True, 'outcome': 'local_record_role_repair',
                    'original_sql': original['sql'], 'proposed_sql': ctx.last_success['sql'],
                    'model_calls': 0}
        ctx.last_success, ctx.last_sql, ctx.last_error = original, old_sql, old_error
        return {}

    def finalize_record_roles(self, result: dict, *, question: str, datasource_specs,
                              required_columns, semantic_context: str = '') -> dict:
        data = result.get('query_result_data') or {}
        if (not self.config.fast_role_bridge or not result.get('success') or not data.get('data')
                or not result.get('last_sql') or semantic_context):
            return result
        from ..core.population_contract import diagnose_population, diagnose_relationship_roles
        ctx = CoreToolContext(question=question, datasource_specs=datasource_specs,
            required_columns=list(required_columns), semantic_context=semantic_context,
            preview_rows=self.config.preview_rows, sample_values=self.config.sample_values,
            semantic_contract_mode=self.config.semantic_contract_mode,
            semantic_observation_mode="review" if self.config.repair_policy_mode == "adaptive_evidence" else "off")
        schema = self._schema_context(ctx)
        ctx.last_success = {'sql': result['last_sql'], 'data': data['data'],
                            'columns': data['columns'], 'row_count': data['row_count']}
        ctx.last_sql = result['last_sql']
        diagnostics = [*diagnose_population(question, schema, result['last_sql']),
                       *diagnose_relationship_roles(schema, result['last_sql'])]
        if not diagnostics:
            return result
        repaired = self._repair_record_roles(ctx, schema, diagnostics)
        if not repaired:
            return result
        return {**result, 'last_sql': ctx.last_success['sql'], 'query_result_data': {
                key: ctx.last_success[key] for key in ('data', 'columns', 'row_count')},
            'generation_plan': {**dict(result.get('generation_plan') or {}),
                'selected_tables': repaired['tables'], 'join_keys': repaired['join_predicates']},
            'semantic_review_history': [*(result.get('semantic_review_history') or []),
                                       {**repaired, 'phase': 'post_sdk'}],
            'sql_history': [*(result.get('sql_history') or []), *ctx.sql_history],
            'prior_repair_selected_source': result.get('repair_selected_source'),
            'repair_selected_source': 'local_record_role_repair'}

    def finalize_semantic_guard(self, result: dict, *, question: str, datasource_specs,
                                required_columns, semantic_context: str = '') -> dict:
        from ..core.semantic_guard import diagnose_semantic_guard
        data = result.get('query_result_data') or {}
        if (not self.config.fast_precision_review or not result.get('success')
                or not data.get('data') or not result.get('last_sql')):
            return result
        if any(row.get('phase') == 'precision_guard' for row in result.get('semantic_review_history') or []):
            return result
        ctx = CoreToolContext(question=question, datasource_specs=datasource_specs,
            required_columns=list(required_columns), semantic_context=semantic_context,
            preview_rows=self.config.preview_rows, sample_values=self.config.sample_values,
            semantic_contract_mode=self.config.semantic_contract_mode,
            semantic_observation_mode="review" if self.config.repair_policy_mode == "adaptive_evidence" else "off")
        schema = self._schema_context(ctx)
        from ..core.property_binding import property_binding_candidate
        property_candidate = property_binding_candidate(result['last_sql'], schema, ctx.profile_samples)
        diagnostics = diagnose_semantic_guard(question, schema, result['last_sql'], data['row_count'], ctx.profile_samples)
        # Alias/name competition alone did not justify extra calls in the paired
        # pilot. Only observable grain or membership discrepancies dispatch review.
        diagnostics = [row for row in diagnostics if row['kind'] in {
            'unrequested_duplicate_removal', 'singular_extremum_multiple_rows', 'membership_keyword_proxy'}]
        if not diagnostics and not property_candidate:
            return result
        ctx.last_success = {'sql': result['last_sql'], **data}
        ctx.last_sql = result['last_sql']
        review = (self._choose_property_binding(ctx, property_candidate) if property_candidate else
                  self._review_query(ctx, schema, diagnostics=diagnostics, constrained=True))
        usage = review.pop('usage')
        extra = self._sum_usage([usage])
        combined = {**result, 'semantic_review_history': [*(result.get('semantic_review_history') or []),
            {**review, 'phase': 'precision_guard', 'model_calls': 1}],
            'llm_usage_history': [*(result.get('llm_usage_history') or []), {**usage, 'phase': 'precision_guard'}],
            'sql_history': [*(result.get('sql_history') or []), *ctx.sql_history]}
        for key in ('llm_input_tokens', 'llm_output_tokens', 'llm_total_tokens', 'sdk_num_turns', 'cost'):
            combined[key] = (result.get(key) or 0) + extra[key]
        combined['llm_usage_complete'] = result.get('llm_usage_complete', True) and extra['llm_usage_complete']
        if review.get('accepted'):
            plan = self._generation_plan(review['payload'])
            if review.get('outcome') == 'bounded_property_binding':
                previous = dict(result.get('generation_plan') or {})
                plan = {**previous, 'column_bindings': {
                    **dict(previous.get('column_bindings') or {}), **plan['column_bindings']}}
            combined.update({'last_sql': ctx.last_success['sql'], 'query_result_data': {
                key: ctx.last_success[key] for key in ('data', 'columns', 'row_count')},
                'generation_plan': plan})
        return combined

    def _choose_property_binding(self, ctx: CoreToolContext, candidate: dict) -> dict:
        original, old_sql, old_error = ctx.last_success, ctx.last_sql, ctx.last_error
        report = {'accepted': False, 'original_sql': original['sql'], 'proposed_sql': candidate['sql'],
                  'candidate': candidate, 'decision_scope': 'keep_or_one_projection_only'}
        seed = ctx.question + candidate['output_alias'] + candidate['source_table']
        candidate_id = 'a' if hashlib.sha256(seed.encode()).digest()[0] % 2 else 'b'
        current_id = 'b' if candidate_id == 'a' else 'a'
        choices = {candidate_id: {'values': candidate['candidate_values'],
                                 'non_null_rows': candidate['candidate_non_null_rows']},
                   current_id: {'values': candidate['current_values'], 'non_null_rows': candidate['entity_rows']}}
        report['candidate_option'] = candidate_id
        messages = [{'role': 'system', 'content':
            'Compare two observed attributes from the SAME entity for the requested output_alias. '
            'Neither option is presumed correct. Choose the MORE PLAUSIBLE fit from the supplied values '
            'and question, or uncertain if neither is meaningfully supported or they tie. '
            'Numeric values may be valid for numeric properties; text alone is not proof. '
            'Judge only output_alias, not unchanged_outputs, which are already selected separately. '
            'Optional details can be sparse: real source NULLs are preserved, so completeness alone '
            'must not favor an irrelevant identifier over descriptive text. '
            'Return JSON only: choice (a, b, or uncertain), issue (one sentence). Do not generate SQL.'},
            {'role': 'user', 'content': json.dumps({'question': ctx.question,
                'output_alias': candidate['output_alias'], 'entity_rows': candidate['entity_rows'],
                'unchanged_outputs': candidate['unchanged_outputs'],
                'choices': {key: choices[key] for key in ('a', 'b')}}, ensure_ascii=False, default=str)}]
        try:
            response = self._chat(messages, max_tokens=300)
        except (requests.RequestException, RuntimeError) as exc:
            if isinstance(exc, RuntimeError) and not str(exc).startswith('OpenAI-compatible API error'):
                raise
            return {**report, 'outcome': 'transport_failure_kept', 'error_type': type(exc).__name__,
                    'usage': {'input_tokens': 0, 'output_tokens': 0, 'usage_known': False}}
        payload = _json_from_text(response['content'])
        report.update({'usage': response['usage'], 'choice': payload, 'outcome': 'kept'})
        if payload.get('choice') != candidate_id:
            return report
        ctx.execute_sql(candidate['sql'])
        if (ctx.last_success and not self._validation_error(ctx)
                and ctx.last_success['row_count'] == original['row_count']):
            report.update({'accepted': True, 'outcome': 'bounded_property_binding', 'payload': {
                'column_bindings': {candidate['output_alias']: candidate['source_table'] + '.' + candidate['candidate_column']}}})
            return report
        ctx.last_success, ctx.last_sql, ctx.last_error = original, old_sql, old_error
        return {**report, 'outcome': 'rejected_execution_or_grain'}

    def finalize_singular_grain(self, result: dict, *, question: str, datasource_specs,
                                required_columns, semantic_context: str = '') -> dict:
        from ..core.result_grain import singular_identity_candidate
        from ..core.semantic_guard import singular_extremum_requested
        data = result.get('query_result_data') or {}
        if (not self.config.fast_singular_grain or not result.get('success')
                or int(data.get('row_count') or 0) <= 1 or not result.get('last_sql')
                or not singular_extremum_requested(question)):
            return result
        ctx = CoreToolContext(question=question, datasource_specs=datasource_specs,
            required_columns=list(required_columns), semantic_context=semantic_context,
            preview_rows=self.config.preview_rows, sample_values=self.config.sample_values,
            semantic_contract_mode=self.config.semantic_contract_mode,
            semantic_observation_mode="review" if self.config.repair_policy_mode == "adaptive_evidence" else "off")
        candidate = singular_identity_candidate(question, result['last_sql'], self._schema_context(ctx), ctx.profile_samples)
        if not candidate:
            return result
        ctx.execute_sql(candidate['sql'])
        if not ctx.last_success or ctx.last_success['row_count'] != 1 or self._validation_error(ctx):
            return result
        return {**result, 'last_sql': ctx.last_success['sql'], 'query_result_data': {
            key: ctx.last_success[key] for key in ('data', 'columns', 'row_count')},
            'sql_history': [*(result.get('sql_history') or []), *ctx.sql_history],
            'semantic_review_history': [*(result.get('semantic_review_history') or []),
                {**candidate, 'original_sql': result['last_sql'], 'accepted': True,
                 'outcome': 'local_singular_grain', 'model_calls': 0}]}

    def finalize_descriptive_binding(self, result: dict, *, question: str, datasource_specs,
                                     required_columns, semantic_context: str = '') -> dict:
        from ..core.property_binding import property_binding_candidate
        from ..core.evidence_quality import name_tokens
        data = result.get('query_result_data') or {}
        if (not self.config.fast_descriptive_binding or not result.get('success') or not result.get('last_sql')
                or not data.get('data') or len(required_columns) < 3
                or not any(name_tokens(alias) & {'detail', 'description', 'address'} for alias in required_columns)):
            return result
        ctx = CoreToolContext(question=question, datasource_specs=datasource_specs,
            required_columns=list(required_columns), semantic_context=semantic_context,
            preview_rows=self.config.preview_rows, sample_values=self.config.sample_values,
            semantic_contract_mode=self.config.semantic_contract_mode,
            semantic_observation_mode="review" if self.config.repair_policy_mode == "adaptive_evidence" else "off")
        candidate = property_binding_candidate(result['last_sql'], self._schema_context(ctx), ctx.profile_samples)
        if not candidate:
            return result
        ctx.execute_sql(candidate['sql'])
        if (not ctx.last_success or self._validation_error(ctx)
                or ctx.last_success['row_count'] != data.get('row_count')):
            return result
        other = [column for column in data['columns'] if column != candidate['output_alias']]
        def unchanged(rows):
            return Counter(json.dumps({key: row.get(key) for key in other}, sort_keys=True, default=str) for row in rows)
        if unchanged(data['data']) != unchanged(ctx.last_success['data']):
            return result
        plan = dict(result.get('generation_plan') or {})
        bindings = dict(plan.get('column_bindings') or {})
        bindings[candidate['output_alias']] = candidate['source_table'] + '.' + candidate['candidate_column']
        return {**result, 'last_sql': ctx.last_success['sql'], 'query_result_data': {
            key: ctx.last_success[key] for key in ('data', 'columns', 'row_count')},
            'generation_plan': {**plan, 'column_bindings': bindings},
            'sql_history': [*(result.get('sql_history') or []), *ctx.sql_history],
            'semantic_review_history': [*(result.get('semantic_review_history') or []),
                {**candidate, 'accepted': True, 'outcome': 'local_descriptive_binding', 'model_calls': 0,
                 'original_sql': result['last_sql'], 'inference_kind': 'opt_in_descriptive_text_preference',
                 'semantic_certainty': 'heuristic_not_a_field_declaration'}]}

    def _needs_semantic_review(self, ctx: CoreToolContext) -> bool:
        schema = ctx.schema_payload()
        policy = planning_evidence_policy(ctx.question, ctx.required_columns,
                                          schema.get('tables') or [], schema.get('join_hints') or [])
        return any(reason in {'opaque_column_names', 'ambiguous_output_binding',
                              'unresolved_output_binding'} for reason in policy['reasons'])

    def _needs_evidence_checks(self, ctx: CoreToolContext) -> bool:
        if not self.config.fast_evidence_checks:
            return False
        return self._needs_semantic_review(ctx) or bool(re.search(
            r'\b(?:youngest|oldest|cheapest|most|least|fewest|highest|lowest|largest|smallest)\b',
            ctx.question, re.I))

    def _plan_semantics(self, ctx: CoreToolContext, schema: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
        def cell(value):
            return None if pd.api.types.is_scalar(value) and pd.isna(value) else str(value)[:80]
        examples = []
        for table, frame in ctx.profile_samples.items():
            positions = sorted({0, len(frame) - 1}) if len(frame) else []
            examples.append({'table': table, 'row_values_in_schema_column_order': [
                [cell(value) for value in frame.iloc[position].tolist()]
                for position in positions]})
        return self._chat([
            {'role': 'system', 'content': (
                'Plan data extraction before writing SQL. Identify the entity population, output fields, '
                'filter or aggregate fields, and relationships needed by the question. Compare plausible '
                'physical bindings using names, samples, formats and key roles. Distinguish a record\'s own '
                'identifier from a foreign key; anonymous labels may represent measures. Column-name '
                'similarity and coincident numeric ranges do not establish source authority. '
                'Return JSON only with sources (table-name list), outputs (objects with alias, table, column '
                'or expression), filters, joins, ranking_scope, evidence, uncertainties. Use listed physical '
                'names. Keep evidence under 120 words, describe uncertainty honestly, and do not write SQL.'
            )},
            {'role': 'user', 'content': json.dumps({
                'question': ctx.question, 'schema': schema,
                'join_candidates': evidence.get('join_candidates') or [],
                'relationship_observations': evidence.get('relationship_observations') or [],
                'output_candidates': evidence.get('column_candidates') or [],
                'aligned_rows': examples, 'example_scope': 'At most two prefix-sample rows, cells capped at 80 characters.',
                'observed_profiles': ctx.measured_profiles(),
            }, ensure_ascii=False, default=str)},
        ], max_tokens=max(1400, self.config.fast_max_output_tokens))

    @staticmethod
    def _valid_semantic_plan(plan: Dict[str, Any], schema: Dict[str, Any], required: Sequence[str]) -> bool:
        tables = {str(table.get('name')): {str(column.get('name')) for column in table.get('columns') or []}
                  for table in schema.get('tables') or []}
        sources, outputs = plan.get('sources'), plan.get('outputs')
        if not isinstance(sources, list) or not sources or any(not isinstance(name, str) or name not in tables for name in sources):
            return False
        if not isinstance(outputs, list) or not outputs:
            return False
        aliases = set()
        for item in outputs:
            if not isinstance(item, dict) or not isinstance(item.get('alias'), str):
                return False
            aliases.add(item['alias'])
            column, table = item.get('column'), item.get('table')
            if column and (not isinstance(column, str) or not isinstance(table, str)
                           or table not in tables or column not in tables[table]):
                return False
            if not column and (not isinstance(item.get('expression'), str) or not item['expression'].strip()):
                return False
        return set(required) <= aliases

    def _review_query(self, ctx: CoreToolContext, schema: Dict[str, Any], *,
                      diagnostics: Optional[List[Dict[str, Any]]] = None,
                      constrained: bool = False) -> Dict[str, Any]:
        profiles = []
        for profile in ctx.measured_profiles():
            profiles.append({'table': profile['table'], 'sample_rows': profile['sample_rows'],
                             'complete': profile['complete'], 'values': [
                [item['column'], item['non_null'], item['distinct'], item.get('numeric_range')]
                for item in profile['columns']]})
        original = ctx.last_success
        old_sql, old_error = ctx.last_sql, ctx.last_error
        preview = [{str(key): str(value)[:120] if isinstance(value, str) else value
                    for key, value in row.items()} for row in original['data'][:5]]
        review_messages = [
            {'role': 'system', 'content': (
                'Review SQL semantics using the question and observed data. Execution success alone '
                'does not establish correctness. Check entity membership, the roles of JOIN keys, '
                'filter/aggregate fields and output grain. A record ID is not necessarily the ID '
                'of the related entity. Anonymous labels carry no reliable semantic meaning. '
                'Require observed formats or documentation for key transformations; do not fit '
                'arbitrary arithmetic offsets just to make a join work. '
                'Return JSON with decision (keep or revise), a brief evidence-based issue, sql, '
                'selected_tables, column_bindings, join_keys and confidence. Keep valid SQL unless '
                'you can identify a specific error; preserve required output aliases.'
                + (' Correct only the supplied diagnostics. Preserve unrelated filters, grouping, '
                   'ordering, limits and DISTINCT. Never fabricate NULL. If field semantics cannot '
                   'be established, keep the answer and explicitly report uncertainty, not a guess.'
                   if constrained else '')
            )},
            {'role': 'user', 'content': json.dumps({
                'question': ctx.question, 'schema': schema, 'current_sql': original['sql'],
                'current_rows_preview': preview, 'current_row_count': original['row_count'],
                'measurement_columns': ['column', 'non_null', 'distinct', 'numeric_range'],
                'observed_profiles': profiles,
                **({'specific_diagnostics': diagnostics} if diagnostics else {}),
                **({'relationship_observations': self._grounded_evidence(ctx)['relationship_observations']}
                   if diagnostics else {}),
            }, ensure_ascii=False, default=str)},
        ]
        try:
            response = self._chat(review_messages, max_tokens=1800)
        except (requests.RequestException, RuntimeError) as exc:
            if isinstance(exc, RuntimeError) and not str(exc).startswith('OpenAI-compatible API error'):
                raise
            return {'accepted': False, 'outcome': 'transport_failure_kept',
                    'original_sql': original['sql'], 'proposed_sql': '',
                    'error_type': type(exc).__name__, 'error': str(exc)[:1000],
                    'usage': {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
                              'usage_known': False}}
        payload = _json_from_text(response['content'])
        sql = self._normalize_sql_aliases(str(payload.get('sql') or '').strip(), ctx.required_columns)
        report = {'usage': response['usage'], 'accepted': False, 'original_sql': original['sql'],
                  'proposed_sql': sql, 'decision': payload.get('decision'),
                  'issue': str(payload.get('issue') or '')[:1200], 'payload': payload}
        if diagnostics:
            report['trigger'] = diagnostics
        if payload.get('decision') != 'revise' or not sql or not payload.get('issue'):
            report['outcome'] = 'kept'
            return report
        if sql_fingerprint(sql) == sql_fingerprint(original['sql']):
            report['outcome'] = 'unchanged'
            return report
        if constrained:
            from ..core.semantic_guard import review_scope_violations
            violations = review_scope_violations(original['sql'], sql, diagnostics or [])
            if violations:
                return {**report, 'outcome': 'rejected_review_scope', 'violations': violations}
        result = json.loads(_tool_text(ctx.execute_sql(sql)))
        if result.get('success') and not self._validation_error(ctx):
            if constrained:
                from ..core.semantic_guard import diagnose_semantic_guard
                remaining = diagnose_semantic_guard(ctx.question, schema, ctx.last_success['sql'],
                                                      ctx.last_success['row_count'], ctx.profile_samples)
                triggered = {row['kind'] for row in diagnostics or []}
                remaining = [row for row in remaining if row['kind'] in triggered]
                if remaining:
                    ctx.last_success, ctx.last_sql, ctx.last_error = original, old_sql, old_error
                    return {**report, 'outcome': 'rejected_unresolved_diagnostics', 'remaining': remaining}
            report.update({'accepted': True, 'outcome': 'revised'})
        else:
            report['outcome'] = 'rejected_execution_or_contract'
            report['error'] = ctx.last_error or self._validation_error(ctx)
            ctx.last_success, ctx.last_sql, ctx.last_error = original, old_sql, old_error
        return report

    @staticmethod
    def _generation_plan(payload: Dict[str, Any]) -> Dict[str, Any]:
        return generation_plan(payload)

    def _contract_candidate(self, ctx, schema, payload, usage_history):
        from ..core.contract_candidates import apply_documented_edits, requirement_texts, review_reasons
        dialect = str(schema.get('sql_dialect') or 'duckdb')
        original = (ctx.last_success, ctx.last_sql, ctx.last_error)
        reasons = review_reasons(ctx.last_success['sql'], dialect=dialect)
        requirements = requirement_texts(ctx.question, ctx.semantic_context)
        if not reasons or not ctx.semantic_context.strip() or not requirements:
            return payload, None
        report = {'policy': 'documented_expression_review', 'review_requests': 1,
                  'selected': 'primary', 'accepted': False, 'trigger': reasons}
        messages = [
            {'role': 'system', 'content': (
                'Audit a read-only SQL query against explicit public requirements. Execution success '
                'does not establish semantic correctness. Check boundary cases, mapping precedence, '
                'NULL rules, normalized join keys versus original output values, and intermediate '
                'versus final population. Preserve correct logic. Never infer business rules from '
                'reference implementation or proposed SQL alone. Return JSON {"edits": []} when '
                'no specific contradiction is supported. Otherwise return at most two edits, each '
                'with before (one exact expression from the rendered SQL), after (one replacement '
                'expression), and requirement_quote (20-500 characters copied verbatim from public '
                'requirements). Keep aliases. Use the smallest uniquely occurring expression; do not '
                'rewrite a whole SELECT, add relations, or give an alternative without a requirement.')},
            {'role': 'user', 'content': json.dumps({
                'question': ctx.question, 'public_requirements': requirements,
                'schema': schema, 'sql': ctx.last_success['sql'],
                'row_count': ctx.last_success['row_count'], 'preview': ctx.last_success['data'][:3],
                'review_triggers': reasons,
            }, ensure_ascii=False, default=str)},
        ]
        try:
            response = self._chat(messages, max_tokens=900)
        except (RuntimeError, requests.RequestException) as exc:
            usage_history.append({'usage_known': False})
            return payload, {**report, 'outcome': 'comparison_unavailable_primary_retained',
                             'error_type': type(exc).__name__}
        usage_history.append(response['usage'])
        edits = _json_from_text(response['content']).get('edits')
        candidate, patch_report = apply_documented_edits(ctx.last_success['sql'], edits, requirements, dialect=dialect)
        report.update(patch_report)
        if not patch_report['accepted']:
            return payload, report
        ctx.execute_sql(candidate)
        if not ctx.last_success or self._validation_error(ctx):
            ctx.last_success, ctx.last_sql, ctx.last_error = original
            return payload, {**report, 'accepted': False, 'outcome': 'rejected_execution_or_contract'}
        report.update(selected='alternative', original_sql=original[0]['sql'], proposed_sql=candidate)
        return self._candidate_payload(payload, candidate), report

    @staticmethod
    def _candidate_payload(payload, sql):
        # SQL-only alternatives did not regenerate annotations for the new query.
        return {**payload, 'sql': sql, 'selected_tables': [], 'column_bindings': {},
                'join_keys': [], 'confidence': None, 'final_answer': ''}

    def _select_candidate(self, ctx, schema, messages, payload, usage_history):
        """Compare at most two generated queries; never use scores or external answers."""
        original = (ctx.last_success, ctx.last_sql, ctx.last_error)
        report = {'policy': 'bounded_public_evidence', 'candidates_executed': 1,
                  'selected': 'primary', 'review_requests': 0}
        alternative = payload.get('alternative_sql')
        rationale = str(payload.get('candidate_rationale') or payload.get('ambiguity') or '').strip()
        if not isinstance(alternative, str) or not rationale:
            report['outcome'] = 'missing_explicit_ambiguity'
            return payload, report
        alternative = self._normalize_sql_aliases(alternative.strip(), ctx.required_columns)
        dialect = str(schema.get('sql_dialect') or 'duckdb')
        if not alternative or sql_fingerprint(alternative, dialect) == sql_fingerprint(ctx.last_sql, dialect):
            report['outcome'] = 'duplicate_candidate'
            return payload, report
        primary_valid = bool(original[0]) and not (
            self.validate_result_repair and self._validation_error(ctx))
        ctx.execute_sql(alternative)
        secondary = (ctx.last_success, ctx.last_sql, ctx.last_error)
        report['candidates_executed'] = 2
        secondary_valid = bool(secondary[0]) and not (
            self.validate_result_repair and self._validation_error(ctx))
        report['execution_valid'] = {'primary': primary_valid, 'alternative': secondary_valid}
        selected, outcome = 'primary', 'primary_retained'
        if secondary_valid and not primary_valid:
            selected, outcome = 'alternative', 'only_executable_contract_valid_candidate'
        elif not secondary_valid:
            outcome = 'alternative_rejected_execution_or_contract'
        else:
            def serialization(state):
                return json.dumps({key: state[0][key] for key in ('columns', 'row_count', 'data')},
                                  ensure_ascii=False, default=str, sort_keys=True)
            if serialization(original) == serialization(secondary):
                outcome = 'equivalent_observed_results'
            else:
                candidates = []
                for label, state in [('primary', original), ('alternative', secondary)]:
                    result = state[0]
                    candidates.append({'candidate': label, 'sql': result['sql'],
                        'columns': result['columns'], 'row_count': result['row_count'],
                        'preview': result['data'][:3]})
                review = [*messages, {'role': 'user', 'content': (
                    'Choose between these two already executed read-only queries using ONLY the question, '
                    'public documentation and observed source evidence above. Execution success, larger row '
                    'counts and non-NULL results do not establish semantic correctness. Check population, '
                    'mapping precedence, aggregation grain, duplicate multiplicity, ordering and NULL rules. '
                    'Choose alternative only if you can cite a specific requirement or observation supporting '
                    'the difference; otherwise retain primary. Do not generate SQL or invent a reference answer. '
                    'Return JSON {"selected":"primary" or "alternative", "evidence":"brief justification"}.\n'
                    + json.dumps({'candidate_rationale': rationale[:600], 'candidates': candidates},
                                 ensure_ascii=False, default=str))}]
                report['review_requests'] = 1
                try:
                    response = self._chat(review, max_tokens=600)
                except (RuntimeError, requests.RequestException) as exc:
                    # The outer journal still accounts for failed HTTP attempts.
                    # A failed optional comparison must not erase an executable result.
                    usage_history.append({'usage_known': False})
                    report.update(outcome='comparison_unavailable_primary_retained',
                                  error_type=type(exc).__name__)
                    ctx.last_success, ctx.last_sql, ctx.last_error = original
                    return payload, report
                usage_history.append(response['usage'])
                decision = _json_from_text(response['content'])
                evidence = str(decision.get('evidence') or '').strip()
                if decision.get('selected') == 'alternative' and evidence:
                    selected = 'alternative'
                outcome = 'public_evidence_comparison'
                report['evidence'] = evidence[:1200]
        chosen = secondary if selected == 'alternative' else original
        ctx.last_success, ctx.last_sql, ctx.last_error = chosen
        report.update(selected=selected, outcome=outcome)
        if selected == 'alternative':
            payload = self._candidate_payload(payload, alternative)
        return payload, report

    def _schema_context(self, ctx: CoreToolContext) -> Dict[str, Any]:
        schema = ctx.schema_payload()
        packet = {
            "required_columns": list(ctx.required_columns),
            "tables": list(schema.get("tables") or []),
            "join_hints": list(schema.get("join_hints") or [])[:16],
            "semantic_context": str(schema.get("semantic_context") or ""),
            "sql_dialect": str(schema.get("sql_dialect") or "duckdb"),
            "instructions": [
                "Required columns are output aliases, not necessarily physical columns.",
                "Use only physical table and column names listed in tables.",
                "Infer dirty physical columns from dtype, sample values, and planning evidence.",
                "Compare join row coverage, uniqueness and meaning; distinct-value overlap alone is insufficient.",
                "When semantic_context is supplied, treat it as user-provided data documentation; do not invent rules beyond it.",
            ],
        }
        if any(column.get('observed_integer_sequence') for table in packet['tables'] for column in table.get('columns') or []):
            packet['instructions'].append(
                'An observed consecutive unique integer sequence can be a record counter. '
                'For filters or aggregates, distinguish identifiers from the requested measure; '
                'anonymous labels and plausible numeric ranges alone do not establish a measure\'s meaning.')
        if any(column.get('observed_boolean_domain') for table in packet['tables'] for column in table.get('columns') or []):
            packet['instructions'].append(
                'Boolean domain counts cover observed loaded rows only. NULL is not FALSE: "= FALSE" '
                'would discard NULL rows. Check the documented inclusion/exclusion rule before choosing '
                'a Boolean predicate; do not silently treat missing flags as false or true.')
        if self._use_grounded_evidence(ctx):
            packet.pop('join_hints', None)
            packet['instructions'].extend([
                'Relationship observations are sampled possibilities, not declared foreign keys. '
                'Shared ID numbers alone do not prove that two entities are related.',
                'Preserve association tables required by the question; directly joining two '
                'entity IDs can lose the actual membership relationship.',
                'Do not prefer a readable-looking copy if its keys cannot be related using '
                'observed values or documented rules. Never fit arbitrary arithmetic offsets '
                'to make two independent identifier domains match.',
            ])
        if self._needs_evidence_checks(ctx):
            profiles = {table['table']: table for table in ctx.measured_profiles()}
            tables = []
            for table in packet['tables']:
                profile = profiles.get(table['name']) or {}
                columns = {row['column']: row for row in profile.get('columns') or []}
                enriched = []
                for column in table['columns']:
                    copy = dict(column)
                    if re.fullmatch(r'(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+|extra[_-]?\d+)',
                                    column['name'], re.I):
                        observed = columns.get(column['name']) or {}
                        copy['observed'] = {key: observed[key] for key in ('non_null', 'distinct', 'numeric_range')
                                            if key in observed}
                    enriched.append(copy)
                tables.append({**table, 'columns': enriched, 'observation_scope': {
                    key: profile[key] for key in ('sample_rows', 'complete') if key in profile}})
            packet['tables'] = tables
            packet['instructions'].append(
                'Counts and ranges are observations, not field labels. Explain the requested measure '
                'versus competing IDs or measures. An anonymous all-null field has unknown meaning; '
                'do not replace unavailable data with an unrelated nonnull column or invented values.')
        if self.config.fast_column_alignment:
            from ..core.column_alignment import aligned_column_hypotheses
            from ..core.evidence_quality import named_query_dependencies
            hypotheses = aligned_column_hypotheses(ctx.profile_samples, ctx.question,
                row_counts={table['name']: table.get('rows') for table in packet['tables']})
            if hypotheses:
                by_column = {(row['table'], row['physical_column']): row for row in hypotheses}
                packet['tables'] = [{**table, 'columns': [{**column, **({
                    'alignment_label_hypothesis': {
                        key: by_column[(table['name'], column['name'])][key] for key in (
                            'candidate_label', 'label_source_table', 'aligned_records', 'comparison', 'record_anchor')}
                } if (table['name'], column['name']) in by_column else {})}
                    for column in table['columns']]} for table in packet['tables']]
                packet['instructions'].append(
                    'Column alignment uses shared unique text (optionally with a uniform text decoration), '
                    'or numeric record anchors corroborated '
                    'by at least three independent attribute patterns, from this input only. '
                    'Candidate labels are not declarations. A constant difference between copies is '
                    'not an authorized conversion: use the physical values of the chosen connected source. '
                    'Equal complete categorical multisets supply tentative labels only; their aligned_records '
                    'is zero because they establish neither per-record identity nor a foreign key.')
                output_options = []
                observations = self._grounded_evidence(ctx)['relationship_observations']
                columns = {(table['name'], col['name']): col for table in packet['tables'] for col in table['columns']}
                from ..core.evidence_quality import name_tokens
                def role(table, column):
                    col = columns.get((table, column)) or {}
                    return name_tokens((col.get('alignment_label_hypothesis') or {}).get('candidate_label') or column)
                for alias in ctx.required_columns:
                    if not any(name_tokens(row['candidate_label']) == name_tokens(alias) for row in hypotheses):
                        continue
                    options = []
                    for (table, column), col in columns.items():
                        inferred = col.get('alignment_label_hypothesis') or {}
                        if name_tokens(inferred.get('candidate_label') or column) != name_tokens(alias):
                            continue
                        paths = []
                        for edge in observations:
                            left, right = role(edge['left'], edge['left_column']), role(edge['right'], edge['right_column'])
                            if table not in {edge['left'], edge['right']} or left != right or not (
                                    left & {'id', 'key', 'identifier'} and left - {'id', 'key', 'identifier'}):
                                continue
                            coverage = edge['coverage']
                            if ((coverage.get('left_unique') and coverage.get('left_complete') and coverage['right'] == 1)
                                    or (coverage.get('right_unique') and coverage.get('right_complete') and coverage['left'] == 1)):
                                paths.append({key: edge[key] for key in ('left', 'left_column', 'right', 'right_column',
                                             'normalization_sql') if key in edge})
                        options.append({'table': table, 'column': column,
                            'label_basis': 'record_alignment' if inferred else 'physical_name',
                            'values': list(col.get('sample_values') or [])[:2], 'observed_role_paths': paths[:2]})
                    output_options.append({'output_alias': alias, 'candidates': options[:4]})
                if output_options:
                    packet['output_label_candidates'] = output_options[:4]
                    packet['instructions'].append(
                        'Output-label candidates do not select an authoritative source. Bind the requested '
                        'property in a source connected by the actual entity relationships; do not add an '
                        'unrelated copy solely to obtain a physical column whose spelling matches an output alias.')
            indexed = {idx: {'table': table['name'], 'columns': [col['name'] for col in table['columns']]}
                       for idx, table in enumerate(packet['tables'])}
            dependencies = named_query_dependencies(ctx.question, indexed, ctx.required_columns)
            if dependencies:
                packet['question_term_sources'] = [{
                    'term': row['label'], 'tables': [indexed[idx]['table'] for idx in row['providers']]
                } for row in dependencies]
                packet['instructions'].append(
                    'Question-term sources are lexical observations, not a mandatory query plan. '
                    'Check the requested entity population rather than assuming every record with a Name belongs to it.')
        return packet

    def _planning_evidence(self, ctx: CoreToolContext) -> Dict[str, Any]:
        mode = str(self.config.fast_context_mode or "adaptive").strip().lower()
        if mode == "off":
            return {}
        if mode == "measured":
            return self._measured_evidence(ctx)
        if self._use_grounded_evidence(ctx):
            return self._grounded_evidence(ctx)

        schema_payload = ctx.schema_payload()
        tables = [
            table
            for table in (schema_payload.get("tables") or [])
            if isinstance(table, dict)
        ]
        policy = planning_evidence_policy(
            ctx.question, ctx.required_columns, tables,
            schema_payload.get("join_hints") or [], mode,
        )
        packet = compact_planning_evidence(ctx.prepare_query_context(policy["aspects"]), policy)
        if mode in {'candidates', 'format_adaptive'}:
            packet.pop('recommended_plan', None)
        return packet

    def _use_grounded_evidence(self, ctx: CoreToolContext) -> bool:
        if self.config.fast_context_mode == 'grounded':
            return True
        if self.config.fast_context_mode != 'format_adaptive':
            return False
        self._grounded_evidence(ctx)
        return ctx.grounded_format_bridge_supported

    @staticmethod
    def _grounded_evidence(ctx: CoreToolContext) -> Dict[str, Any]:
        from ..core.grounded_evidence import relationship_observations, has_supported_format_bridge
        from ..tools.core_tools import _cross_datasource_join_candidates

        if ctx.grounded_evidence_cache is not None:
            return ctx.grounded_evidence_cache
        schema = ctx.schema_payload()
        counts = {table['name']: table['rows'] for table in schema['tables'] if 'rows' in table}
        indexed = dict(enumerate(ctx.profile_samples.items()))
        candidates = _cross_datasource_join_candidates(indexed, sample_values=2,
            dialect=str(schema.get('sql_dialect') or 'duckdb'), candidate_limit=None,
            source_row_counts={idx: counts[name] for idx, (name, _) in indexed.items() if name in counts})
        all_candidates = [row for rows in candidates.values() for row in rows]
        ctx.grounded_format_bridge_supported = has_supported_format_bridge(all_candidates)
        opaque = {table['name']: {column['name'] for column in table.get('columns') or []
            if re.fullmatch(r'(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+|extra[_-]?\d+)',
                            column['name'], re.I)} for table in schema['tables']}
        profiles = []
        for table in ctx.measured_profiles():
            columns = [column for column in table['columns']
                       if column['column'] in opaque.get(table['table'], set())]
            if columns:
                profiles.append({**table, 'columns': columns})
        ctx.grounded_evidence_cache = {
            'basis': 'Bounded observations only; no selected source, semantic labels, or probability scores.',
            'column_observations': profiles,
            'relationship_observations': relationship_observations(
                all_candidates, preserve_format_bridges=True),
            'scope': 'Full schema is available. Samples can support or contradict a relationship '
                     'but cannot establish entity identity or the meaning of an anonymous measure.',
        }
        return ctx.grounded_evidence_cache

    @staticmethod
    def _measured_evidence(ctx: CoreToolContext) -> Dict[str, Any]:
        from ..tools.core_tools import _cross_datasource_join_candidates

        frames = ctx.profile_samples
        indexed = dict(enumerate(frames.items()))
        counts = {table['name']: table['rows'] for table in ctx.schema_payload()['tables'] if 'rows' in table}
        relationships = _cross_datasource_join_candidates(indexed, sample_values=2,
            dialect=str(ctx.schema_payload().get('sql_dialect') or 'duckdb'),
            source_row_counts={idx: counts[name] for idx, (name, _) in indexed.items() if name in counts})
        candidates = {}
        for rows in relationships.values():
            for row in rows:
                key = (row['left'], row['left_column'], row['right'], row['right_column'])
                candidates[key] = {name: row[name] for name in (
                    'left', 'left_column', 'right', 'right_column', 'coverage', 'requires_normalization',
                ) if name in row}
        return {
            'basis': 'Observed samples, not semantic labels or a recommended source. '
                     'Anonymous column names do not establish identifier or measure roles. '
                     'A join candidate is not proof of a relationship. Only normalize keys using '
                     'observed formats or documented rules, not fitted arithmetic offsets.',
            'tables': ctx.measured_profiles(),
            'join_candidates': [candidates[key] for key in sorted(candidates)][:12],
        }

    @staticmethod
    def _normalize_sql_aliases(
        sql: str,
        required_columns: Sequence[str],
    ) -> str:
        normalized = str(sql or "")
        for column in required_columns:
            alias = str(column or "").strip()
            if not alias or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
                continue
            quoted = '"' + alias.replace('"', '""') + '"'
            normalized = re.sub(
                rf"(?i)\bAS\s+{re.escape(alias)}(?=\s+FROM\b)",
                f"AS {quoted}",
                normalized,
            )
        return normalized

    def _chat(self, messages: List[Dict[str, str]], *, max_tokens: int = 1200) -> Dict[str, Any]:
        api_key = self.api_key or os.getenv("OPENAI_API_KEY") or os.getenv("EVAL_API_KEY")
        if not api_key:
            raise RuntimeError("OpenAI-compatible backend requires OPENAI_API_KEY or EVAL_API_KEY.")
        api_base = (self.api_base or os.getenv("OPENAI_API_BASE") or os.getenv("EVAL_API_BASE") or "").rstrip("/")
        if not api_base:
            raise RuntimeError("OpenAI-compatible backend requires OPENAI_API_BASE or EVAL_API_BASE.")
        def request_body(outgoing, output_limit):
            response = requests.post(
                api_base + "/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": self.config.model_name,
                    "messages": outgoing,
                    "temperature": 0,
                    "max_tokens": output_limit,
                    "response_format": {"type": "json_object"},
                },
                timeout=(15, self.config.fast_request_timeout_seconds),
            )
            if response.status_code >= 400:
                raise RuntimeError(f"OpenAI-compatible API error {response.status_code}: {response.text[:300]}")
            return response.json()

        parsed, normalized = request_json_completion(request_body, messages, max_tokens=max_tokens,
            retry_max_tokens=getattr(self.config, 'format_retry_max_output_tokens', None),
            allow_eof_object_closure=getattr(self.config, 'allow_eof_object_closure', False))
        usage = normalized['usage']
        input_tokens = usage['input_tokens']
        output_tokens = usage['output_tokens']
        return {
            "content": (json.dumps(parsed, ensure_ascii=False) if usage.get('json_object_closures')
                        else normalized['content'].strip()),
            "finish_reason": normalized['finish_reason'],
            "usage": {
                **usage,
                "model_requests": normalized['protocol_attempts'],
                "cost": _usage_cost(self.config.model_name, input_tokens, output_tokens),
            },
        }

    def _sum_usage(self, rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        input_tokens = sum(int(row.get("input_tokens") or 0) for row in rows)
        output_tokens = sum(int(row.get("output_tokens") or 0) for row in rows)
        return {
            "llm_input_tokens": input_tokens,
            "llm_output_tokens": output_tokens,
            "llm_total_tokens": sum(int(row.get("total_tokens") or 0) for row in rows) or input_tokens + output_tokens,
            "cost": round(sum(float(row.get("cost") or 0.0) for row in rows), 8),
            "sdk_duration_ms": 0,
            "sdk_num_turns": sum(row.get('model_requests', 1) for row in rows),
            "llm_usage_complete": all(row.get('usage_known', True) for row in rows),
        }

    def _validation_error(self, ctx: CoreToolContext) -> str:
        if not ctx.last_success:
            return ""
        row_count = int(ctx.last_success.get("row_count") or 0)
        columns = [str(c) for c in ctx.last_success.get("columns") or []]
        required = [str(c) for c in ctx.required_columns or []]
        missing = [col for col in required if col not in columns]
        if missing:
            return (
                "The SQL executed, but the output columns do not match required_columns. "
                f"Missing required output columns: {missing}. Current columns: {columns}. "
                "Use SELECT expressions with AS aliases matching required_columns exactly."
            )
        if row_count == 0:
            return (
                "The SQL executed but returned zero rows. Reconsider datasource choice, join keys, "
                "filter values, and whether a UNION across similar tables is needed. "
                "Prefer joins/filters supported by sample_values."
            )
        return ""

    @staticmethod
    def _system_prompt(sql_dialect: str = "duckdb", *, evidence_checks: bool = False,
                       candidate_mode: bool = False) -> str:
        dialect = (
            "PostgreSQL"
            if str(sql_dialect).strip().lower() == "postgres"
            else "DuckDB"
        )
        return (
            "You are the fast SQL generation stage of a data extraction system. "
            "Use only physical table and column names in the provided schema JSON. "
            "Never treat a required output alias as a physical column unless it is listed. "
            "For dirty names such as k0, col_12, field_7, or extra_9, infer bindings from "
            "dtype, sample values, and deterministic planning evidence. "
            "Prefer value-backed join evidence over natural-looking names. "
            + SQL_GENERATION_GUIDANCE + " "
            f"Generate one read-only {dialect}-compatible SELECT or WITH query. "
            "The final SELECT must expose every required column using AS; quote aliases "
            "that are not simple SQL identifiers. "
            "Return JSON only with keys success, selected_tables, column_bindings, "
            "join_keys, " + ("evidence_check, " if evidence_checks else "") +
            ("alternative_sql, candidate_rationale, " if candidate_mode else "") +
            "sql, confidence, final_answer. selected_tables must be an array of table names; "
            "column_bindings must be an object mapping each output alias to its physical table.column; "
            "join_keys must be an array of the key equalities used. "
            "Include only fields used by this query; do not echo the schema or planning evidence. "
            + (
                'Before sql, write evidence_check with four brief strings: population, measure_binding, '
                'relationship_roles, answer_grain. Keep their combined explanation within 80 words. '
                'Check whether the requested subset needs a membership relation, whether a candidate '
                'key is an own-record ID or the related entity ID, and whether a singular extremum '
                'returns one entity or all ties. Use the observations, not an assumed numeric scale. '
                'Then write the SQL consistent with these checks. Keep final_answer to one sentence.'
                if evidence_checks else
                ("Keep final_answer to one short sentence. For complex SQL, include a complete second "
                 "construction in alternative_sql and one brief candidate_rationale. Both queries must "
                 "implement the same documented task. Omit the extra SQL for simple queries only."
                 if candidate_mode else
                 "Keep final_answer to one short sentence; omit reasoning and alternative plans.")
            )
        )
