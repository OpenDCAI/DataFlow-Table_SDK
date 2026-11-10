"""Claude SDK agent dedicated to evidence-driven SQL repair."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from tableflow.core.agent_runtime import message_usage

from ..config import ExtractionConfig
from ..tools.repair_tools import (
    RepairToolContext,
    build_repair_mcp_server,
)
from .sql_agent import (
    ClaudeSQLAgent,
    _cost_for_model,
    _load_sdk_symbols,
    _sum_usage,
)


@dataclass
class ClaudeRepairAgent:
    """Repair one rejected Direct result using compact runtime evidence."""

    config: ExtractionConfig
    supports_evidence_repair: bool = True

    async def run(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        required_columns: Optional[Sequence[str]] = None,
        fast_result: Optional[Dict[str, Any]] = None,
        escalation_reasons: Optional[Sequence[str]] = None,
        repair_context: Optional[Dict[str, Any]] = None,
        semantic_context: str = "",
        level: str = "",
    ) -> Dict[str, Any]:
        _ = level
        started = time.perf_counter()
        fast_result = dict(
            fast_result
            or self._fast_result_from_context(repair_context or {})
        )
        reasons = list(
            escalation_reasons
            or (repair_context or {}).get("reasons")
            or []
        )
        context = RepairToolContext(
            question=question,
            datasource_specs=datasource_specs,
            required_columns=list(required_columns or []),
            fast_result=fast_result,
            escalation_reasons=reasons,
            config=self.config,
            semantic_context=semantic_context,
            output_contract_mode=(repair_context or {}).get("output_contract_mode", "enforce"),
        )

        mechanical = context.try_mechanical_repair()
        if mechanical and self.config.repair_policy_mode == "adaptive_evidence":
            from ..core.repair_policy import public_result_checks
            reasons, _ = public_result_checks(mechanical, semantic_context,
                contract_mode=context.output_contract_mode)
            if reasons:
                mechanical = None
                context.core.last_success = None
                context.selected_source = "none"
        if mechanical:
            return self._local_result(mechanical, started)

        if self.config.repair_auto_submit_candidates:
            tool_name, evidence_response = self._precompute_evidence(context)
            if tool_name:
                context.core.record_tool_call(
                    tool_name,
                    {},
                    evidence_response,
                )
            evidence = self._tool_payload(evidence_response)
            candidate_id = str(
                evidence.get("recommended_candidate_id") or ""
            )
            if candidate_id and self.config.repair_policy_mode == "legacy":
                candidate_args = {
                    "candidate_id": candidate_id,
                    "failure_hypothesis": (
                        "The Direct SQL violated the measured repair "
                        "evidence."
                    ),
                    "changed_assumption": (
                        "Use the highest-ranked locally validated candidate."
                    ),
                }
                candidate_response = context.submit_candidate(
                    candidate_args["candidate_id"],
                    candidate_args["failure_hypothesis"],
                    candidate_args["changed_assumption"],
                )
                context.core.record_tool_call(
                    "submit_candidate",
                    candidate_args,
                    candidate_response,
                )
                if self._tool_payload(candidate_response).get("success"):
                    context.selected_source = (
                        "deterministic_candidate_repair"
                    )
                    return self._local_result(
                        context.result_payload(),
                        started,
                    )
            elif evidence.get("success") and self.config.repair_policy_mode == "legacy":
                # The Agent receives the evidence in its prompt and can spend
                # its turns only on a materially different fallback SQL.
                context.packet.allowed_evidence_tools = ["submit_repair"]

        sdk = _load_sdk_symbols()
        try:
            from claude_agent_sdk import HookMatcher
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise RuntimeError(
                "Repair v2 requires Claude Agent SDK hook support."
            ) from exc

        async def stop_after_success(
            hook_input: Any,
            tool_use_id: Optional[str],
            hook_context: Any,
        ) -> Dict[str, Any]:
            _ = hook_input, tool_use_id, hook_context
            success = context.core.last_success
            if success and (int(success.get("row_count") or 0) > 0 or context.selected_source == "reviewed_empty_result"):
                return {
                    "continue_": False,
                    "stopReason": (
                        "Repaired SQL executed successfully; use the "
                        "deterministic tool result."
                    ),
                }
            return {}

        legacy = ClaudeSQLAgent(self.config)
        allowed_tools = [
            f"mcp__repair_sql__{name}"
            for name in context.allowed_tools
        ]
        options: Dict[str, Any] = {
            "system_prompt": self._system_prompt() if self.config.repair_policy_mode == "legacy" else self._adaptive_system_prompt(),
            "model": legacy._resolve_sdk_model(),
            "mcp_servers": {
                "repair_sql": build_repair_mcp_server(context)
            },
            "allowed_tools": allowed_tools,
            "tools": [],
            "strict_mcp_config": True,
            "permission_mode": self.config.permission_mode,
            "max_turns": 4 if self.config.repair_policy_mode == "legacy" else min(6, max(1, self.config.max_turns)),
            "hooks": {
                "PostToolUse": [
                    HookMatcher(
                        matcher="mcp__repair_sql__submit_candidate",
                        hooks=[stop_after_success],
                    ),
                    HookMatcher(
                        matcher="mcp__repair_sql__submit_repair",
                        hooks=[stop_after_success],
                    ),
                    HookMatcher(
                        matcher="mcp__repair_sql__accept_empty_result",
                        hooks=[stop_after_success],
                    ),
                    HookMatcher(
                        matcher="mcp__repair_sql__accept_observed_result",
                        hooks=[stop_after_success],
                    )
                ]
            },
            "env": legacy._env(),
            "setting_sources": [],
            "skills": [],
        }
        if self.config.settings_path:
            settings_path = Path(self.config.settings_path)
            if settings_path.exists():
                options["settings"] = str(settings_path)

        usage_history: list[Dict[str, Any]] = []
        error = ""
        try:
            async for message in sdk["query"](
                prompt=self._prompt(question, context),
                options=sdk["ClaudeAgentOptions"](**options),
            ):
                usage = message_usage(message)
                if usage:
                    usage_history.append(usage)
        except Exception as exc:
            error = str(exc)

        usage = _sum_usage(usage_history)
        usage["cost"] = _cost_for_model(
            self.config.cost_model_name,
            int(usage.get("input_tokens") or 0),
            int(usage.get("output_tokens") or 0),
            float(usage.get("cost") or 0.0),
        )
        result = context.result_payload()
        if not result.get("success") and error:
            result["error"] = result.get("error") or error
        return {
            **result,
            "llm_usage_history": usage_history,
            "llm_input_tokens": int(usage.get("input_tokens") or 0),
            "llm_output_tokens": int(usage.get("output_tokens") or 0),
            "llm_total_tokens": int(usage.get("total_tokens") or 0),
            "cost": float(usage.get("cost") or 0.0),
            "sdk_duration_ms": int(usage.get("duration_ms") or 0),
            "sdk_num_turns": int(usage.get("num_turns") or 0),
            "repair_prompt_tokens": int(
                usage.get("input_tokens") or 0
            ),
            "repair_duration_ms": int(
                (time.perf_counter() - started) * 1000
            ),
        }

    @staticmethod
    def _fast_result_from_context(
        repair_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        return {
            "success": False,
            "last_sql": str(repair_context.get("previous_sql") or ""),
            "error": str(repair_context.get("execution_error") or ""),
            "query_result_data": {
                "columns": list(
                    repair_context.get("result_columns") or []
                ),
                "row_count": int(
                    repair_context.get("result_row_count") or 0
                ),
                "data": list(
                    repair_context.get("result_preview") or []
                ),
            },
            "generation_plan": dict(
                repair_context.get("generation_plan") or {}
            ),
        }

    @staticmethod
    def _tool_payload(response: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return json.loads(response["content"][0]["text"])
        except Exception:
            return {}

    @staticmethod
    def _precompute_evidence(
        context: RepairToolContext,
    ) -> tuple[str, Dict[str, Any]]:
        tool_name = next(
            (
                name
                for name in context.allowed_tools
                if name not in {"submit_candidate", "submit_repair", "accept_empty_result", "accept_observed_result"}
            ),
            "",
        )
        if tool_name == "inspect_repair_evidence":
            return tool_name, context.inspect_repair_evidence()
        if tool_name == "repair_bindings":
            return tool_name, context.repair_bindings()
        if tool_name == "build_semantic_repair_plan":
            return tool_name, context.build_semantic_repair_plan()
        if tool_name == "repair_join_path":
            return tool_name, context.repair_join_path()
        if tool_name == "repair_type_mismatch":
            return tool_name, context.repair_type_mismatch()
        if tool_name == "explain_empty_result":
            return tool_name, context.explain_empty_result(
                context.packet.normalized_sql
            )
        return "", {}

    @staticmethod
    def _local_result(
        result: Dict[str, Any],
        started: float,
    ) -> Dict[str, Any]:
        return {
            **result,
            "llm_usage_history": [],
            "llm_input_tokens": 0,
            "llm_output_tokens": 0,
            "llm_total_tokens": 0,
            "cost": 0.0,
            "sdk_duration_ms": 0,
            "sdk_num_turns": 0,
            "repair_prompt_tokens": 0,
            "repair_duration_ms": int(
                (time.perf_counter() - started) * 1000
            ),
        }

    @staticmethod
    def _adaptive_system_prompt() -> str:
        from ..core.query_contract import SQL_GENERATION_GUIDANCE
        return SQL_GENERATION_GUIDANCE + (
            " Repair the rejected extraction using measured evidence. Tool success means a diagnostic ran, not that "
            "the cause is known or SQL is correct. Precomputed evidence is already collected; do not repeat it. "
            "Choose among the exposed tools as needed within the TOTAL evidence-call budget. If inconclusive, "
            "For source/shape failures the precomputed packet already covers output, filter and link roles and actual join expressions. "
            "Do not repeat broad source search unless a specific role is missing. Prefer checking the uncertain key relationship. "
            "Column-label hypotheses and sample overlaps are not source authority or declared foreign keys. "
            "inspect_repair_evidence with focus=source_search can inspect bounded cached source samples. "
            "Candidates are suggestions: assess them against the question and constraints, do not select blindly. "
            "Use submit_repair with a materially changed SQL, concrete failure_hypothesis and changed_assumption, "
            "or submit_candidate by exact ID. Public result violations are rechecked after execution. "
            "For type errors, invalid values do not authorize silently dropping data or replacing CAST with TRY_CAST. "
            "For grouping errors, preserve requested grain, not just SQL compilability. "
            "An empty result is not automatically wrong: after explain_empty_result, accept_empty_result is allowed "
            "only with a question-grounded rationale; do not widen predicates to manufacture rows. "
            "For semantic_observation review, evidence includes spelling variants, regex activity, "
            "lossy TRY_CAST, explicit uniqueness violations or singular-result shape. "
            "An observed shape mismatch is not permission to add LIMIT 1, DISTINCT or drop source rows. "
            "If the observed behavior is intended by the user, use accept_observed_result with a concrete rationale. "
            "This re-executes the SQL and cannot bypass hard constraints. It is not a general PASS override. "
            "Do not invent business aliases, key offsets, hidden sources, deduplication or NULL filling. "
            "If the issue cannot be resolved from available evidence, report uncertainty instead of claiming a fix."
        )

    @staticmethod
    def _system_prompt() -> str:
        from ..core.query_contract import SQL_GENERATION_GUIDANCE
        return (
            SQL_GENERATION_GUIDANCE + " "
            "You are a SQL repair critic, not a SQL generation agent. "
            "The Direct attempt was rejected and a deterministic RepairPacket "
            "identifies the failure class. Do not repeat the previous SQL. "
            "Call exactly one exposed diagnostic tool first. Diagnostic tools "
            "may return candidate_repairs and recommended_candidate_id. When a "
            "recommended candidate exists, call submit_candidate with that "
            "exact ID; do not copy, rewrite, or paraphrase its SQL. "
            "When no recommended ID exists, other candidates are unverified "
            "suggestions, not mandatory query plans. Use submit_repair after "
            "checking the source and relationship roles. A free-form repair starts from normalized_sql, "
            "change the failed assumption, resolve all AST blocking issues, "
            "and return exactly the required output columns. State a concrete "
            "failure_hypothesis and one changed_assumption. Static-invalid "
            "proposals do not consume execution budget, but do not repeat them. "
            "If the first executed candidate fails, use its diagnostics for at "
            "most one materially different execution. "
            "Do not preserve the initial table pair when its key domains do not match. "
            "Never invent arithmetic key offsets to make a JOIN nonempty. "
            "Use only exposed physical tables and columns. Never request files, "
            "shell commands, broad schema discovery, benchmark answers, gold "
            "data, or column mappings."
        )

    @staticmethod
    def _prompt(
        question: str,
        context: RepairToolContext,
    ) -> str:
        packet = context.packet.payload()
        if context.config.fast_column_alignment:
            from .openai_sql_agent import OpenAISQLAgent
            evidence_agent = OpenAISQLAgent(context.config)
            enriched = evidence_agent._schema_context(context.core)
            # Repair may need to abandon the initial source pair. Reuse the
            # bounded runtime evidence, not reference mappings or extra LLM calls.
            packet['candidate_schema'] = enriched['tables']
            packet['relationship_observations'] = evidence_agent._grounded_evidence(
                context.core).get('relationship_observations', [])
            packet['evidence_instructions'] = enriched['instructions']
        precomputed = (
            "\n\nPrecomputed evidence JSON:\n"
            + json.dumps(
                context.last_evidence,
                ensure_ascii=False,
                default=str,
                separators=(",", ":"),
            )
            if context.last_evidence
            else ""
        )
        return (
            f"Question:\n{question}\n\n"
            "RepairPacket JSON:\n"
            + json.dumps(
                packet,
                ensure_ascii=False,
                default=str,
                separators=(",", ":"),
            )
            + precomputed
            + "\n\nRepair the rejected SQL with the allowed tools."
        )
