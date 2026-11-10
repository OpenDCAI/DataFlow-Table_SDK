"""Low-latency SQL generation with conditional Claude SDK repair."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Sequence

from ..config import ExtractionConfig
from .openai_sql_agent import OpenAISQLAgent
from .repair_agent import ClaudeRepairAgent
from .sql_agent import ClaudeSQLAgent


@dataclass
class HybridSQLAgent:
    """Run direct generation, optionally one grounded repair, then SDK escalation."""

    config: ExtractionConfig
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    fast_model_name: Optional[str] = None
    repair_tool_policy: str = "repair_specialist"
    fast_agent: Optional[Any] = field(default=None, repr=False)
    repair_agent: Optional[Any] = field(default=None, repr=False)
    image_agent: Optional[Any] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        target_model = (
            self.fast_model_name
            or self.config.cost_model_name
            or self.config.model_name
        )
        if self.fast_agent is None:
            fast_config = replace(
                self.config,
                model_name=target_model,
                cost_model_name=target_model,
                max_turns=2 if self.config.fast_candidate_mode == 'adaptive' else 1,
            )
            self.fast_agent = OpenAISQLAgent(
                fast_config,
                api_base=self.api_base,
                api_key=self.api_key,
                validate_result_repair=False,
            )
        if self.repair_agent is None:
            repair_config = replace(
                self.config,
                cost_model_name=target_model,
                tool_policy=self.repair_tool_policy,
            )
            repair_mode = str(
                repair_config.repair_mode or "legacy"
            ).strip().lower()
            if repair_mode == "evidence_v2":
                self.repair_agent = ClaudeRepairAgent(repair_config)
            elif repair_mode == "legacy":
                self.repair_agent = ClaudeSQLAgent(repair_config)
            else:
                raise ValueError(
                    "Unsupported repair mode "
                    f"{repair_config.repair_mode!r}; expected "
                    "'legacy' or 'evidence_v2'."
                )
        if self.image_agent is None:
            image_config = replace(
                self.config,
                tool_policy="image_extraction",
            )
            self.image_agent = ClaudeSQLAgent(image_config)

    async def run(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        required_columns: Optional[Sequence[str]] = None,
        semantic_context: str = "",
        level: str = "",
        output_contract_mode: str = "enforce",
    ) -> Dict[str, Any]:
        required = [str(column) for column in (required_columns or [])]
        if self._has_image_datasource(datasource_specs):
            return await self._run_image_path(
                question=question,
                datasource_specs=datasource_specs,
                required_columns=required,
                semantic_context=semantic_context,
                level=level,
            )

        fast_started = time.perf_counter()
        fast_result = await asyncio.to_thread(
            self.fast_agent.run,
            question=question,
            datasource_specs=datasource_specs,
            required_columns=required,
            semantic_context=semantic_context,
        )
        # ── Multi-turn SQL refinement loop ──────────────────────────────
        # A single-shot SQL guess has no error-correction opportunity (a
        # measured failure mode: wrong table/filter silently returns plausible
        # rows). When the result is rejected, feed the previous SQL + result
        # preview + rejection reasons back into the generator and retry, so
        # the model can see what its query actually produced.
        retry_budget = max(0, int(getattr(self.config, "fast_retry_rounds", 2)))
        alignment_checked = False
        while retry_budget > 0:
            fast_result.update(
                self._semantic_risk(
                    fast_result,
                    question=question,
                    required_columns=required,
                    datasource_count=len(datasource_specs),
                )
            )
            trial_reasons = self._rejection_reasons(fast_result, required)
            if not trial_reasons and not alignment_checked:
                # Shape-valid results can still be semantically wrong (wrong
                # table/filter/unit). One lightweight alignment check: does the
                # row/column shape plausibly match what the question asks?
                # It cannot verify values, but catches "full table dump" or
                # "wrong granularity" answers that pass shape validation.
                alignment_checked = True
                misaligned = self._shape_alignment_reasons(
                    fast_result, question=question
                )
                if misaligned:
                    trial_reasons = misaligned
            if not trial_reasons:
                break
            retry_budget -= 1
            retry_feedback = self._repair_context(fast_result, trial_reasons)
            retry_result = await asyncio.to_thread(
                self.fast_agent.run,
                question=(
                    f"{question}\n\n[Previous attempt rejected]\n"
                    f"reasons: {', '.join(trial_reasons)}\n"
                    f"previous SQL:\n{retry_feedback.get('previous_sql') or '(none)'}\n"
                    f"result columns: {retry_feedback.get('result_columns')}\n"
                    f"result row count: {retry_feedback.get('result_row_count')}\n"
                    f"result preview: {retry_feedback.get('result_preview')}\n"
                    "Rewrite the SQL to fix these issues. The result must answer "
                    "the ORIGINAL question above, not the preview."
                ),
                datasource_specs=datasource_specs,
                required_columns=required,
                semantic_context=semantic_context,
            )
            if isinstance(retry_result, dict):
                retry_result.setdefault("sql_history", []).extend(
                    f"retry-{retry_budget}: " + str(item)
                    for item in (fast_result.get("sql_history") or [])[-1:]
                )
                fast_result = retry_result

        # Postprocessors can change SQL and output shape. In the opt-in policy
        # their result must reach the same review gate, not bypass it at return.
        if self.config.repair_policy_mode == "adaptive_evidence":
            fast_result = await self._finalize_precision_guard(
                fast_result, question, datasource_specs, required, semantic_context)

        fast_duration_ms = int((time.perf_counter() - fast_started) * 1000)
        fast_result.update(
            self._semantic_risk(
                fast_result,
                question=question,
                required_columns=required,
                datasource_count=len(datasource_specs),
            )
        )
        escalation_reasons = self._rejection_reasons(fast_result, required)
        if self.config.repair_policy_mode == "adaptive_evidence" and fast_result.get("success"):
            from ..core.repair_policy import public_result_checks
            public_reasons, checks = public_result_checks(fast_result, semantic_context, contract_mode=output_contract_mode)
            fast_result["repair_public_checks"] = checks
            escalation_reasons.extend(public_reasons)
            from ..core.semantic_observations import activity_review_reasons
            escalation_reasons.extend(activity_review_reasons(fast_result))
        if (
            not escalation_reasons
            and self.config.repair_high_risk_gate
            and fast_result["semantic_risk_level"] == "high"
        ):
            escalation_reasons = [
                "high_semantic_risk",
                *[
                    "semantic_risk:" + signal
                    for signal in fast_result["semantic_risk_signals"]
                ],
            ]
            fast_result["semantic_risk_gate_triggered"] = True

        if not escalation_reasons:
            combined = self._combine_result(
                selected=fast_result,
                fast_result=fast_result,
                repair_result=None,
                escalation_reasons=[],
                fast_duration_ms=fast_duration_ms,
                repair_duration_ms=0,
                selected_phase="fast",
            )
            if self.config.repair_policy_mode == "adaptive_evidence":
                return combined
            return await self._finalize_precision_guard(combined, question, datasource_specs,
                                                         required, semantic_context)

        repair_context = self._repair_context(fast_result, escalation_reasons)
        repair_context["output_contract_mode"] = output_contract_mode
        repair_started = time.perf_counter()
        repair_kwargs = {
            "question": question,
            "datasource_specs": datasource_specs,
            "required_columns": required,
            "level": level,
            "repair_context": repair_context,
            "semantic_context": semantic_context,
        }
        if getattr(self.repair_agent, "supports_evidence_repair", False):
            repair_kwargs.update(
                {
                    "fast_result": fast_result,
                    "escalation_reasons": escalation_reasons,
                    "semantic_context": semantic_context,
                }
            )
        repair_result = await self.repair_agent.run(**repair_kwargs)
        if self.config.fast_role_bridge:
            role_checker = OpenAISQLAgent(self.config)
            repair_result = await asyncio.to_thread(role_checker.finalize_record_roles, repair_result,
                question=question, datasource_specs=datasource_specs, required_columns=required,
                semantic_context=semantic_context)
        if self.config.repair_policy_mode == "adaptive_evidence":
            repair_result = await self._finalize_precision_guard(
                repair_result, question, datasource_specs, required, semantic_context)
        repair_duration_ms = int((time.perf_counter() - repair_started) * 1000)
        repair_result.update(
            self._semantic_risk(
                repair_result,
                question=question,
                required_columns=required,
                datasource_count=len(datasource_specs),
            )
        )
        repair_rejection_reasons = self._rejection_reasons(repair_result, required)
        if self.config.repair_policy_mode == "adaptive_evidence" and repair_result.get("success"):
            from ..core.repair_policy import public_result_checks
            public_reasons, checks = public_result_checks(repair_result, semantic_context, contract_mode=output_contract_mode)
            repair_result["repair_public_checks"] = checks
            repair_rejection_reasons.extend(public_reasons)
            from ..core.semantic_observations import activity_review_reasons
            repair_rejection_reasons.extend(activity_review_reasons(repair_result))
            if repair_result.get("empty_result_reviewed"):
                repair_rejection_reasons = [reason for reason in repair_rejection_reasons if reason != "empty_result"]
        high_risk_audit = "high_semantic_risk" in escalation_reasons

        if high_risk_audit and (
            repair_rejection_reasons
            or int(repair_result.get("semantic_risk_score") or 0)
            >= int(fast_result.get("semantic_risk_score") or 0)
        ):
            selected = fast_result
            selected_phase = "fast"
            if not repair_rejection_reasons:
                repair_rejection_reasons = [
                    "repair_did_not_lower_semantic_risk"
                ]
        elif repair_rejection_reasons:
            selected = dict(repair_result)
            selected["success"] = False
            selected["error"] = self._combined_failure_message(
                selected.get("error"),
                repair_rejection_reasons,
            )
            selected_phase = "none"
        else:
            selected = repair_result
            selected_phase = "repair"

        combined = self._combine_result(
            selected=selected,
            fast_result=fast_result,
            repair_result=repair_result,
            escalation_reasons=escalation_reasons,
            fast_duration_ms=fast_duration_ms,
            repair_duration_ms=repair_duration_ms,
            selected_phase=selected_phase,
            repair_rejection_reasons=repair_rejection_reasons,
        )
        if self.config.repair_policy_mode == "adaptive_evidence":
            return combined
        return await self._finalize_precision_guard(combined, question, datasource_specs,
                                                     required, semantic_context)

    async def _finalize_precision_guard(self, result, question, datasource_specs, required, semantic_context):
        if not (self.config.fast_precision_review or self.config.fast_singular_grain or self.config.fast_descriptive_binding):
            return result
        started = time.perf_counter()
        checker = OpenAISQLAgent(self.config, api_base=self.api_base, api_key=self.api_key)
        result = await asyncio.to_thread(checker.finalize_singular_grain, result,
            question=question, datasource_specs=datasource_specs, required_columns=required,
            semantic_context=semantic_context)
        result = await asyncio.to_thread(checker.finalize_descriptive_binding, result,
            question=question, datasource_specs=datasource_specs, required_columns=required,
            semantic_context=semantic_context)
        result = await asyncio.to_thread(checker.finalize_semantic_guard, result,
            question=question, datasource_specs=datasource_specs, required_columns=required,
            semantic_context=semantic_context)
        result['semantic_guard_duration_ms'] = int((time.perf_counter() - started) * 1000)
        return result

    @staticmethod
    def _semantic_risk(
        result: Dict[str, Any],
        *,
        question: str,
        required_columns: Sequence[str],
        datasource_count: int,
    ) -> Dict[str, Any]:
        signals: List[str] = []
        score = 0

        def add(signal: str, weight: int) -> None:
            nonlocal score
            if signal not in signals:
                signals.append(signal)
                score += weight

        plan = dict(result.get("generation_plan") or {})
        confidence = plan.get("confidence")
        normalized_confidence = str(confidence or "").strip().lower()
        try:
            numeric_confidence = float(confidence)
        except (TypeError, ValueError):
            numeric_confidence = None
        if normalized_confidence in {"low", "uncertain"} or (
            numeric_confidence is not None and numeric_confidence < 0.5
        ):
            add("low_model_confidence", 2)
        elif normalized_confidence in {"medium", "moderate"} or (
            numeric_confidence is not None and numeric_confidence < 0.75
        ):
            add("medium_model_confidence", 1)

        sql = str(result.get("last_sql") or "")
        sql_lower = sql.lower()
        question_lower = str(question or "").lower()
        selected_tables = list(plan.get("selected_tables") or [])
        join_keys = list(plan.get("join_keys") or [])
        if " join " in f" {sql_lower} " and not join_keys:
            add("join_without_reported_evidence", 2)
        if datasource_count > 3 and not selected_tables:
            add("crowded_schema_without_selected_tables", 2)

        query_data = result.get("query_result_data") or {}
        rows = [
            row
            for row in (query_data.get("data") or [])
            if isinstance(row, dict)
        ]
        if rows:
            values = [value for row in rows for value in row.values()]
            if values and all(_is_nullish(value) for value in values):
                add("all_result_values_null", 3)
            for column in required_columns:
                present_values = [
                    row.get(column)
                    for row in rows
                    if column in row
                ]
                if present_values and all(
                    _is_nullish(value) for value in present_values
                ):
                    add(
                        "required_column_all_null:" + str(column),
                        3,
                    )

        aggregation_intent = any(
            marker in question_lower
            for marker in (
                "total",
                "count",
                "average",
                "maximum",
                "minimum",
                "highest",
                "lowest",
                "most",
                "least",
                "总额",
                "总数",
                "平均",
                "最高",
                "最低",
                "最多",
                "最少",
            )
        )
        query_has_aggregate_shape = bool(
            re.search(r"\b(sum|count|avg|max|min)\s*\(", sql_lower)
            or (
                " order by " in f" {sql_lower} "
                and re.search(r"\blimit\s+\d+", sql_lower)
            )
        )
        if aggregation_intent and not query_has_aggregate_shape:
            add("question_intent_not_reflected_in_sql", 2)

        distinct_intent = any(
            marker in question_lower
            for marker in ("distinct", "unique", "不重复", "唯一", "去重")
        )
        if distinct_intent and rows:
            fingerprints = [
                tuple(sorted((str(key), repr(value)) for key, value in row.items()))
                for row in rows
            ]
            if len(fingerprints) != len(set(fingerprints)):
                add("duplicate_rows_for_distinct_intent", 2)

        level = "high" if score >= 3 else "medium" if score else "low"
        return {
            "semantic_risk_level": level,
            "semantic_risk_score": score,
            "semantic_risk_signals": signals,
            "semantic_risk_gate_triggered": bool(
                result.get("semantic_risk_gate_triggered")
            ),
        }

    @staticmethod
    def _has_image_datasource(
        datasource_specs: Sequence[Dict[str, Any]],
    ) -> bool:
        return any(
            str(spec.get("type") or "").strip().lower() == "image"
            for spec in datasource_specs
        )

    async def _run_image_path(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        required_columns: Sequence[str],
        semantic_context: str = "",
        level: str,
    ) -> Dict[str, Any]:
        if not self.config.enable_image_tools:
            return {
                "success": False,
                "final_answer": "",
                "last_sql": "",
                "query_result_data": None,
                "error": "Image extraction tools are disabled.",
                "sql_history": [],
                "tool_call_history": [],
                "semantic_judge_history": [],
                "llm_usage_history": [],
                "llm_input_tokens": 0,
                "llm_output_tokens": 0,
                "llm_total_tokens": 0,
                "cost": 0.0,
                "sdk_num_turns": 0,
                "sdk_duration_ms": 0,
                "resolved_tool_policy": "hybrid_image_disabled",
                "hybrid_metrics": {
                    "escalated": False,
                    "escalation_reasons": [],
                    "repair_rejection_reasons": [],
                    "selected_phase": "image",
                    "image_duration_ms": 0,
                    "fast_duration_ms": 0,
                    "repair_duration_ms": 0,
                    "fast_success": None,
                    "repair_success": None,
                },
            }

        started = time.perf_counter()
        image_result = await self.image_agent.run(
            question=question,
            datasource_specs=datasource_specs,
            required_columns=list(required_columns),
            semantic_context=semantic_context,
            level=level,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        combined = dict(image_result)
        combined["resolved_tool_policy"] = (
            "hybrid_image:"
            + str(
                image_result.get("resolved_tool_policy")
                or "image_extraction"
            )
        )
        combined["repair_trigger_reason"] = []
        combined["repair_selected_source"] = "none"
        combined["repair_recovery_status"] = "not_triggered"
        combined["hybrid_metrics"] = {
            "escalated": False,
            "escalation_reasons": [],
            "repair_rejection_reasons": [],
            "selected_phase": "image",
            "image_duration_ms": duration_ms,
            "fast_duration_ms": 0,
            "repair_duration_ms": 0,
            "fast_success": None,
            "repair_success": None,
            "image_success": bool(image_result.get("success")),
            "fast_input_tokens": 0,
            "repair_input_tokens": 0,
            "fast_output_tokens": 0,
            "repair_output_tokens": 0,
            "fast_cost": 0.0,
            "repair_cost": 0.0,
            "repair_mode": str(
                self.config.repair_mode or "legacy"
            ).strip().lower(),
        }
        return combined

    @staticmethod
    def _shape_alignment_reasons(
        result: Dict[str, Any], *, question: str
    ) -> List[str]:
        """Flag shape-vs-question mismatches that pass basic validation.

        Heuristics only — this never verifies values, it catches gross
        misalignment: a question asking for one aggregate number answered
        with a wide table dump, or "list all records" answered with one row.
        """
        query_data = result.get("query_result_data")
        if not isinstance(query_data, dict):
            return []
        rows = int(query_data.get("row_count") or 0)
        columns = list(query_data.get("columns") or [])
        reasons: List[str] = []
        q = question.lower()
        asks_count = any(
            token in q
            for token in ("多少", "计数", "几个", "how many", "count of", "总数", "统计...数")
        )
        asks_total_records = any(
            token in q
            for token in ("所有记录", "全部记录", "列出全部", "所有数据", "all records", "complete list", "列出该表")
        )
        if asks_count and rows > 1 and len(columns) <= 2 and rows > 5:
            # A count-style question should not produce a row-per-entity table.
            reasons.append(f"question_asks_count_but_rows={rows}")
        if asks_total_records and 0 < rows <= 2 and len(columns) <= 3:
            reasons.append(f"question_asks_all_records_but_rows={rows}")
        return reasons

    # A single-cell "result" whose text is really an error message. Measured
    # failure mode: the generator writes SELECT 'Table xxx does not exist in
    # schema' AS error_message, the SQL executes fine, and the fake row flows
    # downstream as data (task_215/48). Guard is deterministic and does not
    # depend on required_columns being supplied by the caller.
    _ERROR_MESSAGE_PATTERN = re.compile(
        r"(does not exist|not exist in schema|no [a-z_ ]{0,30}(found|available|match)"
        r"|unable to (find|locate|determine)|error[_ ]?(message|code)"
        r"|cannot (find|access|determine)|failed to [a-z ]{2,20}"
        r"|unsupported|invalid (table|column|datasource))",
        re.IGNORECASE,
    )

    @classmethod
    def _fake_success_reasons(cls, result: Dict[str, Any]) -> List[str]:
        """Reject pseudo-successes: SQL executed but the rows are not data.

        Two deterministic guards (independent of required_columns):
        1. single-cell results whose text matches an error-message pattern;
        2. delivered columns that are entirely NULL — the generator padded
           missing columns with ``NULL AS <col>`` (task_123: whole NULL column
           shipped as a "successful" 474-row answer).
        """
        query_data = result.get("query_result_data")
        if not isinstance(query_data, dict):
            return []
        rows = [row for row in (query_data.get("data") or []) if isinstance(row, dict)]
        if not rows:
            return []
        columns = [str(c) for c in (query_data.get("columns") or [])]
        reasons: List[str] = []

        # Guard 1: single-row, single-column result that reads like an error.
        if len(rows) == 1 and len(columns) == 1:
            value = next(iter(rows[0].values()), "")
            text = str(value or "").strip()
            if text and cls._ERROR_MESSAGE_PATTERN.search(text):
                reasons.append(f"error_message_as_data:{text[:60]}")
            return reasons

        # Guard 2: any delivered column that is entirely NULL/empty.
        for column in columns:
            present = [row.get(column) for row in rows if column in row]
            if present and all(_is_nullish(value) for value in present):
                reasons.append(f"column_all_null:{column}")
        return reasons

    @staticmethod
    def _rejection_reasons(
        result: Dict[str, Any],
        required_columns: Sequence[str],
    ) -> List[str]:
        reasons: List[str] = []
        if not result.get("success"):
            reasons.append("fast_execution_failed")

        query_data = result.get("query_result_data")
        if not isinstance(query_data, dict):
            reasons.append("missing_query_result")
            return reasons

        row_count = int(query_data.get("row_count") or 0)
        if row_count <= 0:
            reasons.append("empty_result")

        # Pseudo-success guards run before the (optional) required-columns
        # check so they fire even when the router omits required_columns —
        # measured: 21/21 real calls omitted it.
        reasons.extend(HybridSQLAgent._fake_success_reasons(result))

        normalized_columns = {
            str(column).strip().lower()
            for column in (query_data.get("columns") or [])
        }
        missing = [
            str(column)
            for column in required_columns
            if str(column).strip().lower() not in normalized_columns
        ]
        if missing:
            reasons.append("missing_required_columns:" + ",".join(missing))
        return reasons

    @staticmethod
    def _repair_context(
        fast_result: Dict[str, Any],
        escalation_reasons: Sequence[str],
    ) -> Dict[str, Any]:
        query_data = fast_result.get("query_result_data") or {}
        return {
            "mode": "repair_fast_attempt",
            "reasons": list(escalation_reasons),
            "previous_sql": str(fast_result.get("last_sql") or ""),
            "execution_error": str(fast_result.get("error") or ""),
            "result_columns": [
                str(column) for column in (query_data.get("columns") or [])
            ],
            "result_row_count": int(query_data.get("row_count") or 0),
            "result_preview": list(query_data.get("data") or [])[:3],
            "generation_plan": dict(fast_result.get("generation_plan") or {}),
            "sql_history": list(fast_result.get("sql_history") or [])[-3:],
        }

    @staticmethod
    def _combined_failure_message(
        existing_error: Any,
        rejection_reasons: Sequence[str],
    ) -> str:
        detail = ", ".join(rejection_reasons)
        existing = str(existing_error or "").strip()
        if existing:
            return f"{existing}; hybrid repair rejected: {detail}"
        return f"Hybrid repair rejected: {detail}"

    def _combine_result(
        self,
        *,
        selected: Dict[str, Any],
        fast_result: Dict[str, Any],
        repair_result: Optional[Dict[str, Any]],
        escalation_reasons: Sequence[str],
        fast_duration_ms: int,
        repair_duration_ms: int,
        selected_phase: str,
        repair_rejection_reasons: Sequence[str] = (),
    ) -> Dict[str, Any]:
        repair_result = repair_result or {}
        combined = dict(selected)
        combined["repair_policy_mode"] = self.config.repair_policy_mode
        if self.config.repair_policy_mode == "adaptive_evidence":
            combined["fast_public_checks"] = fast_result.get("repair_public_checks", {})
        combined['evidence_route'] = fast_result.get('evidence_route') or ''
        combined['evidence_check'] = fast_result.get('evidence_check') or {}

        combined["sql_history"] = [
            *self._phase_rows(fast_result.get("sql_history"), "fast"),
            *self._phase_rows(repair_result.get("sql_history"), "repair"),
        ]
        combined["llm_usage_history"] = [
            *self._phase_rows(fast_result.get("llm_usage_history"), "fast"),
            *self._phase_rows(repair_result.get("llm_usage_history"), "repair"),
        ]
        combined["tool_call_history"] = [
            *self._phase_rows(fast_result.get("tool_call_history"), "fast"),
            *self._phase_rows(repair_result.get("tool_call_history"), "repair"),
        ]
        combined["semantic_judge_history"] = [
            *self._phase_rows(
                fast_result.get("semantic_judge_history"),
                "fast",
            ),
            *self._phase_rows(
                repair_result.get("semantic_judge_history"),
                "repair",
            ),
        ]

        for field_name in (
            "llm_input_tokens",
            "llm_output_tokens",
            "llm_total_tokens",
            "sdk_num_turns",
        ):
            combined[field_name] = int(fast_result.get(field_name) or 0) + int(
                repair_result.get(field_name) or 0
            )
        fast_cost = self._actual_cost(fast_result)
        repair_cost = self._actual_cost(repair_result)
        combined["cost"] = round(fast_cost + repair_cost, 8)
        combined["sdk_duration_ms"] = int(
            repair_result.get("sdk_duration_ms") or 0
        )
        combined["resolved_tool_policy"] = (
            "hybrid_fast"
            if selected_phase == "fast"
            else f"hybrid_repair:{repair_result.get('resolved_tool_policy') or self.config.tool_policy}"
        )
        repair_fields = (
            "repair_failure_class",
            "repair_trigger_reason",
            "mechanical_repair_applied",
            "repair_evidence_calls",
            "repair_submission_count",
            "repair_proposal_count",
            "repair_static_rejection_count",
            "repair_candidate_count",
            "repair_candidate_ids",
            "repair_evidence_history",
            "repair_sql_changed",
            "repair_selected_source",
            "repair_recovery_status",
            "repair_prompt_tokens",
            "repair_duration_ms",
        )
        defaults: Dict[str, Any] = {
            "repair_failure_class": "",
            "repair_trigger_reason": list(escalation_reasons),
            "mechanical_repair_applied": False,
            "repair_evidence_calls": 0,
            "repair_submission_count": 0,
            "repair_proposal_count": 0,
            "repair_static_rejection_count": 0,
            "repair_candidate_count": 0,
            "repair_candidate_ids": [],
            "repair_evidence_history": [],
            "repair_sql_changed": False,
            "repair_selected_source": "none",
            "repair_recovery_status": (
                "not_triggered" if not escalation_reasons else "not_recovered"
            ),
            "repair_prompt_tokens": 0,
            "repair_duration_ms": repair_duration_ms,
        }
        for field_name in repair_fields:
            combined[field_name] = repair_result.get(
                field_name,
                defaults[field_name],
            )
        combined["semantic_risk_gate_triggered"] = bool(
            fast_result.get("semantic_risk_gate_triggered")
        )
        combined["hybrid_metrics"] = {
            "escalated": bool(escalation_reasons),
            "escalation_reasons": list(escalation_reasons),
            "repair_rejection_reasons": list(repair_rejection_reasons),
            "selected_phase": selected_phase,
            "fast_duration_ms": fast_duration_ms,
            "repair_duration_ms": repair_duration_ms,
            "fast_success": bool(fast_result.get("success")),
            "repair_success": (
                bool(repair_result.get("success")) if repair_result else None
            ),
            "fast_sql": str(fast_result.get("last_sql") or ""),
            "repair_sql": str(repair_result.get("last_sql") or ""),
            "fast_input_tokens": int(
                fast_result.get("llm_input_tokens") or 0
            ),
            "repair_input_tokens": int(
                repair_result.get("llm_input_tokens") or 0
            ),
            "fast_output_tokens": int(
                fast_result.get("llm_output_tokens") or 0
            ),
            "repair_output_tokens": int(
                repair_result.get("llm_output_tokens") or 0
            ),
            "fast_cost": fast_cost,
            "repair_cost": repair_cost,
            "repair_mode": str(
                self.config.repair_mode or "legacy"
            ).strip().lower(),
            "semantic_risk_level": str(
                combined.get("semantic_risk_level") or "low"
            ),
            "semantic_risk_score": int(
                combined.get("semantic_risk_score") or 0
            ),
            "semantic_risk_signals": list(
                combined.get("semantic_risk_signals") or []
            ),
            "semantic_risk_gate_triggered": bool(
                fast_result.get("semantic_risk_gate_triggered")
            ),
            "fast_semantic_risk_level": str(
                fast_result.get("semantic_risk_level") or "low"
            ),
            "fast_semantic_risk_score": int(
                fast_result.get("semantic_risk_score") or 0
            ),
            "fast_semantic_risk_signals": list(
                fast_result.get("semantic_risk_signals") or []
            ),
            "repair_semantic_risk_level": str(
                repair_result.get("semantic_risk_level") or ""
            ),
            "repair_semantic_risk_score": int(
                repair_result.get("semantic_risk_score") or 0
            ),
            "repair_semantic_risk_signals": list(
                repair_result.get("semantic_risk_signals") or []
            ),
            **{
                field_name: combined[field_name]
                for field_name in repair_fields
            },
        }
        if combined.get('success') is False:
            from ..core.failure_evidence import extraction_failure_evidence
            combined['extraction_failure_evidence'] = extraction_failure_evidence(
                combined, fast_result=fast_result, repair_result=repair_result)
        return combined

    def _actual_cost(self, result: Dict[str, Any]) -> float:
        model_name = (
            self.fast_model_name
            or self.config.cost_model_name
            or self.config.model_name
            or ""
        ).strip().lower()
        if model_name.startswith("glm-4-flash"):
            return 0.0
        return float(result.get("cost") or 0.0)

    @staticmethod
    def _phase_rows(rows: Any, phase: str) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        for row in rows or []:
            item = dict(row) if isinstance(row, dict) else {"value": row}
            item["hybrid_phase"] = phase
            result.append(item)
        return result


def _is_nullish(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float):
        return value != value
    return str(value).strip().lower() in {"", "none", "null", "nan"}
