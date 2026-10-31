"""Public entrypoint for the extraction SDK."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, Optional, Sequence

from .agents.hybrid_sql_agent import HybridSQLAgent
from .agents.sql_agent import ClaudeSQLAgent
from .config import ExtractionConfig
from tableflow.core.config import get_model
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


class ExtractionEntry:
    """Small wrapper around the Claude SDK SQL agent."""

    def __init__(
        self,
        model_name: str = "",
        base_savedir: str = "./HDRBench-Exp-Results/extraction_sdk",
        settings_path: Optional[str] = "_claude_settings.local.json",
        max_turns: int = 7,
        tool_policy: Optional[str] = None,
        pipeline_mode: Optional[str] = None,
        fast_model_name: Optional[str] = None,
        fast_api_base: Optional[str] = None,
        fast_api_key: Optional[str] = None,
        repair_mode: Optional[str] = None,
        repair_high_risk_gate: Optional[bool] = None,
        repair_max_evidence_calls: Optional[int] = None,
        repair_max_submissions: Optional[int] = None,
        repair_compact_context: Optional[bool] = None,
        semantic_contract_mode: str = "enforce",
        fast_context_mode: str = "adaptive",
        fast_semantic_review: bool = False,
        fast_semantic_planning: bool = False,
        fast_request_timeout_seconds: float = 90.0,
        fast_max_output_tokens: int = 1200,
        fast_evidence_checks: bool = False,
        fast_column_alignment: bool = False,
        fast_population_review: bool = False,
        fast_role_bridge: bool = False,
        fast_precision_review: bool = False,
        fast_singular_grain: bool = False,
        fast_descriptive_binding: bool = False,
        fast_candidate_mode: str = "off",
        repair_policy_mode: str = "legacy",
    ) -> None:
        setup_logging()
        if fast_context_mode not in {"adaptive", "off", "full", "measured", "candidates", "grounded", "format_adaptive"}:
            raise ValueError("fast_context_mode must be adaptive, off, full, measured, candidates, grounded, or format_adaptive")
        if fast_request_timeout_seconds <= 0:
            raise ValueError("fast_request_timeout_seconds must be positive")
        if fast_candidate_mode not in {"off", "adaptive"}:
            raise ValueError("fast_candidate_mode must be off or adaptive")
        if not isinstance(fast_max_output_tokens, int) or isinstance(fast_max_output_tokens, bool) or fast_max_output_tokens < 1:
            raise ValueError("fast_max_output_tokens must be a positive integer")
        if fast_semantic_planning and fast_semantic_review:
            raise ValueError('Enable semantic planning or semantic review, not both.')
        if not model_name:
            model_name = get_model()
        resolved_pipeline_mode = (
            pipeline_mode
            or os.environ.get("EXTRACTION_PIPELINE_MODE")
            or "hybrid"
        ).strip().lower()
        resolved_fast_model = (
            fast_model_name
            or os.environ.get("EXTRACTION_FAST_MODEL")
            or os.environ.get("EVAL_MODEL")
            or os.environ.get("TABLEFLOW_PROXY_OPENAI_MODEL")
            or "gpt-4.1"
        )
        resolved_fast_api_base = (
            fast_api_base
            or os.environ.get("EXTRACTION_FAST_API_BASE")
            or os.environ.get("OPENAI_API_BASE")
            or os.environ.get("EVAL_API_BASE")
        )
        resolved_fast_api_key = (
            fast_api_key
            or os.environ.get("EXTRACTION_FAST_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("EVAL_API_KEY")
        )
        resolved_repair_mode = (
            repair_mode
            or os.environ.get("EXTRACTION_REPAIR_MODE")
            or "evidence_v2"
        ).strip().lower()

        def env_bool(name: str, default: bool) -> bool:
            value = os.environ.get(name)
            if value is None:
                return default
            return value.strip().lower() in {"1", "true", "yes", "on"}

        self.config = ExtractionConfig(
            model_name=model_name,
            base_savedir=base_savedir,
            settings_path=settings_path,
            max_turns=max_turns,
            tool_policy=tool_policy or os.environ.get(
                "EXTRACTION_SDK_TOOL_POLICY", "baseline"
            ),
            pipeline_mode=resolved_pipeline_mode,
            fast_model_name=resolved_fast_model,
            fast_api_base=resolved_fast_api_base,
            fast_api_key=resolved_fast_api_key,
            fast_context_mode=fast_context_mode,
            fast_semantic_review=fast_semantic_review,
            fast_semantic_planning=fast_semantic_planning,
            fast_evidence_checks=fast_evidence_checks,
            fast_column_alignment=fast_column_alignment,
            fast_population_review=fast_population_review,
            fast_role_bridge=fast_role_bridge,
            fast_precision_review=fast_precision_review,
            fast_singular_grain=fast_singular_grain,
            fast_descriptive_binding=fast_descriptive_binding,
            fast_request_timeout_seconds=fast_request_timeout_seconds,
            fast_max_output_tokens=fast_max_output_tokens,
            fast_candidate_mode=fast_candidate_mode,
            repair_mode=resolved_repair_mode,
            repair_policy_mode=repair_policy_mode,
            semantic_contract_mode=semantic_contract_mode,
            repair_high_risk_gate=(
                repair_high_risk_gate
                if repair_high_risk_gate is not None
                else env_bool("EXTRACTION_REPAIR_HIGH_RISK_GATE", False)
            ),
            repair_max_evidence_calls=(
                repair_max_evidence_calls
                if repair_max_evidence_calls is not None
                else int(
                    os.environ.get(
                        "EXTRACTION_REPAIR_MAX_EVIDENCE_CALLS",
                        "1",
                    )
                )
            ),
            repair_max_submissions=(
                repair_max_submissions
                if repair_max_submissions is not None
                else int(
                    os.environ.get(
                        "EXTRACTION_REPAIR_MAX_SUBMISSIONS",
                        "2",
                    )
                )
            ),
            repair_compact_context=(
                repair_compact_context
                if repair_compact_context is not None
                else env_bool("EXTRACTION_REPAIR_COMPACT_CONTEXT", True)
            ),
        )

    def extract(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        required_columns: Optional[Sequence[str]] = None,
        semantic_context: str = "",
        output_contract: Optional[Dict[str, Any]] = None,
        output_contract_mode: str = "enforce",
        declared_sql: Optional[str] = None,
        declared_fallback: bool = True,
    ) -> Dict[str, Any]:
        from .core.output_contract import (normalize_output_contract, validate_output_contract,
                                          output_contract_feedback, output_contract_documentation,
                                          output_contract_repair_evidence)
        if output_contract_mode not in {"observe", "enforce"}:
            raise ValueError('output_contract_mode must be observe or enforce.')
        if type(declared_fallback) is not bool or (not declared_fallback and declared_sql is None):
            raise ValueError('Disabling model fallback requires an explicit declared SQL plan.')
        normalized_contract = normalize_output_contract(output_contract) if output_contract is not None else None
        public_constraint_receipt = None
        if self.config.repair_policy_mode == "adaptive_evidence":
            from .core.public_constraints import public_column_contract, merge_contracts
            public_contract, public_constraint_receipt = public_column_contract(semantic_context)
            normalized_contract = merge_contracts(normalized_contract, public_contract)
        if normalized_contract is not None:
            semantic_context = output_contract_documentation(semantic_context, normalized_contract)
        logger.info(
            "extraction start: model=%s, datasources=%d, types=%s, question=%r",
            self.config.model_name,
            len(datasource_specs),
            [s.get("type", "?") for s in datasource_specs],
            (question or "")[:120],
        )
        result, declared_attempt = None, None
        if declared_sql is not None:
            from .core.declared_plan import try_declared_extraction
            result, declared_attempt = try_declared_extraction(question=question, datasource_specs=datasource_specs,
                sql=declared_sql, required_columns=required_columns, semantic_context=semantic_context)
            if result is not None and normalized_contract is not None and output_contract_mode == 'enforce':
                check = validate_output_contract(result.get('query_result_data'), normalized_contract)
                if check['status'] in {'violated', 'unverified'}:
                    declared_attempt = {**declared_attempt, 'status': 'output_contract_' + check['status'],
                                        'output_contract_validation': check}
                    result = None
        if result is None and not declared_fallback:
            result = {'success': False, 'error_type': 'declared_plan_not_accepted',
                'error': 'Declared plan was not accepted; model fallback is disabled.',
                'last_sql': '', 'llm_usage_history': [], 'llm_input_tokens': 0,
                'llm_output_tokens': 0, 'llm_total_tokens': 0, 'cost': 0.0,
                'declared_plan_attempt': declared_attempt}
        if result is None:
            agent = self._build_agent(datasource_specs)
            runtime_options = ({"output_contract_mode": output_contract_mode}
                if isinstance(agent, HybridSQLAgent) and self.config.repair_policy_mode == "adaptive_evidence" else {})
            try:
                result = asyncio.run(
                    agent.run(
                        question=question,
                        datasource_specs=datasource_specs,
                        required_columns=required_columns,
                        semantic_context=semantic_context,
                        **runtime_options,
                    )
                )
            except RuntimeError as exc:
                if "asyncio.run() cannot be called" not in str(exc):
                    raise
                loop = asyncio.new_event_loop()
                try:
                    result = loop.run_until_complete(
                        agent.run(question=question, datasource_specs=datasource_specs,
                                  required_columns=required_columns, semantic_context=semantic_context, **runtime_options))
                finally:
                    loop.close()
            if declared_attempt is not None:
                result = {**result, 'declared_plan_attempt': declared_attempt}

        if normalized_contract is not None:
            if result.get('success'):
                report = validate_output_contract(result.get('query_result_data'), normalized_contract)
                result = {**result, 'output_contract_validation': {**report, 'mode': output_contract_mode}}
                if output_contract_mode == 'enforce' and report['status'] in {'violated', 'unverified'}:
                    result.update(success=False, error_type='output_contract_' + report['status'],
                                  error=output_contract_feedback(report))
                    evidence = output_contract_repair_evidence(result)
                    if evidence is not None:
                        result['output_contract_repair_evidence'] = evidence
            else:
                result = {**result, 'output_contract_validation': {'status': 'not_evaluated',
                    'reason': 'Upstream extraction failed.', 'mode': output_contract_mode, 'model_calls': 0}}
        if public_constraint_receipt is not None:
            result["public_constraint_receipt"] = public_constraint_receipt
        qrd = result.get("query_result_data") or {}
        logger.info(
            "extraction done: success=%s, rows=%s, policy=%s, sql=%r%s",
            result.get("success"),
            qrd.get("row_count"),
            result.get("resolved_tool_policy") or self.config.tool_policy,
            (result.get("last_sql") or "")[:160],
            "" if result.get("success") else f", error={(result.get('error') or '')[:160]!r}",
        )
        return result

    def _build_agent(
        self,
        datasource_specs: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Any:
        mode = str(self.config.pipeline_mode or "hybrid").strip().lower()
        if mode == "claude":
            return ClaudeSQLAgent(self.config)
        if mode != "hybrid":
            raise ValueError(
                "Unsupported extraction pipeline mode "
                f"{self.config.pipeline_mode!r}; expected 'hybrid' or 'claude'."
            )
        has_image = any(
            str(spec.get("type") or "").strip().lower() == "image"
            for spec in (datasource_specs or [])
        )
        if (
            not has_image
            and (
                not self.config.fast_api_base
                or not self.config.fast_api_key
            )
        ):
            raise RuntimeError(
                "Hybrid extraction requires an OpenAI-compatible fast path. "
                "Set EXTRACTION_FAST_API_BASE and EXTRACTION_FAST_API_KEY "
                "(or OPENAI/EVAL equivalents)."
            )
        return HybridSQLAgent(
            self.config,
            api_base=self.config.fast_api_base,
            api_key=self.config.fast_api_key,
            fast_model_name=self.config.fast_model_name,
            repair_tool_policy="repair_specialist",
        )
