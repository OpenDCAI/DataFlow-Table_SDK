"""Mode-faithful BIRD runner with pluggable action-producing agents."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol

from .models import BirdMode, BirdRunRecord, BirdTask
from .protocol import (
    ACTION_COSTS,
    BirdAction,
    BirdActionProtocolError,
    BirdTurnState,
    NativePhaseResult,
    a_interact_budget,
    c_interact_clarifications,
    undefined_business_terms,
)
from .services import BirdServiceClient


class BirdActionAgent(Protocol):
    """Adapter contract for Our, Claude Code, and Codex."""

    backend_name: str

    def next_action(self, state: BirdTurnState) -> tuple[BirdAction, dict[str, int]]:
        """Return one valid action plus optional input/output/cache token usage."""


class BirdAgentFailure(RuntimeError):
    """The evaluated agent violated an interaction or budget constraint."""


class BirdTaskTimeout(RuntimeError):
    """One evaluated backend exceeded the configured end-to-end action budget."""


def _context_safe_tool_response(action_name: str, response: dict[str, Any]) -> dict[str, Any]:
    """Keep bulk tool evidence auditable without repeatedly flooding agent context.

    BIRD exposes both a bulk knowledge endpoint and a per-definition endpoint.
    Passing every full definition back into every later turn can exceed a
    provider's context gateway even though the agent can retrieve any named
    definition on demand. The action log retains the original response; this
    view only guides the next decision.
    """
    if action_name == "get_schema":
        schema = str(response.get("schema") or "")
        # The schema endpoint interleaves DDL with three sample rows per table.
        # Preserve columns and relationships verbatim while avoiding repeated
        # sample-row payloads in every subsequent model request. Agents retain
        # execute_sql when real values are needed.
        compact_schema = re.sub(
            r"\nFirst 3 rows:\n.*?(?=\n\n\nCREATE TABLE |\Z)",
            "\n-- Sample rows omitted from retained context; inspect values with execute_sql.\n",
            schema,
            flags=re.DOTALL,
        )
        if compact_schema != schema:
            return {"schema": compact_schema}
        return response
    if action_name == "get_all_column_meanings":
        raw_meanings = response.get("column_meanings")
        try:
            meanings = json.loads(str(raw_meanings or ""))
        except (TypeError, ValueError):
            return response
        if not isinstance(meanings, dict):
            return response
        columns = [str(name) for name in meanings if str(name).strip()]
        if not columns:
            return response
        return {
            "column_catalog": columns,
            "context_note": (
                "Bulk column meanings were received and retained in the audit log. "
                "Use get_column_meaning for a catalog entry needed by the current objective."
            ),
        }
    if action_name != "get_all_knowledge_definitions":
        return response
    raw_knowledge = response.get("knowledge")
    try:
        entries = json.loads(str(raw_knowledge or ""))
    except (TypeError, ValueError):
        return response
    if not isinstance(entries, list):
        return response
    names = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("knowledge") or entry.get("name") or "").strip()
        if name:
            names.append(name)
    if not names:
        return response
    return {
        "knowledge_catalog": names,
        "context_note": (
            "Bulk definitions were received and retained in the audit log. "
            "Use get_knowledge_definition for the named definition needed by "
            "the current objective before relying on its formula or rule."
        ),
    }


@dataclass
class BirdRunner:
    client: BirdServiceClient
    patience: int = 3
    max_actions: int = 40
    clarification_policy: str = "adaptive"
    max_submissions_per_phase: int = 2
    task_timeout_seconds: float | None = None

    def run(self, *, task: BirdTask, mode: BirdMode, agent: BirdActionAgent) -> BirdRunRecord:
        started = time.perf_counter()
        deadline = (
            started + float(self.task_timeout_seconds)
            if self.task_timeout_seconds and self.task_timeout_seconds > 0
            else None
        )
        actions: list[dict[str, Any]] = []
        usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
        phase1 = phase2 = False
        reward = 0.0
        coins_used: float | None = 0.0 if mode == "a-interact" else None
        error_class = error = None
        history: list[dict[str, Any]] = []
        task_id = task.instance_id
        agent_task = task.for_agent()
        if self.clarification_policy not in {"adaptive", "disabled"}:
            raise ValueError(
                "clarification_policy must be 'adaptive' or 'disabled'."
            )
        if self.max_submissions_per_phase < 1:
            raise ValueError("max_submissions_per_phase must be at least one.")
        if self.max_actions < 1:
            raise ValueError("max_actions must be at least one.")
        metadata = getattr(agent, "runtime_metadata", None)
        if isinstance(metadata, dict):
            metadata["clarification_policy"] = self.clarification_policy
            metadata["action_harness_limit"] = self.max_actions
            metadata["action_harness_guidance"] = (
                os.getenv("BIRD_HEADLESS_EFFICIENCY_GUIDANCE", "").strip().lower()
                in {"1", "true", "yes", "on"}
            )
        try:
            configure_services = getattr(agent, "configure_services", None)
            service_urls = getattr(self.client, "urls", None)
            if callable(configure_services) and service_urls is not None:
                configure_services(service_urls)
            self.client.initialize(task_id=task_id, task_data=task.raw, mode=mode)
            if mode == "a-interact":
                phase1, phase2, reward, coins_used = self._run_agentic(
                    agent_task,
                    agent,
                    history,
                    actions,
                    usage,
                    budget=a_interact_budget(task, self.patience),
                    deadline=deadline,
                )
            else:
                history.append(
                    {
                        "action": "initial_context",
                        "response": {
                            "schema": self.client.schema(task_id),
                            "external_knowledge": self.client.knowledge(task_id),
                        },
                    }
                )
                phase1, phase2, reward = self._run_conversational(
                    agent_task,
                    agent,
                    history,
                    actions,
                    usage,
                    allowance=c_interact_clarifications(task, self.patience),
                    deadline=deadline,
                )
        except BirdTaskTimeout as exc:
            error_class = "agent_timeout"
            error = f"{type(exc).__name__}: {exc}"
            if mode == "a-interact":
                coins_used = sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)
        except (BirdAgentFailure, BirdActionProtocolError) as exc:
            error_class = "agent_failure"
            error = f"{type(exc).__name__}: {exc}"
            if mode == "a-interact":
                coins_used = sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)
        except Exception as exc:  # preserve provider failures separately from benchmark failures
            message = str(exc).lower()
            # A provider-side quota rejection cannot recover through an
            # immediate retry. Keep it distinct so the batch supervisor can
            # stop safely instead of consuming its retry budget.
            quota_markers = (
                "pre-consumed quota",
                "quota failed",
                "insufficient_user_quota",
                "user quota is not enough",
            )
            if any(marker in message for marker in quota_markers):
                error_class = "quota_exhausted"
            elif "upstream_content_filter" in message:
                # Provider safety refusal is a completed model-route outcome,
                # not infrastructure downtime that should be retried forever.
                error_class = "provider_refusal"
            elif "upstream_empty_response_after_protocol_retry" in message:
                error_class = "model_protocol_failure"
            elif "headless cli exceeded its" in message and "timeout" in message:
                # This is the evaluator's equal per-task CLI budget expiring,
                # not a recoverable service outage. Keeping it terminal avoids
                # repeatedly spending provider calls on the same attempt.
                error_class = "agent_timeout"
            else:
                error_class = "infra_failure"
            error = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                self.client.cleanup(task_id)
            except Exception as cleanup_exc:
                if error is None:
                    error_class = "cleanup_failure"
                    error = f"{type(cleanup_exc).__name__}: {cleanup_exc}"
        return BirdRunRecord(
            backend=agent.backend_name,
            mode=mode,
            task_id=task_id,
            database=task.selected_database,
            elapsed_seconds=time.perf_counter() - started,
            phase1_passed=phase1,
            phase2_passed=phase2,
            total_reward=reward,
            interaction_count=len(actions),
            bird_coins_used=coins_used,
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cached_input_tokens=usage["cached_input_tokens"],
            error_class=error_class,
            error=error,
            actions=actions,
            metadata=dict(getattr(agent, "runtime_metadata", {}) or {}),
        )

    @staticmethod
    def _ensure_before_deadline(deadline: float | None) -> None:
        if deadline is not None and time.perf_counter() >= deadline:
            raise BirdTaskTimeout("BIRD backend exceeded its configured total action time budget.")

    @staticmethod
    def _time_remaining(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        return max(deadline - time.perf_counter(), 0.0)

    def _run_agentic(self, task, agent, history, actions, usage, *, budget, deadline=None):
        if callable(getattr(agent, "run_native_phase", None)):
            self._ensure_before_deadline(deadline)
            return self._run_native_agentic(
                task, agent, history, actions, usage, budget=budget, deadline=deadline
            )
        initial_budget = budget
        phase = 1
        phase1 = phase2 = False
        total_reward = 0.0
        objective = task.amb_user_query
        message = objective
        submissions = 0
        for _ in range(self.max_actions):
            self._ensure_before_deadline(deadline)
            if submissions >= self.max_submissions_per_phase:
                return phase1, phase2, total_reward, initial_budget - budget
            reserve = self._a_submit_reserve(task, phase)
            allowed_actions = self._affordable_a_actions(budget, reserve)
            state = BirdTurnState(
                "a-interact", task, phase, message, allowed_actions, history,
                budget, objective=objective, reserved_submit_budget=reserve,
                submission_remaining=self.max_submissions_per_phase - submissions,
                time_remaining_seconds=self._time_remaining(deadline),
            )
            action, turn_usage = agent.next_action(state)
            self._accumulate_usage(usage, turn_usage)
            if action.name not in allowed_actions:
                raise BirdAgentFailure(
                    f"Action {action.name} would consume the reserved submit budget"
                )
            cost = ACTION_COSTS[action.name]
            if cost > budget:
                raise BirdAgentFailure(f"BIRD budget exhausted before {action.name}")
            budget -= cost
            response = self._dispatch(task.instance_id, action)
            actions.append({"phase": phase, "action": action.name, "arguments": action.arguments, "response": response, "metadata": action.metadata, "bird_coin_cost": cost})
            history.append(
                {
                    "action": action.name,
                    "arguments": dict(action.arguments),
                    "response": _context_safe_tool_response(action.name, response),
                }
            )
            message = str(response)
            if action.name == "submit_sql" and bool(response.get("passed")):
                submissions += 1
                total_reward += float(response.get("reward") or 0.0)
                if phase == 1:
                    phase1 = True
                    if not response.get("has_follow_up"):
                        return phase1, phase2, total_reward, initial_budget - budget
                    self.client.phase_transition(task.instance_id)
                    phase = 2
                    objective = str(response.get("follow_up_query") or "")
                    message = objective
                    submissions = 0
                else:
                    phase2 = True
                    return phase1, phase2, total_reward, initial_budget - budget
            elif action.name == "submit_sql":
                submissions += 1
        return phase1, phase2, total_reward, initial_budget - budget

    def _run_conversational(self, task, agent, history, actions, usage, *, allowance, deadline=None):
        if callable(getattr(agent, "run_native_phase", None)):
            self._ensure_before_deadline(deadline)
            return self._run_native_conversational(
                task, agent, history, actions, usage, allowance=allowance, deadline=deadline
            )
        phase1, result = self._run_c_phase(task, agent, 1, task.amb_user_query, allowance, history, actions, usage, deadline=deadline)
        reward = float(result.get("reward") or 0.0) if phase1 else 0.0
        if not phase1 or not result.get("has_follow_up"):
            return phase1, False, reward
        self.client.phase_transition(task.instance_id)
        phase2, result = self._run_c_phase(task, agent, 2, str(result.get("follow_up_query") or ""), 0, history, actions, usage, deadline=deadline)
        if phase2:
            reward += float(result.get("reward") or 0.0)
        return phase1, phase2, reward

    def _run_c_phase(self, task, agent, phase, message, allowance, history, actions, usage, *, deadline=None):
        objective = message
        debug = False
        max_turns = allowance + 2 if self.clarification_policy == "adaptive" else 2
        for _ in range(max_turns):
            self._ensure_before_deadline(deadline)
            allowed = self._c_allowed_actions(phase, allowance, debug=debug)
            state = BirdTurnState(
                "c-interact", task, phase, message, allowed, history,
                clarification_remaining=allowance,
                submission_remaining=2 if not debug else 1,
                debug_attempt=debug,
                objective=objective,
                time_remaining_seconds=self._time_remaining(deadline),
            )
            action, turn_usage = agent.next_action(state)
            self._accumulate_usage(usage, turn_usage)
            if action.name not in allowed:
                raise BirdAgentFailure(
                    f"Action {action.name} is not allowed in c-interact phase {phase}"
                )
            response = self._dispatch(task.instance_id, action)
            actions.append({"phase": phase, "action": action.name, "arguments": action.arguments, "response": response, "metadata": action.metadata})
            history.append(
                {
                    "action": action.name,
                    "arguments": dict(action.arguments),
                    "response": response,
                }
            )
            message = str(response)
            if action.name == "ask_user":
                allowance -= 1
                if allowance < 0:
                    raise BirdAgentFailure("c-interact clarification budget exhausted")
                continue
            if response.get("passed"):
                return True, response
            if debug:
                return False, response
            debug = True
            message = "Your SQL was not accepted. You have one debugging submission. " + message
        return False, {"message": "No SQL submission before c-interact budget ended."}

    @staticmethod
    def _a_submit_reserve(task, phase: int) -> float:
        """Reserve official submit actions before optional a-interact evidence.

        Phase one must leave one submit for the current objective and, when
        public task metadata says a follow-up exists, one for phase two.  This
        is a generic action-cost policy; it never inspects hidden answers.
        """
        if phase == 1 and task.has_follow_up:
            return ACTION_COSTS["submit_sql"] * 2
        return ACTION_COSTS["submit_sql"]

    @staticmethod
    def _affordable_a_actions(budget: float, reserve: float) -> list[str]:
        """Expose only actions that preserve the reserved official submits."""
        return [
            action
            for action, cost in ACTION_COSTS.items()
            if action == "submit_sql" or budget - cost >= reserve
        ]

    def _c_allowed_actions(
        self, phase: int, allowance: int, *, debug: bool = False
    ) -> list[str]:
        if (
            phase == 1
            and self.clarification_policy == "adaptive"
            and allowance > 0
        ):
            # A rejected SQL can expose an unresolved business rule.  Keep the
            # same protocol tools available during the one official debug
            # submission while the task still has clarification allowance.
            # This mirrors c-interact's action contract; the agent still has
            # no access to execution, gold SQL, or test cases.
            return ["ask_user", "submit_sql"]
        return ["submit_sql"]

    def _dispatch(self, task_id: str, action: BirdAction) -> dict[str, Any]:
        args = action.arguments
        if action.name == "get_schema": return {"schema": self.client.schema(task_id)}
        if action.name == "get_all_column_meanings": return {"column_meanings": self.client.column_meanings(task_id)}
        if action.name == "get_column_meaning": return {"meaning": self.client.column_meaning(task_id, str(args.get("table_name") or ""), str(args.get("column_name") or ""))}
        if action.name == "get_all_external_knowledge_names": return {"names": self.client.knowledge_names(task_id)}
        if action.name == "get_knowledge_definition": return {"knowledge": self.client.knowledge(task_id, str(args.get("knowledge_name") or "") or None)}
        if action.name == "get_all_knowledge_definitions": return {"knowledge": self.client.knowledge(task_id)}
        if action.name == "ask_user": return {"answer": self.client.ask_user(task_id, str(args.get("text") or ""))}
        if action.name == "execute_sql": return self.client.execute(task_id, str(args.get("sql") or args.get("text") or ""))
        return self.client.submit(task_id, str(args.get("sql") or args.get("text") or ""))

    def _run_native_agentic(self, task, agent, history, actions, usage, *, budget, deadline=None):
        state = BirdTurnState(
            "a-interact", task, 1, task.amb_user_query, list(ACTION_COSTS), history,
            budget, objective=task.amb_user_query,
            reserved_submit_budget=self._a_submit_reserve(task, 1),
            time_remaining_seconds=self._time_remaining(deadline),
        )
        result: NativePhaseResult = agent.run_native_phase(state)
        self._ensure_before_deadline(deadline)
        self._append_native_result(result, history, actions, usage)
        if result.terminal_reason == "no_mcp_actions":
            raise BirdAgentFailure("Native MCP session completed without action events")
        if result.terminal_reason == "budget_exhausted":
            raise BirdAgentFailure("BIRD budget exhausted before submit_sql")
        response = self._last_submit_response(result)
        if not response or not response.get("passed"):
            return False, False, 0.0, sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)
        reward = float(response.get("reward") or 0.0)
        if not response.get("has_follow_up"):
            return True, False, reward, sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)
        self.client.phase_transition(task.instance_id)
        follow_up = str(response.get("follow_up_query") or "")
        remaining_budget = budget - sum(
            float(row.get("bird_coin_cost") or 0.0) for row in result.actions
        )
        phase2 = BirdTurnState(
            "a-interact", task, 2, follow_up, list(ACTION_COSTS), history,
            remaining_budget, objective=follow_up,
            reserved_submit_budget=self._a_submit_reserve(task, 2),
            time_remaining_seconds=self._time_remaining(deadline),
        )
        follow = agent.run_native_phase(phase2)
        self._ensure_before_deadline(deadline)
        self._append_native_result(follow, history, actions, usage)
        final = self._last_submit_response(follow)
        if follow.terminal_reason == "budget_exhausted":
            raise BirdAgentFailure("BIRD budget exhausted before phase-2 submit_sql")
        if final and final.get("passed"):
            reward += float(final.get("reward") or 0.0)
            return True, True, reward, sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)
        return True, False, reward, sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)

    def _run_native_conversational(self, task, agent, history, actions, usage, *, allowance, deadline=None):
        state = BirdTurnState(
            "c-interact", task, 1, task.amb_user_query,
            self._c_allowed_actions(1, allowance),
            history, clarification_remaining=allowance, objective=task.amb_user_query,
            time_remaining_seconds=self._time_remaining(deadline),
        )
        result: NativePhaseResult = agent.run_native_phase(state)
        self._ensure_before_deadline(deadline)
        self._append_native_result(result, history, actions, usage)
        if result.terminal_reason == "no_mcp_actions":
            raise BirdAgentFailure("Native MCP session completed without action events")
        if result.terminal_reason == "clarification_budget_exhausted":
            raise BirdAgentFailure("c-interact clarification budget exhausted")
        response = self._last_submit_response(result)
        if not response or not response.get("passed"):
            return False, False, 0.0
        reward = float(response.get("reward") or 0.0)
        if not response.get("has_follow_up"):
            return True, False, reward
        self.client.phase_transition(task.instance_id)
        phase2 = BirdTurnState(
            "c-interact", task, 2, str(response.get("follow_up_query") or ""),
            self._c_allowed_actions(2, 0),
            history, clarification_remaining=0,
            objective=str(response.get("follow_up_query") or ""),
            time_remaining_seconds=self._time_remaining(deadline),
        )
        follow = agent.run_native_phase(phase2)
        self._ensure_before_deadline(deadline)
        self._append_native_result(follow, history, actions, usage)
        final = self._last_submit_response(follow)
        if final and final.get("passed"):
            return True, True, reward + float(final.get("reward") or 0.0)
        return True, False, reward

    @staticmethod
    def _append_native_result(result, history, actions, usage):
        actions.extend(result.actions)
        # A new native CLI process is started only for an official BIRD phase.
        # Preserve all prior action evidence so phase two never re-discovers
        # the schema or loses the accepted first-phase SQL.
        history.extend(
            {
                "action": str(row.get("action") or ""),
                "arguments": dict(row.get("arguments") or {}),
                "response": row.get("response"),
            }
            for row in result.actions
        )
        BirdRunner._accumulate_usage(usage, result.usage)

    @staticmethod
    def _last_submit_response(result: NativePhaseResult) -> dict[str, Any] | None:
        for action in reversed(result.actions):
            if action.get("action") == "submit_sql":
                response = action.get("response")
                return response if isinstance(response, dict) else None
        return None

    @staticmethod
    def _accumulate_usage(target: dict[str, int], source: dict[str, int]) -> None:
        for key in target:
            target[key] += int(source.get(key) or 0)
