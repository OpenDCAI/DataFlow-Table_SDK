"""Stateful interactive SQL extraction with evidence-driven retry guidance.

This agent is intentionally independent of any benchmark.  A caller supplies
the task-scoped schema, knowledge, interaction history, and legal actions;
the caller remains responsible for executing those actions.  This makes the
same Extraction decision and repair path usable with remote databases without
silently bypassing their execution or accounting policies.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

import requests
import sqlglot
from sqlglot import exp
from ..core.model_output import json_object
from ..core.sql_repair_change import may_change_sql_result


@dataclass(frozen=True)
class InteractiveExtractionTurn:
    """One decision in a caller-owned interactive extraction session."""

    task_id: str
    mode: str
    phase: int
    objective: str
    feedback: str
    allowed_actions: Sequence[str]
    action_descriptions: Mapping[str, str]
    initial_context: Mapping[str, Any] = field(default_factory=dict)
    history: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    budget_remaining: float | None = None
    reserved_submit_budget: float = 0.0
    submission_remaining: int | None = None
    clarification_remaining: int | None = None
    debug_attempt: bool = False


@dataclass(frozen=True)
class InteractiveExtractionDecision:
    action: str
    arguments: dict[str, Any]
    usage: dict[str, int]
    model: str
    repair_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExternalFeedbackRepairPolicy:
    """Optional repair for callers that can return external review feedback.

    The default is disabled, so autonomous one-shot extraction keeps its
    existing Direct, local validation, and local repair behavior. A caller
    explicitly enables this policy only when it owns legal external actions,
    such as asking a user and submitting a candidate SQL for review.
    """

    enabled: bool = False
    require_plan: bool = True
    require_clarification_for_generic_rejection: bool = False
    require_direct_fix_for_execution_errors: bool = True
    direct_debug_on_generic_rejection: bool = False


@dataclass(frozen=True)
class SemanticContractPolicy:
    """Optional semantic guardrails for caller-owned interactive workflows.

    The policy is disabled by default.  It is intended for runtimes that can
    ask a user or receive an external review result; the autonomous one-shot
    extraction path continues to use its existing Direct and Repair flow.
    """

    enabled: bool = False
    gate_deterministic_omissions: bool = True
    preserve_accepted_phase: bool = True
    evidence_limit: int = 6
    prefer_public_evidence_on_rejection: bool = False
    enforce_formula_provenance: bool = False
    ask_complete_definition_for_ambiguous_class: bool = False
    enforce_relationship_output_contract: bool = False
    include_join_evidence_in_repair: bool = False
    # QuerySpec is an opt-in planning artifact for interactive callers.  It
    # remains off for the autonomous one-shot extraction pipeline.
    query_spec_planning: bool = False
    enforce_phase_delta_contract: bool = False


@dataclass
class _Session:
    messages: list[dict[str, str]]
    history_fingerprint: str = ""
    failed_sql_fingerprints: set[str] = field(default_factory=set)
    active_repair_plan: dict[str, Any] = field(default_factory=dict)
    semantic_contract: dict[str, Any] = field(default_factory=dict)
    query_spec: dict[str, Any] = field(default_factory=dict)
    sent_context_fingerprints: dict[str, str] = field(default_factory=dict)


class InteractiveSQLAgent:
    """Product-level Direct plus semantic-repair agent for interactive SQL.

    The agent keeps a conversation per task phase.  On a rejected submission it
    derives a compact, schema-grounded repair packet and prevents an equivalent
    SQL resubmission.  It never executes SQL itself, so remote runtimes retain
    control over security, tool visibility, quotas, and scoring.
    """

    _TRANSIENT_HTTP_STATUSES = {429, 502, 503, 504}
    _MAX_TRANSIENT_REQUEST_RETRIES = 2

    def __init__(
        self,
        *,
        model: str,
        api_base: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 120.0,
        external_feedback_repair: ExternalFeedbackRepairPolicy | None = None,
        semantic_contract: SemanticContractPolicy | None = None,
    ) -> None:
        self.model = str(model or "").strip()
        self.api_base = str(
            api_base
            or os.getenv("OPENAI_API_BASE")
            or os.getenv("EVAL_API_BASE")
            or ""
        ).rstrip("/")
        self.api_key = str(
            api_key
            or os.getenv("OPENAI_API_KEY")
            or os.getenv("EVAL_API_KEY")
            or ""
        )
        self.timeout_seconds = timeout_seconds
        self.external_feedback_repair = (
            external_feedback_repair or ExternalFeedbackRepairPolicy()
        )
        self.semantic_contract = semantic_contract or SemanticContractPolicy()
        self._sessions: dict[tuple[str, int], _Session] = {}
        if not self.model or not self.api_base or not self.api_key:
            raise RuntimeError(
                "Interactive SQL extraction requires model, API base, and API key."
            )

    def next_action(
        self, turn: InteractiveExtractionTurn
    ) -> InteractiveExtractionDecision:
        key = (turn.task_id, int(turn.phase))
        session = self._sessions.get(key)
        if session is None:
            contract = (
                self._build_semantic_contract(turn)
                if self.semantic_contract.enabled
                else {}
            )
            query_spec: dict[str, Any] = {}
            if self.semantic_contract.query_spec_planning:
                query_spec, query_spec_usage = self._request_grounded_query_spec(
                    turn, contract
                )
            else:
                query_spec_usage = self._empty_usage()
            session = _Session(
                messages=[
                    {"role": "system", "content": self._system_prompt()},
                    {
                        "role": "user",
                        "content": self._initial_prompt(turn, contract, query_spec),
                    },
                ],
                semantic_contract=contract,
                query_spec=query_spec,
                sent_context_fingerprints={
                    "semantic_contract": self._context_fingerprint(contract),
                    "grounded_query_spec": self._context_fingerprint(query_spec),
                },
            )
            self._sessions[key] = session
        else:
            query_spec_usage = self._empty_usage()

        repair_metadata: dict[str, Any] = {}
        history_fingerprint = self._history_fingerprint(turn.history)
        if history_fingerprint != session.history_fingerprint:
            if self.semantic_contract.enabled:
                # A focused user answer may name a metric that was abbreviated
                # or absent from the initial objective (for example, "AFS").
                # Rebuild only public evidence bindings; the task objective and
                # legal actions remain unchanged.
                session.semantic_contract = self._build_semantic_contract(turn)
            packet = self._repair_packet(turn, session)
            session.messages.append(
                {
                    "role": "user",
                    "content": self._runtime_feedback(turn, session, packet),
                }
            )
            session.history_fingerprint = history_fingerprint

            direct_debug = self._direct_debug_repair_plan(turn, packet)
            deterministic_plan = self._public_evidence_repair_plan(turn, packet)
            if direct_debug:
                repair_metadata = {"direct_debug_repair": direct_debug}
                session.active_repair_plan = direct_debug
                session.messages.append(
                    {
                        "role": "user",
                        "content": self._direct_debug_instruction(packet),
                    }
                )
                usage_before_action = self._empty_usage()
            elif deterministic_plan:
                # Public documentation is already available in the task context.
                # Reuse it directly instead of paying for a separate model call
                # that merely decides whether the documentation should be read.
                repair_metadata = {
                    "deterministic_repair_route": deterministic_plan,
                }
                session.active_repair_plan = deterministic_plan
                session.messages.append(
                    {
                        "role": "assistant",
                        "content": "ExternalRepairPlan:\n"
                        + json.dumps(deterministic_plan, ensure_ascii=False),
                    }
                )
                usage_before_action = self._empty_usage()
            elif (
                self.external_feedback_repair.enabled
                and self.external_feedback_repair.require_plan
                and packet.get("failure_class") != "none"
                and packet.get("source_action") != "execute_sql"
            ):
                plan, plan_usage = self._request_external_repair_plan(
                    session.messages, turn, packet
                )
                repair_metadata = {"external_repair_plan": plan}
                session.active_repair_plan = plan
                session.messages.append(
                    {
                        "role": "assistant",
                        "content": "ExternalRepairPlan:\n"
                        + json.dumps(plan, ensure_ascii=False),
                    }
                )
                usage_before_action = plan_usage
            else:
                usage_before_action = self._empty_usage()
        else:
            usage_before_action = self._empty_usage()

        usage_before_action = self._sum_usage(query_spec_usage, usage_before_action)

        active_plan = session.active_repair_plan
        initial_definition_question = self._initial_definition_question(turn, session)
        if initial_definition_question:
            return InteractiveExtractionDecision(
                action="ask_user",
                arguments={"text": initial_definition_question},
                usage=usage_before_action,
                model=self.model,
                repair_metadata={"initial_definition_question": True},
            )
        query_spec_question = self._query_spec_clarification_question(turn, session)
        if query_spec_question:
            return InteractiveExtractionDecision(
                action="ask_user",
                arguments={"text": query_spec_question},
                usage=usage_before_action,
                model=self.model,
                repair_metadata={"query_spec_clarification": True},
            )
        if (
            active_plan
            and active_plan.get("recommended_action") == "ask_user"
            and "ask_user" in turn.allowed_actions
            and self._latest_action_is_failed_submission(turn.history)
        ):
            decision = {
                "action": "ask_user",
                "arguments": {"text": active_plan["clarification_question"]},
            }
            usage = usage_before_action
        else:
            if active_plan and self._latest_action_is_user_answer(turn.history):
                session.messages.append(
                    {
                        "role": "user",
                        "content": (
                            "The focused clarification has now been answered. "
                            "Use the active ExternalRepairPlan, change the stated "
                            "assumption, and return the next allowed action."
                        ),
                    }
                )
            decision, usage = self._request_decision(session.messages, turn)
            usage = self._sum_usage(usage_before_action, usage)
        if (
            active_plan
            and active_plan.get("recommended_action") == "submit_sql"
            and active_plan.get("direct_debug")
            and self._latest_action_is_failed_submission(turn.history)
            and decision.get("action") != "submit_sql"
        ):
            # The caller has explicitly entered its one final debug submission,
            # matching the common interactive SQL contract. Do not spend that
            # opportunity on a second clarification or a no-op action.
            session.messages.append(
                {"role": "assistant", "content": json.dumps(decision, ensure_ascii=False)}
            )
            session.messages.append(
                {
                    "role": "user",
                    "content": (
                        "This is the final debug submission for the current objective. "
                        "Return submit_sql with a materially corrected PostgreSQL query now."
                    ),
                }
            )
            decision, retry_usage = self._request_decision(session.messages, turn)
            usage = self._sum_usage(usage, retry_usage)
        static_issues = self._static_submission_issues(decision, turn)
        if (
            self.semantic_contract.enabled
            and self.semantic_contract.gate_deterministic_omissions
        ):
            static_issues.extend(
                self._semantic_submission_issues(
                    decision, session.semantic_contract
                )
            )
            if self.semantic_contract.enforce_phase_delta_contract:
                static_issues.extend(
                    self._phase_delta_submission_issues(
                        decision, session.query_spec
                    )
                )
        static_issues = list(dict.fromkeys(static_issues))
        if static_issues:
            session.messages.append(
                {
                    "role": "assistant",
                    "content": json.dumps(decision, ensure_ascii=False),
                }
            )
            session.messages.append(
                {
                    "role": "user",
                    "content": (
                        "Pre-submit quality gate found: "
                        + "; ".join(static_issues)
                        + ". Return one corrected allowed action."
                    ),
                }
            )
            decision, retry_usage = self._request_decision(session.messages, turn)
            usage = self._sum_usage(usage, retry_usage)
        if self._is_non_substantive_rejected_submission(decision, turn, session):
            # Spend one bounded internal repair turn rather than consuming a
            # caller action on SQL the runtime has already rejected.
            session.messages.append(
                {
                    "role": "assistant",
                    "content": json.dumps(decision, ensure_ascii=False),
                }
            )
            session.messages.append(
                {
                    "role": "user",
                    "content": (
                        "The proposed submit_sql does not materially change the rejected query. "
                        "Repeating the same query with only formatting changes is not a repair. "
                        "DISTINCT, ordering, limits and output names may be meaningful fixes when "
                        "supported by the task contract. Use the RepairPacket and return one "
                        "materially different allowed action. Reconsider at least one of: output "
                        "entity/grain, physical projection column, join path, predicate, aggregation, "
                        "or grouping; do not repeat that SQL."
                    ),
                }
            )
            retry, retry_usage = self._request_decision(session.messages, turn)
            decision = retry
            usage = self._sum_usage(usage, retry_usage)

        session.messages.append(
            {
                "role": "assistant",
                "content": json.dumps(decision, ensure_ascii=False),
            }
        )
        return InteractiveExtractionDecision(
            action=decision["action"],
            arguments=decision["arguments"],
            usage=usage,
            model=self.model,
            repair_metadata=(
                repair_metadata
                or dict(session.active_repair_plan)
                or ({"query_spec": session.query_spec} if session.query_spec else {})
            ),
        )

    def _initial_definition_question(
        self, turn: InteractiveExtractionTurn, session: _Session
    ) -> str:
        """Ask once for a missing business-class definition before SQL guessing.

        This is deliberately a generic interaction capability. It uses the
        caller's objective and public rule ledger, not task IDs, levels, or a
        reference answer. A complete definition is more useful than asking a
        user to separately choose a formula, threshold, and boolean rule.
        """
        policy = self.semantic_contract
        if (
            not policy.enabled
            or not policy.ask_complete_definition_for_ambiguous_class
            or "ask_user" not in turn.allowed_actions
            or (turn.clarification_remaining is not None and turn.clarification_remaining <= 0)
            or self._user_answer_text(turn.history)
            or any(str(row.get("action") or "") == "submit_sql" for row in turn.history)
        ):
            return ""
        ledger = session.semantic_contract.get("evidence_ledger") or {}
        if ledger.get("grounded_business_rules"):
            return ""
        objective = str(turn.objective or "")
        if not self._looks_like_ambiguous_business_class(objective):
            return ""
        return (
            "Please provide the complete business definition for the requested "
            "classification in this query. State every formula, threshold, AND/OR "
            "condition, temporal rule, and aggregation or entity-grain requirement: "
            + objective
        )

    def _query_spec_clarification_question(
        self, turn: InteractiveExtractionTurn, session: _Session
    ) -> str:
        """Expose one planner-identified unknown only before the first SQL.

        A later generic rejection is handled by the existing typed repair
        policy.  Repeating an already answered question would waste an
        interaction turn and hide the actual repair opportunity.
        """
        question = str(session.query_spec.get("clarification_question") or "").strip()
        if (
            not self.semantic_contract.query_spec_planning
            or not question
            or "ask_user" not in turn.allowed_actions
            or (turn.clarification_remaining is not None and turn.clarification_remaining <= 0)
            or self._user_answer_text(turn.history)
            or any(str(row.get("action") or "") == "submit_sql" for row in turn.history)
        ):
            return ""
        # The simulator can clarify an unresolved business definition, but it
        # cannot repair a speculative table-link question. Ask once for the
        # complete rule so formula, threshold, boolean conditions, and grain
        # are closed together rather than through serial partial questions.
        return (
            "Please provide the complete business definition needed for this "
            "query. State every formula, threshold, AND/OR condition, temporal "
            "rule, aggregation, and entity-grain requirement; do not describe "
            "database tables or columns. Query: "
            + str(turn.objective or "")
        )

    @staticmethod
    def _follow_up_requests_preservation(objective: str) -> bool:
        """Recognize natural-language requests that add to a prior result."""
        text = str(objective or "").lower()
        return bool(
            re.search(r"\b(?:also|alongside|in addition|previous|same)\b", text)
        )

    @classmethod
    def _accepted_query_ledger(
        cls, history: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Extract a compact public ledger from an accepted prior SQL query."""
        accepted = cls._latest_accepted_submission(history)
        if not accepted:
            return {}
        try:
            statement = sqlglot.parse_one(accepted, read="postgres")
        except sqlglot.errors.ParseError:
            return {"accepted_sql": accepted[:4000], "output_names": []}
        select = statement.find(exp.Select)
        outputs: list[str] = []
        if select:
            for expression in select.expressions:
                alias = expression.alias_or_name
                if alias:
                    outputs.append(str(alias).lower())
        return {
            "accepted_sql": accepted[:4000],
            "output_names": list(dict.fromkeys(outputs))[:20],
            "has_group_by": bool(statement.find(exp.Group)),
            "has_order_by": bool(statement.find(exp.Order)),
            "has_limit": bool(statement.find(exp.Limit)),
        }

    def _direct_debug_repair_plan(
        self, turn: InteractiveExtractionTurn, packet: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Select a bounded no-new-question repair after generic rejection.

        A generic rejection contributes no new business fact. Callers that
        expose a single final debug submit can therefore preserve it for a
        semantic correction instead of spending it on another clarification.
        This policy is opt-in and remains separate from autonomous one-shot
        extraction, where local execution evidence is available.
        """
        if not self.external_feedback_repair.direct_debug_on_generic_rejection:
            return {}
        if packet.get("failure_class") != "semantic_contract_gap":
            return {}
        if "submit_sql" not in turn.allowed_actions:
            return {}
        if not self._latest_action_is_failed_submission(turn.history):
            return {}
        return {
            "failure_class": "semantic_contract_gap",
            "changed_assumption": (
                "The rejected SQL must be re-audited against existing public evidence; "
                "a generic rejection alone does not justify asking another question."
            ),
            "recommended_action": "submit_sql",
            "direct_debug": True,
        }

    @staticmethod
    def _direct_debug_instruction(packet: Mapping[str, Any]) -> str:
        return (
            "The previous submit_sql was rejected and this is the final debugging "
            "submission for the same objective. Do not ask another user question. "
            "Return one materially different submit_sql now. First re-audit the prior "
            "SQL against the existing objective, user answers, public definitions, "
            "required projection/entity grain, predicates, aggregation, ordering, and "
            "public DDL join constraints. A generic rejection is not new evidence: do "
            "not invent a rule or column. Repair packet:\n"
            + json.dumps(dict(packet), ensure_ascii=False, default=str)
        )

    @staticmethod
    def _looks_like_ambiguous_business_class(objective: str) -> bool:
        """Identify natural-language class requests without using benchmark labels."""
        text = str(objective or "").lower()
        if not re.search(r"\b(?:find|identify|list|show|display)\b", text):
            return False
        return bool(
            re.search(
                r"\b(?:high|low|top|biggest|best|worst|severe|stable|shaky|"
                r"trustworthy|suspicious|risk|abuser|priority|eligible|active)\b",
                text,
            )
        )

    def _request_external_repair_plan(
        self,
        messages: Sequence[Mapping[str, str]],
        turn: InteractiveExtractionTurn,
        packet: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Require a diagnosis before a reviewed SQL candidate is rewritten.

        This uses only the objective, public context, prior tool responses, and
        caller-provided feedback. It deliberately cannot inspect a hidden
        reference answer or execute remote SQL outside the caller's policy.
        """
        allowed = list(turn.allowed_actions)
        query_spec = packet.get("grounded_query_spec") or {}
        query_spec_requires_first_answer = bool(
            isinstance(query_spec, Mapping)
            and str(query_spec.get("clarification_question") or "").strip()
            and not self._user_answer_text(turn.history)
        )
        must_clarify = (
            self.external_feedback_repair.require_clarification_for_generic_rejection
            and packet.get("failure_class") == "semantic_contract_gap"
            and "ask_user" in allowed
            # A prior focused answer is already legal runtime evidence.  Do
            # not force a second user interruption after a generic rejection
            # when repair should first re-audit SQL against that answer.
            and not self._user_answer_text(turn.history)
            and (
                not isinstance(query_spec, Mapping)
                or query_spec_requires_first_answer
            )
        )
        must_submit = (
            self.external_feedback_repair.require_direct_fix_for_execution_errors
            and packet.get("failure_class") in {"execution_binding", "execution_type"}
            and "submit_sql" in allowed
        )
        prompt = {
            "instruction": (
                "Do not write SQL yet. Diagnose the rejected candidate and return "
                "exactly one ExternalRepairPlan JSON object. changed_assumption must "
                "name a concrete prior interpretation to replace. evidence_used may "
                "refer only to objective, public schema, public knowledge, user answer, "
                "or runtime feedback. If recommended_action is ask_user, ask one concise "
                "business question, not a question about database columns. When a "
                "semantic contract is present, repair_target_slot must name one listed "
                "slot. Frame the question as a choice between concrete business rules or "
                "candidate formulas supported by public evidence; do not ask a broad "
                "question that leaves several independent rules unresolved. If the repair "
                "packet contains grounded_business_rules, those definitions are already "
                "confirmed. Do not ask the user to choose their formula, threshold, or "
                "classification; use them when repairing SQL."
            ),
            "required_shape": {
                "failure_class": str(packet.get("failure_class") or ""),
                "changed_assumption": "string",
                "evidence_used": ["objective|schema|knowledge|user_answer|runtime_feedback"],
                "recommended_action": "ask_user|submit_sql",
                "clarification_question": "string or empty",
                "repair_target_slot": "one semantic-contract slot or empty",
            },
            "allowed_actions": allowed,
            "must_request_clarification": must_clarify,
            "must_submit_corrected_sql": must_submit,
            "repair_packet": dict(packet),
        }
        planning_messages = [
            *messages,
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ]
        payload, usage = self._request_json(planning_messages, max_tokens=500)
        try:
            return self._validate_external_repair_plan(
                payload, turn, packet, must_clarify, must_submit,
                require_target_slot=bool(packet.get("semantic_contract")) and must_clarify,
            ), usage
        except ValueError as exc:
            # A plan is an internal safety boundary. Let the model correct an
            # invalid plan once rather than converting a recoverable planning
            # mistake into a caller-visible task failure.
            retry_payload, retry_usage = self._request_json(
                [
                    *planning_messages,
                    {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
                    {
                        "role": "user",
                        "content": (
                            "That ExternalRepairPlan is invalid: " + str(exc)
                            + ". Return a corrected plan that obeys every required field "
                            "and action constraint."
                        ),
                    },
                ],
                max_tokens=500,
            )
            try:
                return self._validate_external_repair_plan(
                    retry_payload, turn, packet, must_clarify, must_submit,
                    require_target_slot=bool(packet.get("semantic_contract")) and must_clarify,
                ), self._sum_usage(usage, retry_usage)
            except ValueError:
                # A second malformed internal plan must not turn a model output
                # protocol error into an infrastructure outage. Preserve the
                # caller's action budget and use only already-visible evidence.
                return self._fallback_external_repair_plan(
                    turn, packet, must_clarify, must_submit
                ), self._sum_usage(usage, retry_usage)

    @staticmethod
    def _fallback_external_repair_plan(
        turn: InteractiveExtractionTurn,
        packet: Mapping[str, Any],
        must_clarify: bool,
        must_submit: bool,
    ) -> dict[str, Any]:
        """Return a protocol-safe repair route after two invalid model plans."""
        allowed = set(turn.allowed_actions)
        if must_clarify and "ask_user" in allowed:
            slots = [
                str(item.get("name") or "")
                for item in (packet.get("semantic_contract") or {}).get("required_slots", [])
                if isinstance(item, Mapping) and str(item.get("name") or "")
            ]
            target_slot = slots[0] if slots else ""
            return {
                "failure_class": str(packet.get("failure_class") or ""),
                "changed_assumption": (
                    "The rejected SQL may depend on an unconfirmed business rule."
                ),
                "evidence_used": ["objective", "runtime_feedback"],
                "recommended_action": "ask_user",
                "clarification_question": (
                    "Please clarify the business rule, calculation, threshold, or "
                    "classification that should determine the result for: "
                    + str(turn.objective or turn.feedback).strip()[:400]
                ),
                "repair_target_slot": target_slot,
            }
        if "submit_sql" not in allowed:
            raise ValueError("No protocol-safe repair action is available.")
        return {
            "failure_class": str(packet.get("failure_class") or ""),
            "changed_assumption": (
                "The rejected SQL must be materially re-audited using the existing "
                "objective, user answers, public evidence, and runtime feedback."
            ),
            "evidence_used": ["objective", "runtime_feedback", "user_answer"],
            "recommended_action": "submit_sql",
            "clarification_question": "",
            "repair_target_slot": "",
        }

    def _request_decision(
        self,
        messages: list[dict[str, str]],
        turn: InteractiveExtractionTurn,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        def validate(payload: Mapping[str, Any]) -> dict[str, Any]:
            action = str(payload.get("action") or "").strip()
            if action not in turn.allowed_actions:
                raise ValueError(
                    f"Model selected disallowed action {action!r}; "
                    f"allowed={list(turn.allowed_actions)!r}"
                )
            arguments = payload.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise ValueError("Interactive action arguments must be a JSON object.")
            if action == "ask_user" and not str(arguments.get("text") or "").strip():
                raise ValueError("ask_user requires a non-empty text argument.")
            if action in {"execute_sql", "submit_sql"} and not self._sql_argument(arguments):
                raise ValueError(f"{action} requires a non-empty sql or text argument.")
            return {"action": action, "arguments": arguments}

        usage = self._empty_usage()
        try:
            payload, usage = self._request_json(messages, max_tokens=1200)
            return validate(payload), usage
        except ValueError as exc:
            # OpenAI-compatible gateways can occasionally ignore json_object
            # after a long repair context. One bounded format retry is safer
            # than turning a recoverable output-shape error into task failure.
            retry_messages = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        "Your previous response was not a valid allowed action: "
                        + str(exc)
                        + ". Return JSON only: {\"action\": one allowed action, "
                        "\"arguments\": object}. Do not include explanation."
                    ),
                },
            ]
            retry_payload, retry_usage = self._request_json(
                retry_messages, max_tokens=1200
            )
            return validate(retry_payload), self._sum_usage(usage, retry_usage)

    def _request_json(
        self, messages: Sequence[Mapping[str, str]], *, max_tokens: int
    ) -> tuple[dict[str, Any], dict[str, int]]:
        def request_body(request_messages: Sequence[Mapping[str, str]]) -> dict[str, Any]:
            instruction = {"role": "system", "content": "Return exactly one valid json object."}
            prompt_mode = getattr(self, "structured_output_mode", "json_object") == "prompt"
            outgoing = ([instruction, *request_messages] if prompt_mode else
                        [*request_messages, {**instruction, "role": "user"}])
            payload = {
                "model": self.model, "temperature": 0, "max_tokens": max_tokens,
                "stream": False, "messages": outgoing,
            }
            if not prompt_mode:
                payload["response_format"] = {"type": "json_object"}
            if getattr(self, "disable_reasoning", False):
                payload["enable_thinking"] = False
            request_kwargs = {
                "headers": {
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                "json": payload,
                "timeout": self.timeout_seconds,
            }
            for attempt in range(self._MAX_TRANSIENT_REQUEST_RETRIES + 1):
                try:
                    response = requests.post(
                        self.api_base + "/chat/completions", **request_kwargs
                    )
                except requests.RequestException as exc:
                    if attempt >= self._MAX_TRANSIENT_REQUEST_RETRIES:
                        raise RuntimeError(
                            "Interactive SQL model request failed after transient retries: "
                            f"{type(exc).__name__}: {exc}"
                        ) from exc
                    time.sleep(0.5 * (2**attempt))
                    continue
                text = response.text if isinstance(response.text, str) else ""
                upstream_route_error = (
                    response.status_code == 400 and '"upstream_error"' in text
                    and "unknown provider for model" in text.lower()
                )
                if (response.status_code in self._TRANSIENT_HTTP_STATUSES or upstream_route_error) and attempt < self._MAX_TRANSIENT_REQUEST_RETRIES:
                    overloaded = bool(re.search(r"system[ _]cpu[ _]overloaded", text, re.IGNORECASE))
                    time.sleep((5.0 if overloaded else 0.5) * (2**attempt))
                    continue
                if response.status_code >= 400:
                    raise RuntimeError(
                        "Interactive SQL model error "
                        f"{response.status_code}: {self._safe_response_preview(text)}"
                    )
                try:
                    body = response.json()
                    if not isinstance(body, dict):
                        raise ValueError("Expected a completion object")
                    return body
                except ValueError as error:
                    if text.lstrip().startswith("data:"):
                        try:
                            return self._completion_from_sse(text)
                        except ValueError as framing_error:
                            raise RuntimeError("Malformed streamed completion; usage may be unknown.") from framing_error
                    if attempt < self._MAX_TRANSIENT_REQUEST_RETRIES:
                        time.sleep(0.5 * (2**attempt))
                        continue
                    raise RuntimeError(
                        "Interactive SQL model returned a non-JSON response: "
                        + self._safe_response_preview(text)
                    ) from error
            raise AssertionError("Transient request retry loop unexpectedly ended.")

        def usage_from_body(body: Mapping[str, Any]) -> dict[str, int]:
            usage = body.get("usage") or {}
            details = usage.get("prompt_tokens_details") or {}
            return {
                "input_tokens": int(usage.get("prompt_tokens") or 0),
                "output_tokens": int(usage.get("completion_tokens") or 0),
                "cached_input_tokens": int(details.get("cached_tokens") or 0),
            }

        def parse(body: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
            choice = (body.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            return self._json_object(message.get("content")), usage_from_body(body)

        first_body = request_body(messages)
        try:
            return parse(first_body)
        except ValueError:
            # This covers every structured stage (QuerySpec, repair plan, and
            # action decision), not only the final action. The retry carries no
            # new task evidence and only restates the output protocol.
            retry_body = request_body(
                [
                    *messages,
                    {
                        "role": "user",
                        "content": "Return one valid JSON object only. No prose or Markdown.",
                    },
                ]
            )
            payload, retry_usage = parse(retry_body)
            return payload, self._sum_usage(usage_from_body(first_body), retry_usage)

    def _safe_response_preview(self, text: str) -> str:
        preview = str(text).replace(self.api_key, "[redacted]") if self.api_key else str(text)
        preview = re.sub(r"(?i)bearer\s+\S+|\bsk-[A-Za-z0-9_-]+", "[redacted]", preview)
        return preview[:300]

    @staticmethod
    def _completion_from_sse(text: str) -> dict[str, Any]:
        content: list[str] = []
        usage: dict[str, Any] = {}
        saw_choice = False
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                continue
            event = json.loads(data)
            if not isinstance(event, dict) or event.get("error"):
                raise ValueError("Invalid completion event")
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            for choice in event.get("choices") or []:
                if choice.get("index", 0) != 0:
                    continue
                saw_choice = True
                delta = choice.get("delta") or choice.get("message") or {}
                value = delta.get("content")
                if isinstance(value, str):
                    content.append(value)
        if not saw_choice:
            raise ValueError("Stream contains no completion choice")
        return {"choices": [{"message": {"content": "".join(content)}}], "usage": usage}

    def _request_grounded_query_spec(
        self,
        turn: InteractiveExtractionTurn,
        contract: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Plan the user-visible result contract before SQL generation.

        The planner sees exactly the same public task material as the SQL
        action stage.  Its job is to surface unknown business facts instead of
        silently choosing them; it never receives executable results, gold
        SQL, test cases, benchmark labels, or task-specific rules.
        """
        accepted_ledger = self._accepted_query_ledger(turn.history)
        phase_delta = {
            "preserve_accepted_projection": bool(
                accepted_ledger
                and self._follow_up_requests_preservation(turn.objective)
            ),
            "accepted_output_names": accepted_ledger.get("output_names", []),
        }
        prompt = {
            "instruction": (
                "Build a compact GroundedQuerySpec before any SQL is written. "
                "Use only the objective, supplied public schema/business knowledge, "
                "and prior user answers. Do not infer hidden business rules. For every "
                "formula, classification, threshold, boolean condition, temporal rule, "
                "aggregation, output field, rounding, Top-N, and ordering requirement, "
                "record either a public/user evidence source or unknown. If one unknown "
                "business fact blocks a correct query, provide one focused clarification "
                "question asking for the complete rule. Do not mention tables or columns "
                "in that question. Return JSON only; never return SQL."
            ),
            "required_shape": {
                "entity_grain": "string",
                "required_outputs": ["string"],
                "derived_rules": [
                    {
                        "name": "string",
                        "rule": "string",
                        "evidence": "public_knowledge|user_answer|objective|unknown",
                    }
                ],
                "aggregation_and_time": ["string"],
                "ordering_and_limit": ["string"],
                "clarification_question": "string or empty",
            },
            "objective": turn.objective,
            "public_schema_and_knowledge": dict(turn.initial_context),
            "prior_user_answers": self._user_answer_text(turn.history),
            "semantic_contract": dict(contract),
            "phase_delta": phase_delta,
        }
        payload, usage = self._request_json(
            [
                {"role": "system", "content": self._system_prompt()},
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
            max_tokens=700,
        )
        return self._validate_grounded_query_spec(
            payload, phase_delta, objective=turn.objective
        ), usage

    @staticmethod
    def _validate_grounded_query_spec(
        payload: Mapping[str, Any], phase_delta: Mapping[str, Any], *, objective: str
    ) -> dict[str, Any]:
        """Keep the planning artifact bounded and safe to echo into a session."""
        outputs = payload.get("required_outputs") or []
        rules = payload.get("derived_rules") or []
        aggregation = payload.get("aggregation_and_time") or []
        ordering = payload.get("ordering_and_limit") or []
        explicit_rank_output = bool(
            re.search(
                r"\b(?:show|display|include|return|list)\s+(?:(?:the|their)\s+)?rank(?:ing)?\b"
                r"|\brank(?:ing)?\s+(?:column|position)\b"
                r"|\brank\s+alongside\b",
                str(objective or "").lower(),
            )
        )
        clean_outputs = [
            str(item).strip()[:240] for item in outputs if str(item).strip()
        ]
        if not explicit_rank_output:
            clean_outputs = [
                item for item in clean_outputs
                if re.sub(r"[^a-z]", "", item.lower()) not in {"rank", "ranking"}
            ]
        return {
            "entity_grain": str(payload.get("entity_grain") or "").strip()[:400],
            "required_outputs": clean_outputs[:10],
            "derived_rules": [
                {
                    "name": str(item.get("name") or "").strip()[:160],
                    "rule": str(item.get("rule") or "").strip()[:500],
                    "evidence": str(item.get("evidence") or "unknown").strip()[:40],
                }
                for item in rules
                if isinstance(item, Mapping)
            ][:10],
            "aggregation_and_time": [str(item).strip()[:240] for item in aggregation if str(item).strip()][:8],
            "ordering_and_limit": [str(item).strip()[:240] for item in ordering if str(item).strip()][:8],
            "clarification_question": str(
                payload.get("clarification_question") or ""
            ).strip()[:600],
            "phase_delta": dict(phase_delta),
        }

    def _initial_prompt(
        self,
        turn: InteractiveExtractionTurn,
        semantic_contract: Mapping[str, Any] | None = None,
        query_spec: Mapping[str, Any] | None = None,
    ) -> str:
        payload = {
            "task_id": turn.task_id,
            "mode": turn.mode,
            "phase": turn.phase,
            "objective": turn.objective,
            "schema_and_knowledge": dict(turn.initial_context),
            "allowed_actions": {
                name: turn.action_descriptions.get(name, "")
                for name in turn.allowed_actions
            },
            "budget_remaining": turn.budget_remaining,
            "reserved_submit_budget": turn.reserved_submit_budget,
            "submission_remaining": turn.submission_remaining,
            "clarification_remaining": turn.clarification_remaining,
        }
        if semantic_contract:
            payload["semantic_contract"] = dict(semantic_contract)
            payload["instruction_for_contract"] = (
                "Treat every required slot as an obligation. Use only the cited "
                "public evidence for formulas and business rules. If a required "
                "slot is unresolved, ask one focused question that can resolve it."
            )
            ledger = semantic_contract.get("evidence_ledger") or {}
            rules = ledger.get("grounded_business_rules") if isinstance(ledger, Mapping) else []
            if rules:
                payload["authoritative_business_rules"] = rules
                payload["instruction_for_grounded_rules"] = (
                    "These named public definitions are already confirmed. Implement their "
                    "formula, threshold, and logical conditions directly. Do not ask the user "
                    "to choose a rule that appears here; ask only about another required slot "
                    "with no named public definition."
                )
            accepted = self._latest_accepted_submission(turn.history)
            if accepted and self.semantic_contract.preserve_accepted_phase:
                payload["accepted_previous_phase_sql"] = accepted
                payload["instruction_for_follow_up"] = (
                    "The previous phase SQL was accepted. Preserve its validated "
                    "entity, filters, joins, and metric definitions unless the new "
                    "objective explicitly replaces one of them."
                )
        if query_spec:
            payload["grounded_query_spec"] = dict(query_spec)
            payload["instruction_for_query_spec"] = (
                "Treat this as a delivery checklist. Preserve every confirmed item, "
                "resolve an explicitly unknown business fact through the legal user "
                "action before guessing, and do not add unrequested output fields."
            )
        return "Start this interactive extraction task.\n" + json.dumps(
            payload, ensure_ascii=False, default=str
        )

    def _runtime_feedback(
        self,
        turn: InteractiveExtractionTurn,
        session: _Session,
        packet: Mapping[str, Any] | None = None,
    ) -> str:
        packet = packet or self._repair_packet(turn, session)
        payload = {
            "objective": turn.objective,
            "latest_feedback": turn.feedback,
            "allowed_actions": list(turn.allowed_actions),
            "budget_remaining": turn.budget_remaining,
            "reserved_submit_budget": turn.reserved_submit_budget,
            "submission_remaining": turn.submission_remaining,
            "clarification_remaining": turn.clarification_remaining,
            "debug_attempt": turn.debug_attempt,
            "latest_action": dict(turn.history[-1]) if turn.history else {},
            "active_external_repair_plan": session.active_repair_plan,
        }
        if packet.get("failure_class") != "none":
            payload["repair_packet"] = packet
        # The conversation already contains the initial contract. Send later
        # replacements only when public evidence actually changes it.
        previous = getattr(session, "sent_context_fingerprints", None)
        for name, value in (("semantic_contract", session.semantic_contract),
                            ("grounded_query_spec", session.query_spec)):
            fingerprint = self._context_fingerprint(value)
            if previous is not None and previous.get(name) != fingerprint:
                payload[name] = value
                previous[name] = fingerprint
        return "Runtime feedback for the same task phase:\n" + json.dumps(
            payload, ensure_ascii=False, default=str
        )

    @staticmethod
    def _context_fingerprint(value: Mapping[str, Any]) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()

    @staticmethod
    def _validate_external_repair_plan(
        plan: Mapping[str, Any],
        turn: InteractiveExtractionTurn,
        packet: Mapping[str, Any],
        must_clarify: bool,
        must_submit: bool = False,
        require_target_slot: bool = False,
    ) -> dict[str, Any]:
        changed = str(plan.get("changed_assumption") or "").strip()
        action = str(plan.get("recommended_action") or "").strip()
        question = str(plan.get("clarification_question") or "").strip()
        target_slot = str(plan.get("repair_target_slot") or "").strip()
        if not changed:
            raise ValueError("ExternalRepairPlan must name a changed_assumption.")
        if action not in turn.allowed_actions:
            raise ValueError(
                f"ExternalRepairPlan selected unavailable action {action!r}."
            )
        if must_clarify and action != "ask_user":
            raise ValueError(
                "ExternalRepairPlan must request clarification after a generic rejection."
            )
        if must_submit and action != "submit_sql":
            raise ValueError(
                "ExternalRepairPlan must directly fix a deterministic execution error."
            )
        if action == "ask_user" and not question:
            raise ValueError(
                "ExternalRepairPlan must include a focused clarification_question."
            )
        if action == "ask_user" and re.search(
            r"\b(?:table|column|join|foreign\s+key|database|schema|link\s+records?)\b",
            question,
            re.IGNORECASE,
        ):
            raise ValueError(
                "ExternalRepairPlan clarification must ask for a business rule, not schema mechanics."
            )
        if require_target_slot:
            slots = {
                str(item.get("name") or "")
                for item in (packet.get("semantic_contract") or {}).get("required_slots", [])
                if isinstance(item, Mapping)
            }
            if not target_slot or target_slot not in slots:
                raise ValueError(
                    "ExternalRepairPlan must target one unresolved semantic-contract slot."
                )
        evidence = plan.get("evidence_used") or []
        if not isinstance(evidence, list):
            evidence = [str(evidence)]
        return {
            "failure_class": str(packet.get("failure_class") or ""),
            "changed_assumption": changed,
            "evidence_used": [str(item) for item in evidence[:5]],
            "recommended_action": action,
            "clarification_question": question,
            "repair_target_slot": target_slot,
        }

    @staticmethod
    def _latest_action_is_failed_submission(history: Sequence[Mapping[str, Any]]) -> bool:
        if not history:
            return False
        latest = history[-1]
        response = latest.get("response") or {}
        return (
            str(latest.get("action") or "") == "submit_sql"
            and isinstance(response, Mapping)
            and not bool(response.get("passed"))
        )

    @staticmethod
    def _latest_action_is_user_answer(history: Sequence[Mapping[str, Any]]) -> bool:
        return bool(history) and str(history[-1].get("action") or "") == "ask_user"

    @staticmethod
    def _empty_usage() -> dict[str, int]:
        return {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}

    def _repair_packet(
        self, turn: InteractiveExtractionTurn, session: _Session
    ) -> dict[str, Any]:
        latest = dict(turn.history[-1]) if turn.history else {}
        response = latest.get("response") or {}
        action = str(latest.get("action") or "")
        if action == "execute_sql" and isinstance(response, Mapping) and response.get("success") is False:
            message = str(response.get("error") or response.get("message") or "")
            sql = self._sql_argument(latest.get("arguments") or {})
            failure = self._failure_class(message, [])
            if "only select queries allowed" in message.lower():
                failure = "execution_tool_boundary"
            elif failure == "semantic_contract_gap":
                failure = "execution_error"
            return {
                "source_action": "execute_sql", "failure_class": failure,
                "previous_sql": sql, "execution_message": message[:600],
                "guidance": [
                    "Repair the reported execution or tool-boundary error using public evidence.",
                    "An execution error is not a new business rule; do not invent a user requirement.",
                    "Use only currently allowed actions and preserve the submission budget.",
                ],
            }
        failed = action == "submit_sql" and isinstance(response, Mapping) and not bool(
            response.get("passed")
        )
        if not failed:
            return {"failure_class": "none"}

        previous_sql = self._sql_argument(latest.get("arguments") or {})
        projected = self._projected_columns(previous_sql)
        schema = str((turn.initial_context or {}).get("schema") or "")
        identifiers = self._identifier_candidates(schema)
        execution_message = str(response.get("message") or "")
        binding_issues = self._schema_binding_issues(previous_sql, schema)
        fingerprint = self._fingerprint(previous_sql)
        if fingerprint:
            session.failed_sql_fingerprints.add(fingerprint)
        return {
            "failure_class": self._failure_class(
                execution_message, binding_issues
            ),
            "previous_sql": previous_sql,
            "projected_expressions": projected,
            "identifier_candidates_from_schema": identifiers,
            "execution_message": execution_message[:600],
            "schema_binding_diagnostics": binding_issues,
            "unresolved_objective_slots": self._objective_slots(turn.objective),
            "semantic_contract": dict(session.semantic_contract),
            "grounded_query_spec": dict(session.query_spec),
            "evidence_ledger": dict(
                (session.semantic_contract or {}).get("evidence_ledger") or {}
            ),
            "previous_sql_contract_issues": self._semantic_submission_issues(
                {"action": "submit_sql", "arguments": {"sql": previous_sql}},
                session.semantic_contract,
            ) if session.semantic_contract else [],
            "guidance": [
                "State which assumption you are changing before proposing SQL.",
                "Use only schema-supported tables and columns.",
                "Re-evaluate objective entity/grain, projection, joins, predicates, aggregation, and ordering.",
                "Do not repeat an equivalent SQL or make alias-only changes.",
            ],
            **(
                {
                    "schema_relationship_candidates": self._schema_relationship_candidates(
                        schema
                    ),
                    "join_evidence": self._join_evidence(previous_sql, schema),
                    "join_evidence_note": (
                        "These are high-confidence lexical candidates inferred from "
                        "public DDL only. They are evidence, not mandatory joins; use "
                        "them only when they support the objective and SQL semantics."
                    ),
                }
                if getattr(
                    getattr(self, "semantic_contract", None),
                    "include_join_evidence_in_repair",
                    False,
                )
                else {}
            ),
        }

    def _build_semantic_contract(
        self, turn: InteractiveExtractionTurn
    ) -> dict[str, Any]:
        """Derive public, generic SQL obligations without deciding their values.

        This is intentionally a compact checklist rather than an answer
        generator.  Formula values and schema links remain model decisions
        backed by public context or a user answer.
        """
        objective = str(turn.objective or "").strip()
        text = objective.lower()
        required_slots = [
            {"name": "target_entity_and_grain", "source": "objective"},
            {"name": "requested_projection", "source": "objective"},
        ]
        if re.search(r"\b(?:average|avg|sum|total|count|maximum|minimum|highest|lowest)\b", text):
            required_slots.append({"name": "metric_or_aggregation", "source": "objective"})
        if re.search(r"\b(?:with|whose|where|exceeding|below|above|between|after|before|over|under)\b", text):
            required_slots.append({"name": "filter_or_temporal_rule", "source": "objective"})
        if re.search(r"\b(?:latest|most recent|current)\b", text):
            required_slots.append({"name": "latest_or_current_selection", "source": "objective"})
        if re.search(r"\b(?:rank|ranking|top|biggest)\b", text):
            required_slots.append({"name": "ranking_or_limit", "source": "objective"})
        if re.search(r"\b(?:score|index|ratio|efficiency|severity|risk)\b", text):
            required_slots.append({"name": "business_metric_definition", "source": "objective"})

        deterministic_checks: list[dict[str, Any]] = []
        # "Rank them from highest to lowest" normally asks for result ordering,
        # while "show the rank" asks for an additional rank-valued column.  Do
        # not turn the former into an unnecessary projection: strict consumers
        # may reject otherwise correct results with an extra column.
        rank_column_requested = bool(
            re.search(
                r"\b(?:show|display|include|return|list)\s+(?:(?:the|their)\s+)?rank(?:ing)?\b"
                r"|\brank(?:ing)?\s+(?:column|position)\b"
                r"|\brank\s+alongside\b",
                text,
            )
        )
        rank_or_order_requested = bool(
            re.search(
                r"\brank(?:ing)?\b|\b(?:highest|lowest)\s+to\s+"
                r"(?:highest|lowest)\b|\b(?:ascending|descending)\b",
                text,
            )
        )
        if rank_column_requested:
            deterministic_checks.append(
                {
                    "kind": "rank_expression",
                    "reason": "The objective explicitly asks to display a rank value.",
                }
            )
        elif rank_or_order_requested:
            deterministic_checks.append(
                {
                    "kind": "order_by",
                    "reason": "The objective explicitly asks for an ordered result.",
                }
            )
        top_match = re.search(r"\btop\s+(\d+)\b", text)
        if top_match:
            deterministic_checks.append(
                {
                    "kind": "limit",
                    "value": int(top_match.group(1)),
                    "reason": f"The objective explicitly asks for top {top_match.group(1)}.",
                }
            )
        if re.search(r"\b(?:number|count)\s+of\s+(?:different|distinct|unique)\b", text):
            deterministic_checks.append(
                {
                    "kind": "count_distinct",
                    "reason": "The objective explicitly requests a count of different values.",
                }
            )

        knowledge = str((turn.initial_context or {}).get("external_knowledge") or "")
        evidence_text = "\n".join(
            [objective, *self._user_answer_text(turn.history)]
        )
        relevant_knowledge = self._relevant_knowledge_evidence(
            evidence_text, knowledge, limit=self.semantic_contract.evidence_limit
        )
        evidence_ledger = self._build_evidence_ledger(
            required_slots,
            relevant_knowledge,
            evidence_text=evidence_text,
            schema=str((turn.initial_context or {}).get("schema") or ""),
        )
        if not self.semantic_contract.enforce_formula_provenance:
            # Keep the public ledger observable for every interactive caller,
            # but make SQL blocking an explicit opt-in capability.
            evidence_ledger["formula_requirements"] = []
        relationship_outputs = self._relationship_output_requirements(
            str((turn.initial_context or {}).get("schema") or ""), evidence_text
        )
        if not self.semantic_contract.enforce_relationship_output_contract:
            relationship_outputs = []
        return {
            "objective": objective,
            "required_slots": required_slots,
            "deterministic_checks": deterministic_checks,
            "relevant_public_knowledge": relevant_knowledge,
            "evidence_ledger": evidence_ledger,
            "relationship_output_requirements": relationship_outputs,
        }

    @classmethod
    def _relationship_output_requirements(
        cls, schema: str, evidence_text: str
    ) -> list[dict[str, Any]]:
        """Find requested associated entities that need a descriptive join.

        This does not choose the descriptive column. It only points out that a
        reference key such as ``mktref`` cannot satisfy a request for an
        associated market when the corresponding ``markets`` table is absent.
        The candidate relationship is derived from public DDL name conventions.
        """
        requested = {
            cls._singular(word.lower())
            for word in re.findall(
                r"\b(?:associated|related)\s+(?:to\s+)?([A-Za-z_]+)",
                evidence_text or "",
                flags=re.IGNORECASE,
            )
        }
        if not requested:
            return []
        catalog = cls._schema_catalog(schema)
        requirements: list[dict[str, Any]] = []
        for table, columns in catalog.items():
            if cls._singular(table) not in requested:
                continue
            target_keys = [
                column for column in columns
                if re.search(r"(?:registry|key|index|id)$", column)
            ]
            for key in target_keys:
                stem = re.sub(r"(?:registry|key|index|id)$", "", key)
                if len(stem) < 2:
                    continue
                foreign_columns = sorted(
                    column
                    for source_columns in catalog.values()
                    for column in source_columns
                    if column.endswith("ref") and column[:-3] == stem
                )
                if foreign_columns:
                    requirements.append(
                        {
                            "entity_table": table,
                            "canonical_alias": cls._singular(table),
                            "foreign_columns": foreign_columns[:4],
                            "target_key": key,
                        }
                    )
                    break
        return requirements[:4]

    @staticmethod
    def _singular(value: str) -> str:
        text = str(value or "").lower().strip()
        return text[:-1] if text.endswith("s") and len(text) > 3 else text

    def _public_evidence_repair_plan(
        self,
        turn: InteractiveExtractionTurn,
        packet: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Route a semantic retry to already-public business documentation.

        A generic external rejection does not reveal an answer.  It can still
        be handled without another planning call when the public task context
        contains a formula, threshold, or rule for a named required slot.  The
        following SQL is still generated by the model; this method only makes
        the evidence and changed assumption explicit.
        """
        if (
            not self.semantic_contract.enabled
            or not self.semantic_contract.prefer_public_evidence_on_rejection
            or str(packet.get("failure_class") or "") != "semantic_contract_gap"
            or "submit_sql" not in turn.allowed_actions
        ):
            return None
        ledger = packet.get("evidence_ledger") or {}
        slots = ledger.get("slots") if isinstance(ledger, Mapping) else None
        if not isinstance(slots, Sequence):
            return None
        for slot in slots:
            if not isinstance(slot, Mapping):
                continue
            if str(slot.get("status") or "") != "public_evidence_available":
                continue
            name = str(slot.get("name") or "").strip()
            evidence = slot.get("evidence") or []
            if not name or not evidence:
                continue
            return {
                "failure_class": "semantic_contract_gap",
                "changed_assumption": (
                    f"The rejected SQL did not sufficiently ground {name} in the "
                    "public business documentation."
                ),
                "evidence_used": ["knowledge"],
                "recommended_action": "submit_sql",
                "clarification_question": "",
                "repair_target_slot": name,
                "public_evidence": list(evidence)[:2],
            }
        return None

    @staticmethod
    def _build_evidence_ledger(
        required_slots: Sequence[Mapping[str, Any]],
        knowledge: Sequence[str],
        *,
        evidence_text: str,
        schema: str,
    ) -> dict[str, Any]:
        """Bind named business metrics to matching public definitions only.

        A nearby definition is not evidence for every semantic slot.  This
        routine matches a title or abbreviation occurring in the objective or a
        user answer, then retains only identifiers that actually occur in the
        public schema.  It never infers an unmentioned formula or join.
        """
        rule_markers = re.compile(
            r"\b(?:formula|defined as|definition|calculated|calculation|"
            r"threshold|criteria|equals|equal to|ratio|score|index|risk level)\b",
            re.IGNORECASE,
        )
        evidence = [
            re.sub(r"\s+", " ", str(chunk)).strip()[:700]
            for chunk in knowledge
            if rule_markers.search(str(chunk or ""))
        ][:3]
        slots: list[dict[str, Any]] = []
        for item in required_slots:
            name = str(item.get("name") or "")
            is_business_rule = name in {
                "business_metric_definition",
                "filter_or_temporal_rule",
                "latest_or_current_selection",
            }
            if not is_business_rule:
                continue
            slots.append(
                {
                    "name": name,
                    "status": (
                        "public_evidence_available" if evidence else "needs_confirmation"
                    ),
                    "evidence": evidence,
                }
            )
        schema_columns = set().union(
            *InteractiveSQLAgent._schema_catalog(schema).values()
        ) if InteractiveSQLAgent._schema_catalog(schema) else set()
        context_tokens = {
            token.lower()
            for token in re.findall(r"[A-Za-z][A-Za-z0-9_]{1,}", evidence_text)
        }
        formula_requirements: list[dict[str, Any]] = []
        matched_metric_ids: set[str] = set()
        for chunk in knowledge:
            try:
                record = json.loads(str(chunk))
            except (TypeError, ValueError):
                continue
            if not isinstance(record, Mapping):
                continue
            title = str(record.get("knowledge") or "").strip()
            definition = str(record.get("definition") or "").strip()
            if not title or not definition:
                continue
            title_tokens = {
                token.lower()
                for token in re.findall(r"[A-Za-z][A-Za-z0-9_]{1,}", title)
                if token.lower() not in {"the", "and", "of", "by", "score", "index", "rate"}
            }
            normalized_title = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
            exact_title = bool(normalized_title) and normalized_title in re.sub(
                r"[^a-z0-9]+", " ", evidence_text.lower()
            )
            abbreviation_match = any(
                len(token) >= 2 and token.isupper() and token.lower() in context_tokens
                for token in re.findall(r"\b[A-Z][A-Z0-9]{1,}\b", title)
            )
            lexical_match = len(title_tokens & context_tokens) >= 2
            if not (exact_title or abbreviation_match or lexical_match):
                continue
            identifiers = {
                token.lower()
                for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", definition)
                if token.lower() in schema_columns
            }
            if not identifiers:
                continue
            formula_requirements.append(
                {
                    "name": title,
                    "definition": re.sub(r"\s+", " ", definition)[:700],
                    "required_identifiers": sorted(identifiers),
                    "canonical_alias": InteractiveSQLAgent._metric_abbreviation(title),
                }
            )
            if record.get("id") is not None:
                matched_metric_ids.add(str(record["id"]))

        grounded_business_rules: list[dict[str, str]] = []
        for chunk in knowledge:
            try:
                record = json.loads(str(chunk))
            except (TypeError, ValueError):
                continue
            if not isinstance(record, Mapping) or str(record.get("type") or "") != "domain_knowledge":
                continue
            title = str(record.get("knowledge") or "").strip()
            definition = str(record.get("definition") or "").strip()
            children = record.get("children_knowledge")
            references_metric = isinstance(children, list) and bool(
                {str(child) for child in children} & matched_metric_ids
            )
            title_matches = InteractiveSQLAgent._knowledge_score(context_tokens, title) > 0
            if title and definition and (references_metric or title_matches):
                grounded_business_rules.append(
                    {
                        "name": title,
                        "definition": re.sub(r"\s+", " ", definition)[:700],
                    }
                )
        return {
            "slots": slots,
            "formula_requirements": formula_requirements[:3],
            "grounded_business_rules": grounded_business_rules[:3],
        }

    @staticmethod
    def _metric_abbreviation(title: str) -> str:
        """Extract an explicit public abbreviation, never invent one."""
        match = re.search(r"\(\s*([A-Z][A-Z0-9_]{1,})\s*\)", str(title or ""))
        return match.group(1).lower() if match else ""

    @staticmethod
    def _user_answer_text(history: Sequence[Mapping[str, Any]]) -> list[str]:
        answers: list[str] = []
        for row in history:
            if str(row.get("action") or "") != "ask_user":
                continue
            response = row.get("response") or {}
            if isinstance(response, Mapping):
                answer = str(response.get("answer") or "").strip()
                if answer:
                    answers.append(answer)
        return answers[-3:]

    @staticmethod
    def _latest_accepted_submission(
        history: Sequence[Mapping[str, Any]]
    ) -> str:
        for row in reversed(history):
            if str(row.get("action") or "") != "submit_sql":
                continue
            response = row.get("response") or {}
            if isinstance(response, Mapping) and bool(response.get("passed")):
                return InteractiveSQLAgent._sql_argument(row.get("arguments") or {})
        return ""

    @classmethod
    def _relevant_knowledge_evidence(
        cls, objective: str, knowledge: str, *, limit: int
    ) -> list[str]:
        """Return lexical matches plus their public knowledge dependencies.

        A customer data dictionary commonly defines a base metric first and a
        business classification in a later record that references that metric.
        Returning the dependency neighborhood is generic retrieval behavior:
        it uses only public record IDs and declared links, never a benchmark
        answer or task label.
        """
        query_tokens = cls._knowledge_tokens(objective)
        if not query_tokens or not knowledge:
            return []
        try:
            parsed = json.loads(knowledge)
        except (TypeError, ValueError):
            parsed = None
        if not isinstance(parsed, list) or not all(
            isinstance(item, Mapping) for item in parsed
        ):
            chunks = [
                chunk.strip() for chunk in re.split(r"\n\s*\n", knowledge) if chunk.strip()
            ]
            scored = [
                (cls._knowledge_score(query_tokens, chunk), chunk[:900])
                for chunk in chunks
            ]
            return [
                chunk for score, chunk in sorted(scored, key=lambda row: (-row[0], row[1]))
                if score > 0
            ][:max(0, limit)]

        records = [dict(item) for item in parsed]
        by_id = {
            str(item.get("id")): item
            for item in records
            if item.get("id") is not None
        }
        direct_scores = {
            str(item.get("id")): cls._knowledge_record_score(query_tokens, item)
            for item in records
            if item.get("id") is not None
        }
        # Keep only a few direct seeds. Their immediate parent classification is
        # often the actual business rule and must have room in the compact
        # context instead of being crowded out by loosely related metrics.
        seeds = [
            identifier
            for identifier, score in sorted(
                direct_scores.items(), key=lambda row: (-row[1], row[0])
            )
            if score > 0
        ][: max(1, min(3, limit))]
        if not seeds:
            return []
        related: set[str] = set(seeds)
        dependency_neighbors: set[str] = set()
        for identifier in list(seeds):
            record = by_id.get(identifier) or {}
            children_values = record.get("children_knowledge")
            for child in children_values if isinstance(children_values, list) else []:
                if str(child) in by_id:
                    related.add(str(child))
                    dependency_neighbors.add(str(child))
            for candidate_id, candidate in by_id.items():
                candidate_children = candidate.get("children_knowledge")
                children = {
                    str(value)
                    for value in (
                        candidate_children if isinstance(candidate_children, list) else []
                    )
                }
                if identifier in children:
                    related.add(candidate_id)
                    dependency_neighbors.add(candidate_id)
        ranked = sorted(
            related,
            key=lambda identifier: (
                0 if identifier in seeds else 1,
                0 if identifier in dependency_neighbors else 1,
                -direct_scores.get(identifier, 0),
                identifier,
            ),
        )
        return [
            json.dumps(by_id[identifier], ensure_ascii=False, default=str)[:900]
            for identifier in ranked[:max(0, limit)]
        ]

    @staticmethod
    def _knowledge_tokens(text: str) -> set[str]:
        stop_words = {
            "show", "with", "that", "their", "from", "each", "also", "list",
            "find", "please", "want", "have", "this", "these", "those", "then",
        }
        tokens = {
            InteractiveSQLAgent._knowledge_stem(token)
            for token in re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,}", text or "")
        }
        return {token for token in tokens if len(token) >= 3 and token not in stop_words}

    @staticmethod
    def _knowledge_stem(token: str) -> str:
        lowered = str(token or "").lower()
        for suffix in ("worthiness", "worthy", "iness", "ing", "ed", "es", "s"):
            if lowered.endswith(suffix) and len(lowered) - len(suffix) >= 4:
                return lowered[: -len(suffix)]
        return lowered

    @classmethod
    def _knowledge_score(cls, query_tokens: set[str], text: str) -> int:
        candidate = cls._knowledge_tokens(text)
        exact = len(query_tokens & candidate)
        # Prefix matching covers ordinary morphology such as trusted/trustworthy
        # while requiring at least five shared characters to avoid fuzzy guesses.
        related = sum(
            1
            for left in query_tokens
            if any(left[:5] == right[:5] for right in candidate if len(left) >= 5 and len(right) >= 5)
        )
        return exact * 3 + related

    @classmethod
    def _knowledge_record_score(
        cls, query_tokens: set[str], record: Mapping[str, Any]
    ) -> int:
        """Prefer a named definition over incidental prose-token overlap."""
        title = cls._knowledge_score(query_tokens, str(record.get("knowledge") or ""))
        description = cls._knowledge_score(
            query_tokens, str(record.get("description") or "")
        )
        definition = cls._knowledge_score(
            query_tokens, str(record.get("definition") or "")
        )
        # A metric/classification name is the caller's strongest intent signal.
        # Definitions are still useful tie-breakers but cannot let generic prose
        # outrank an exact title such as "Vendor Trust Index".
        return title * 10 + description * 2 + definition

    @staticmethod
    def _semantic_submission_issues(
        decision: Mapping[str, Any], contract: Mapping[str, Any]
    ) -> list[str]:
        """Report only objective requirements that can be checked structurally."""
        if str(decision.get("action") or "") != "submit_sql" or not contract:
            return []
        sql = InteractiveSQLAgent._sql_argument(decision.get("arguments") or {})
        if not sql:
            return []
        normalized = re.sub(r"\s+", " ", sql.lower())
        issues: list[str] = []
        checks = contract.get("deterministic_checks") or []
        for check in checks:
            if not isinstance(check, Mapping):
                continue
            kind = str(check.get("kind") or "")
            reason = str(check.get("reason") or "objective contract")
            if kind == "rank_expression" and not re.search(
                r"\b(?:rank|dense_rank|row_number)\s*\(", normalized
            ):
                issues.append(reason + " Include an explicit SQL ranking expression.")
            elif kind == "order_by" and not re.search(r"\border\s+by\b", normalized):
                issues.append(reason + " Include ORDER BY for the requested ordering.")
            elif kind == "limit":
                value = int(check.get("value") or 0)
                match = re.search(r"\blimit\s+(\d+)\b", normalized)
                if not match or int(match.group(1)) != value:
                    issues.append(reason + f" Include LIMIT {value} unless the objective's wording is explicitly reinterpreted.")
            elif kind == "count_distinct" and not re.search(
                r"\bcount\s*\(\s*distinct\b", normalized
            ):
                issues.append(reason + " Use COUNT(DISTINCT ...) for that requested count.")
        ledger = contract.get("evidence_ledger") or {}
        requirements = ledger.get("formula_requirements") if isinstance(ledger, Mapping) else []
        sql_identifiers = {
            token.lower()
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", sql)
        }
        for requirement in requirements if isinstance(requirements, Sequence) else []:
            if not isinstance(requirement, Mapping):
                continue
            required = {
                str(identifier).lower()
                for identifier in requirement.get("required_identifiers") or []
            }
            missing = sorted(required - sql_identifiers)
            if missing:
                issues.append(
                    "The public definition for "
                    + str(requirement.get("name") or "the requested metric")
                    + " is not fully represented in SQL; it is missing schema identifier(s): "
                    + ", ".join(missing[:6])
                    + "."
                )
                continue
            canonical_alias = str(requirement.get("canonical_alias") or "").lower()
            if canonical_alias:
                try:
                    tree = sqlglot.parse_one(sql, read="postgres")
                    aliases = {
                        str(select.alias_or_name or "").lower()
                        for select in InteractiveSQLAgent._select_expressions(tree)
                    }
                except Exception:
                    aliases = set()
                if canonical_alias not in aliases:
                    issues.append(
                        "The public metric "
                        + str(requirement.get("name") or "")
                        + " explicitly provides canonical output label "
                        + canonical_alias
                        + ". Alias that selected metric as "
                        + canonical_alias
                        + "."
                    )
        relationship_requirements = contract.get("relationship_output_requirements") or []
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
            used_tables = {
                str(table.name or "").lower() for table in tree.find_all(exp.Table)
            }
            sql_text = tree.sql(dialect="postgres", normalize=True, pretty=False).lower()
        except Exception:
            used_tables, sql_text = set(), sql.lower()
        for requirement in relationship_requirements if isinstance(relationship_requirements, Sequence) else []:
            if not isinstance(requirement, Mapping):
                continue
            target = str(requirement.get("entity_table") or "").lower()
            foreign_columns = [
                str(column).lower()
                for column in requirement.get("foreign_columns") or []
            ]
            if target and target not in used_tables and any(
                re.search(rf"\b{re.escape(column)}\b", sql_text)
                for column in foreign_columns
            ):
                issues.append(
                    "The request asks for an associated "
                    + target
                    + ", but SQL only uses relationship key "
                    + ", ".join(foreign_columns[:2])
                    + " without joining "
                    + target
                    + ". Join the associated entity and return an appropriate descriptive field."
                )
                continue
            canonical_alias = str(requirement.get("canonical_alias") or "").lower()
            if target not in used_tables or not canonical_alias:
                continue
            try:
                aliases = {
                    str(select.alias_or_name or "").lower()
                    for select in InteractiveSQLAgent._select_expressions(tree)
                }
            except Exception:
                aliases = set()
            expanded_aliases = {
                f"{canonical_alias}_name",
                f"{canonical_alias}_label",
                f"{canonical_alias}_title",
            }
            if canonical_alias not in aliases and aliases & expanded_aliases:
                issues.append(
                    "The requested associated "
                    + canonical_alias
                    + " is already selected. Alias its descriptive output as "
                    + canonical_alias
                    + " to match the requested entity, rather than expanding it to "
                    + ", ".join(sorted(aliases & expanded_aliases))
                    + "."
                )
        return issues

    @staticmethod
    def _phase_delta_submission_issues(
        decision: Mapping[str, Any], query_spec: Mapping[str, Any]
    ) -> list[str]:
        """Ensure an additive follow-up retains accepted result fields.

        This is intentionally limited to an explicit "also/alongside/previous"
        follow-up signal. Other follow-ups may legitimately replace the result
        contract, so they remain model decisions.
        """
        if str(decision.get("action") or "") != "submit_sql" or not query_spec:
            return []
        phase_delta = query_spec.get("phase_delta") or {}
        if not isinstance(phase_delta, Mapping) or not bool(
            phase_delta.get("preserve_accepted_projection")
        ):
            return []
        required = {
            str(name).lower()
            for name in phase_delta.get("accepted_output_names") or []
            if str(name).strip()
        }
        if not required:
            return []
        sql = InteractiveSQLAgent._sql_argument(decision.get("arguments") or {})
        try:
            statement = sqlglot.parse_one(sql, read="postgres")
        except sqlglot.errors.ParseError:
            return []
        select = statement.find(exp.Select)
        if not select:
            return []
        actual = {
            str(expression.alias_or_name).lower()
            for expression in select.expressions
            if expression.alias_or_name
        }
        missing = sorted(required - actual)
        if not missing:
            return []
        return [
            "This additive follow-up must preserve accepted output field(s): "
            + ", ".join(missing[:8])
            + "."
        ]

    @staticmethod
    def _failure_class(execution_message: str, binding_issues: Sequence[str]) -> str:
        message = str(execution_message or "").lower()
        if binding_issues or re.search(
            r"(?:column|relation|table) .* does not exist|missing from", message
        ):
            return "execution_binding"
        if re.search(
            r"function .* does not exist|operator .* does not exist|type .* does not exist|cannot cast|invalid input syntax",
            message,
        ):
            return "execution_type"
        return "semantic_contract_gap"

    @staticmethod
    def _objective_slots(objective: str) -> list[str]:
        """Return generic semantic checkpoints without deciding their values."""
        slots = ["target_entity_and_grain", "requested_projection"]
        text = str(objective or "").lower()
        if re.search(r"\b(?:average|avg|sum|total|count|maximum|minimum|highest|lowest)\b", text):
            slots.append("aggregation_or_metric")
        if re.search(r"\b(?:top|rank|first|last|latest|order|highest|lowest)\b", text):
            slots.append("ranking_or_order")
        if re.search(r"\b(?:where|with|whose|that|between|after|before|over|under|greater|less)\b", text):
            slots.append("filter_or_temporal_predicate")
        return slots

    @staticmethod
    def _identifier_candidates(schema: str) -> list[str]:
        candidates: list[str] = []
        for match in re.finditer(
            r"(?:\(|,)\s*\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s+[^,\n)]+",
            schema or "",
        ):
            name = match.group(1)
            normalized = name.lower()
            if any(token in normalized for token in ("id", "identifier", "key", "ref", "registry")):
                if name not in candidates:
                    candidates.append(name)
        return candidates[:24]

    @staticmethod
    def _projected_columns(sql: str) -> list[str]:
        if not sql:
            return []
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
            return [
                str(item.alias_or_name or item.sql())
                for item in InteractiveSQLAgent._select_expressions(tree)
            ]
        except Exception:
            return []

    @staticmethod
    def _select_expressions(tree: exp.Expression) -> list[exp.Expression]:
        """Return a projection only when the parsed statement contains SELECT.

        Interactive users can legitimately request data-changing SQL, and a
        model can also submit several statements at once.  sqlglot represents
        those as non-Select expressions (for example ``Block``), which do not
        expose ``.selects``.  Semantic output checks are not applicable there;
        leave executability and the external evaluator to handle them instead.
        """
        select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
        return list(select.expressions) if isinstance(select, exp.Select) else []

    def _is_non_substantive_rejected_submission(
        self,
        decision: Mapping[str, Any],
        turn: InteractiveExtractionTurn,
        session: _Session,
    ) -> bool:
        if str(decision.get("action") or "") != "submit_sql":
            return False
        candidate_sql = self._sql_argument(decision.get("arguments") or {})
        fingerprint = self._fingerprint(candidate_sql)
        if fingerprint and fingerprint in session.failed_sql_fingerprints:
            return True
        for row in reversed(turn.history):
            if str(row.get("action") or "") != "submit_sql":
                continue
            response = row.get("response") or {}
            if not isinstance(response, Mapping) or bool(response.get("passed")):
                continue
            previous_sql = self._sql_argument(row.get("arguments") or {})
            return not self._has_substantive_sql_change(previous_sql, candidate_sql)
        return False

    @staticmethod
    def _has_substantive_sql_change(previous_sql: str, candidate_sql: str) -> bool:
        """Reject structural duplicates without claiming semantic equivalence."""
        return may_change_sql_result(previous_sql, candidate_sql)

    @classmethod
    def _static_submission_issues(
        cls, decision: Mapping[str, Any], turn: InteractiveExtractionTurn
    ) -> list[str]:
        """Catch only deterministic pre-submit defects without changing semantics.

        The gate does not pick business semantics, joins, predicates, or an
        answer. It only checks SQL shape and references that can be disproved
        from the public task schema before a costly remote submission.
        """
        if str(decision.get("action") or "") != "submit_sql":
            return []
        sql = cls._sql_argument(decision.get("arguments") or {})
        if not sql:
            return ["submit_sql requires a non-empty sql argument"]
        try:
            sqlglot.parse_one(sql, read="postgres")
        except Exception as exc:
            return ["SQL is not parseable as PostgreSQL: " + str(exc)[:180]]
        schema = str((turn.initial_context or {}).get("schema") or "")
        return cls._schema_binding_issues(sql, schema)

    @staticmethod
    def _schema_binding_issues(sql: str, schema: str) -> list[str]:
        """Validate qualified table aliases against parseable CREATE TABLE DDL.

        Schema extraction is deliberately best-effort. If DDL cannot be parsed
        or a source is a CTE/derived relation, it produces no claim rather than
        a speculative false positive.
        """
        catalog = InteractiveSQLAgent._schema_catalog(schema)
        if not catalog:
            return []
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return []
        issues: list[str] = []
        from sqlglot.optimizer.scope import traverse_scope
        try:
            scopes = list(traverse_scope(tree))
            sources = {id(scope): {name.lower(): source for name, (_, source) in scope.selected_sources.items()}
                       for scope in scopes}
        except sqlglot.errors.OptimizeError:
            return []
        for scope in scopes:
            for column in scope.columns:
                qualifier, name = str(column.table or "").lower(), str(column.name or "").lower()
                if not qualifier or column.is_star:
                    continue
                owner = scope
                source = sources[id(owner)].get(qualifier)
                while source is None and owner.can_be_correlated and owner.parent is not None:
                    owner = owner.parent
                    source = sources.get(id(owner), {}).get(qualifier)
                # Derived/CTE columns and unknown schemas remain unverified.
                # A same-spelled alias elsewhere is not this column's owner.
                if not isinstance(source, exp.Table) or source.db or source.catalog:
                    continue
                columns = catalog.get(str(source.name or "").lower())
                if columns is not None and name not in columns:
                    issues.append(f"column {qualifier}.{name} is not present in the public schema for that alias")
        return list(dict.fromkeys(issues))[:6]

    @staticmethod
    def _schema_catalog(schema: str) -> dict[str, set[str]]:
        catalog: dict[str, set[str]] = {}
        # Some datasource gateways append example rows after each DDL block.
        # Parse each CREATE TABLE statement independently so one human-readable
        # sample cannot invalidate every otherwise valid table definition.
        statements: list[exp.Expression] = []
        ddl_blocks = re.findall(
            r"\bCREATE\s+TABLE\b.*?;", str(schema or ""), flags=re.IGNORECASE | re.DOTALL
        )
        for block in ddl_blocks:
            try:
                statements.append(sqlglot.parse_one(block, read="postgres"))
            except Exception:
                continue
        if not statements:
            try:
                statements = sqlglot.parse(str(schema or ""), read="postgres")
            except Exception:
                return catalog
        for statement in statements:
            if not isinstance(statement, exp.Create):
                continue
            target = statement.this
            if not isinstance(target, exp.Schema) or not isinstance(target.this, exp.Table):
                continue
            table_name = str(target.this.name or "").lower()
            columns = {
                str(column.this.name or "").lower()
                for column in target.expressions
                if isinstance(column, exp.ColumnDef) and column.this is not None
            }
            if table_name and columns:
                catalog[table_name] = columns
        return catalog

    @classmethod
    def _schema_relationship_candidates(cls, schema: str) -> list[dict[str, str]]:
        """Return relationships explicitly declared by public DDL.

        Many business schemas use opaque identifiers, so a name-based heuristic
        is not reliable enough to serve as repair evidence. An unsupported
        relationship stays unknown rather than being guessed. The candidates
        are optional evidence for a later repair turn and never block a SQL
        submission.
        """
        candidates: list[dict[str, str]] = []
        ddl_blocks = re.findall(
            r"\bCREATE\s+TABLE\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s*\((.*?)\);",
            str(schema or ""),
            flags=re.IGNORECASE | re.DOTALL,
        )
        foreign_key = re.compile(
            r"\bFOREIGN\s+KEY\s*\(\s*\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s*\)"
            r"\s*REFERENCES\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?"
            r"\s*\(\s*\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s*\)",
            flags=re.IGNORECASE,
        )
        for source_table, body in ddl_blocks:
            for source_column, target_table, target_column in foreign_key.findall(body):
                candidates.append(
                    {
                        "source_table": source_table.lower(),
                        "source_column": source_column.lower(),
                        "target_table": target_table.lower(),
                        "target_column": target_column.lower(),
                        "reason": "declared_foreign_key",
                    }
                )
        return candidates[:64]

    @classmethod
    def _join_evidence(cls, sql: str, schema: str) -> dict[str, Any]:
        """Describe whether explicit equality joins match public DDL evidence."""
        candidates = cls._schema_relationship_candidates(schema)
        candidate_pairs = {
            (
                item["source_table"],
                item["source_column"],
                item["target_table"],
                item["target_column"],
            )
            for item in candidates
        }
        catalog = cls._schema_catalog(schema)
        if not sql or not catalog:
            return {"validated_joins": [], "unvalidated_joins": []}
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return {"validated_joins": [], "unvalidated_joins": []}
        aliases = {
            str(table.alias_or_name or table.name).lower(): str(table.name or "").lower()
            for table in tree.find_all(exp.Table)
        }
        validated: list[dict[str, str]] = []
        unvalidated: list[dict[str, str]] = []
        for equality in tree.find_all(exp.EQ):
            left, right = equality.this, equality.expression
            if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                continue
            left_table = aliases.get(str(left.table or "").lower(), "")
            right_table = aliases.get(str(right.table or "").lower(), "")
            left_column = str(left.name or "").lower()
            right_column = str(right.name or "").lower()
            if not left_table or not right_table:
                continue
            pair = (left_table, left_column, right_table, right_column)
            reverse = (right_table, right_column, left_table, left_column)
            row = {
                "left": f"{left_table}.{left_column}",
                "right": f"{right_table}.{right_column}",
            }
            if pair in candidate_pairs or reverse in candidate_pairs:
                validated.append(row)
            else:
                unvalidated.append(row)
        return {
            "validated_joins": validated[:8],
            "unvalidated_joins": unvalidated[:8],
        }

    @staticmethod
    def _sql_argument(arguments: Mapping[str, Any]) -> str:
        return str(arguments.get("sql") or arguments.get("text") or "").strip()

    @staticmethod
    def _fingerprint(sql: str) -> str:
        text = str(sql or "").strip()
        if not text:
            return ""
        try:
            statements = sqlglot.parse(text, read="postgres")
            if not statements or any(tree is None for tree in statements):
                raise ValueError("Incomplete SQL parse")
            for tree in statements:
                for node in tree.walk():
                    if not isinstance(node, (exp.And, exp.Or)):
                        continue
                    left = node.this
                    right = node.expression
                    if left is None or right is None:
                        continue
                    left_sql = left.sql(dialect="postgres", normalize=True, pretty=False)
                    right_sql = right.sql(dialect="postgres", normalize=True, pretty=False)
                    if right_sql < left_sql:
                        node.set("this", right.copy())
                        node.set("expression", left.copy())

            text = json.dumps([
                tree.sql(dialect="postgres", normalize=True, pretty=False, comments=False)
                for tree in statements
            ])
        except Exception:
            # Lowercasing or collapsing raw text can change string literals.
            pass
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]

    @staticmethod
    def _history_fingerprint(history: Sequence[Mapping[str, Any]]) -> str:
        return hashlib.sha256(
            json.dumps(list(history), ensure_ascii=False, default=str, sort_keys=True).encode(
                "utf-8"
            )
        ).hexdigest()

    @staticmethod
    def _sum_usage(left: Mapping[str, int], right: Mapping[str, int]) -> dict[str, int]:
        return {
            key: int(left.get(key) or 0) + int(right.get(key) or 0)
            for key in ("input_tokens", "output_tokens", "cached_input_tokens")
        }

    @staticmethod
    def _json_object(content: Any) -> dict[str, Any]:
        return json_object(content)

    @staticmethod
    def _system_prompt() -> str:
        return (
            "You are the Direct and Repair stages of an interactive SQL extraction system. "
            "The objective is stable for a phase; runtime feedback is additional evidence, "
            "not a replacement for it. Treat supplied schema and knowledge as authoritative. "
            "Ask focused clarification questions only when the objective leaves a business "
            "definition unresolved after reviewing supplied authoritative business rules. "
            "Never ask a user to restate a formula, threshold, or classification already "
            "defined there. Ask about the user's own term or rule, not speculative "
            "database fields, scores, or metrics the user did not mention. Before submit_sql, check output entity/grain, requested "
            "fields, joins, predicates, grouping, and ordering against the objective. When a "
            "RepairPacket says a submission was rejected, make a materially different semantic "
            "correction using only schema-supported tables and columns. Never repeat equivalent "
            "SQL or use unavailable actions. In a budgeted runtime, optional evidence actions "
            "must preserve reserved_submit_budget for official submission. Normally return only "
            "JSON: {\"action\": string, \"arguments\": object}. When explicitly asked for an "
            "ExternalRepairPlan, return that JSON object instead and do not write SQL yet."
        )
