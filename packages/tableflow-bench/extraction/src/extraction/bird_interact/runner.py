"""Mode-faithful BIRD runner with pluggable action-producing agents."""

from __future__ import annotations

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


@dataclass
class BirdRunner:
    client: BirdServiceClient
    patience: int = 3
    max_actions: int = 40
    clarification_policy: str = "adaptive"
    max_submissions_per_phase: int = 2

    def run(self, *, task: BirdTask, mode: BirdMode, agent: BirdActionAgent) -> BirdRunRecord:
        started = time.perf_counter()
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
        metadata = getattr(agent, "runtime_metadata", None)
        if isinstance(metadata, dict):
            metadata["clarification_policy"] = self.clarification_policy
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
                )
        except (BirdAgentFailure, BirdActionProtocolError) as exc:
            error_class = "agent_failure"
            error = f"{type(exc).__name__}: {exc}"
            if mode == "a-interact":
                coins_used = sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)
        except Exception as exc:  # preserve infrastructure failures separately from benchmark failures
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

    def _run_agentic(self, task, agent, history, actions, usage, *, budget):
        if callable(getattr(agent, "run_native_phase", None)):
            return self._run_native_agentic(task, agent, history, actions, usage, budget=budget)
        initial_budget = budget
        phase = 1
        phase1 = phase2 = False
        total_reward = 0.0
        objective = task.amb_user_query
        message = objective
        submissions = 0
        for _ in range(self.max_actions):
            if submissions >= self.max_submissions_per_phase:
                return phase1, phase2, total_reward, initial_budget - budget
            reserve = self._a_submit_reserve(task, phase)
            allowed_actions = self._affordable_a_actions(budget, reserve)
            state = BirdTurnState(
                "a-interact", task, phase, message, allowed_actions, history,
                budget, objective=objective, reserved_submit_budget=reserve,
                submission_remaining=self.max_submissions_per_phase - submissions,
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
                    "response": response,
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

    def _run_conversational(self, task, agent, history, actions, usage, *, allowance):
        if callable(getattr(agent, "run_native_phase", None)):
            return self._run_native_conversational(task, agent, history, actions, usage, allowance=allowance)
        phase1, result = self._run_c_phase(task, agent, 1, task.amb_user_query, allowance, history, actions, usage)
        reward = float(result.get("reward") or 0.0) if phase1 else 0.0
        if not phase1 or not result.get("has_follow_up"):
            return phase1, False, reward
        self.client.phase_transition(task.instance_id)
        phase2, result = self._run_c_phase(task, agent, 2, str(result.get("follow_up_query") or ""), 0, history, actions, usage)
        if phase2:
            reward += float(result.get("reward") or 0.0)
        return phase1, phase2, reward

    def _run_c_phase(self, task, agent, phase, message, allowance, history, actions, usage):
        objective = message
        debug = False
        max_turns = allowance + 2 if self.clarification_policy == "adaptive" else 2
        for _ in range(max_turns):
            allowed = self._c_allowed_actions(phase, allowance, debug=debug)
            state = BirdTurnState(
                "c-interact", task, phase, message, allowed, history,
                clarification_remaining=allowance,
                submission_remaining=2 if not debug else 1,
                debug_attempt=debug,
                objective=objective,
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

    def _run_native_agentic(self, task, agent, history, actions, usage, *, budget):
        state = BirdTurnState(
            "a-interact", task, 1, task.amb_user_query, list(ACTION_COSTS), history,
            budget, objective=task.amb_user_query,
        )
        result: NativePhaseResult = agent.run_native_phase(state)
        self._append_native_result(result, actions, usage)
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
        )
        follow = agent.run_native_phase(phase2)
        self._append_native_result(follow, actions, usage)
        final = self._last_submit_response(follow)
        if follow.terminal_reason == "budget_exhausted":
            raise BirdAgentFailure("BIRD budget exhausted before phase-2 submit_sql")
        if final and final.get("passed"):
            reward += float(final.get("reward") or 0.0)
            return True, True, reward, sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)
        return True, False, reward, sum(float(row.get("bird_coin_cost") or 0.0) for row in actions)

    def _run_native_conversational(self, task, agent, history, actions, usage, *, allowance):
        state = BirdTurnState(
            "c-interact", task, 1, task.amb_user_query,
            self._c_allowed_actions(1, allowance),
            history, clarification_remaining=allowance, objective=task.amb_user_query,
        )
        result: NativePhaseResult = agent.run_native_phase(state)
        self._append_native_result(result, actions, usage)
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
        )
        follow = agent.run_native_phase(phase2)
        self._append_native_result(follow, actions, usage)
        final = self._last_submit_response(follow)
        if final and final.get("passed"):
            return True, True, reward + float(final.get("reward") or 0.0)
        return True, False, reward

    @staticmethod
    def _append_native_result(result, actions, usage):
        actions.extend(result.actions)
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
