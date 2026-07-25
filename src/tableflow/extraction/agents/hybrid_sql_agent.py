"""Low-latency SQL generation with conditional Claude SDK repair."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Sequence

from ..config import ExtractionConfig
from .openai_sql_agent import OpenAISQLAgent
from .repair_agent import ClaudeRepairAgent
from .sql_agent import ClaudeSQLAgent


@dataclass
class HybridSQLAgent:
    """Run one direct model attempt, then escalate only rejected results."""

    config: ExtractionConfig
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    fast_model_name: Optional[str] = None
    repair_tool_policy: str = "repair_specialist"
    fast_agent: Optional[Any] = field(default=None, repr=False)
    repair_agent: Optional[Any] = field(default=None, repr=False)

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
                max_turns=1,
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

    async def run(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        required_columns: Optional[Sequence[str]] = None,
        level: str = "",
    ) -> Dict[str, Any]:
        required = [str(column) for column in (required_columns or [])]

        fast_started = time.perf_counter()
        fast_result = await asyncio.to_thread(
            self.fast_agent.run,
            question=question,
            datasource_specs=datasource_specs,
            required_columns=required,
        )
        fast_duration_ms = int((time.perf_counter() - fast_started) * 1000)
        escalation_reasons = self._rejection_reasons(fast_result, required)

        if not escalation_reasons:
            return self._combine_result(
                selected=fast_result,
                fast_result=fast_result,
                repair_result=None,
                escalation_reasons=[],
                fast_duration_ms=fast_duration_ms,
                repair_duration_ms=0,
                selected_phase="fast",
            )

        repair_context = self._repair_context(fast_result, escalation_reasons)
        repair_started = time.perf_counter()
        repair_kwargs = {
            "question": question,
            "datasource_specs": datasource_specs,
            "required_columns": required,
            "level": level,
            "repair_context": repair_context,
        }
        if getattr(self.repair_agent, "supports_evidence_repair", False):
            repair_kwargs.update(
                {
                    "fast_result": fast_result,
                    "escalation_reasons": escalation_reasons,
                }
            )
        repair_result = await self.repair_agent.run(**repair_kwargs)
        repair_duration_ms = int((time.perf_counter() - repair_started) * 1000)
        repair_rejection_reasons = self._rejection_reasons(repair_result, required)

        if repair_rejection_reasons:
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

        return self._combine_result(
            selected=selected,
            fast_result=fast_result,
            repair_result=repair_result,
            escalation_reasons=escalation_reasons,
            fast_duration_ms=fast_duration_ms,
            repair_duration_ms=repair_duration_ms,
            selected_phase=selected_phase,
            repair_rejection_reasons=repair_rejection_reasons,
        )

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
            **{
                field_name: combined[field_name]
                for field_name in repair_fields
            },
        }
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
