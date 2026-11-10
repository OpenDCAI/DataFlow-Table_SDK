"""Concrete action adapters for TableFlow, Claude Code, and Codex."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from tableflow.extraction.agents.interactive_sql_agent import (
    ExternalFeedbackRepairPolicy,
    InteractiveExtractionTurn,
    InteractiveSQLAgent,
    SemanticContractPolicy,
)

from .protocol import BirdAction, BirdActionProtocolError, BirdTurnState, NativePhaseResult
from .services import BirdServiceUrls


ACTION_DESCRIPTIONS: dict[str, str] = {
    "get_schema": "Return the PostgreSQL database schema.",
    "get_all_column_meanings": (
        "Return all available column descriptions. This bulk action is expensive; "
        "prefer get_column_meaning for the columns relevant to the objective."
    ),
    "get_column_meaning": "Return one column meaning; arguments: table_name, column_name.",
    "get_all_external_knowledge_names": "List available external knowledge names.",
    "get_knowledge_definition": "Read one external knowledge definition; argument: knowledge_name.",
    "get_all_knowledge_definitions": (
        "Read all available external knowledge definitions. This bulk action is "
        "expensive; first list names, then read only the definition needed."
    ),
    "ask_user": "Ask one concise clarification question; argument: text.",
    "execute_sql": "Execute a task-isolated PostgreSQL statement; argument: sql.",
    "submit_sql": "Submit final PostgreSQL SQL for official evaluation; argument: sql.",
}


def _interactive_turn_from_state(state: BirdTurnState) -> InteractiveExtractionTurn:
    initial_context: Mapping[str, Any] = {}
    for row in state.history:
        if str(row.get("action") or "") != "initial_context":
            continue
        response = row.get("response")
        if isinstance(response, Mapping):
            initial_context = response
        break
    guidance = _action_harness_guidance(state)
    return InteractiveExtractionTurn(
        task_id=state.task.instance_id,
        mode=state.mode,
        phase=state.phase,
        objective=(state.objective or state.message) + guidance,
        feedback=state.message + guidance,
        allowed_actions=tuple(state.allowed_actions),
        action_descriptions=ACTION_DESCRIPTIONS,
        initial_context=initial_context,
        history=tuple(state.history),
        budget_remaining=state.budget_remaining,
        reserved_submit_budget=state.reserved_submit_budget,
        submission_remaining=state.submission_remaining,
        clarification_remaining=state.clarification_remaining,
        debug_attempt=state.debug_attempt,
    )


def _action_harness_guidance(state: BirdTurnState) -> str:
    """Expose the shared action deadline to Our's action planner."""

    if not _headless_efficiency_guidance_enabled():
        return ""
    try:
        limit = int(os.getenv("BIRD_ACTION_HARNESS_LIMIT", "0"))
    except ValueError:
        limit = 0
    if limit < 1:
        return ""
    used = sum(
        1 for row in state.history if str(row.get("action") or "") in ACTION_DESCRIPTIONS
    )
    remaining = max(0, limit - used)
    return (
        "\n\nEvaluation harness: this task permits at most "
        f"{limit} official actions; {used} have been used and {remaining} remain. "
        "Prioritize targeted evidence and a scoreable SQL submission. Do not enumerate "
        "unrelated schema or knowledge definitions."
    )


def _disable_reasoning_for_model(model: str) -> bool:
    """Resolve the optional structured-action thinking setting without task rules."""
    enabled = os.getenv("BIRD_DISABLE_MODEL_REASONING", "").strip().lower()
    if enabled in {"1", "true", "yes", "on"}:
        return True
    configured_models = {
        item.strip().lower()
        for item in os.getenv("BIRD_DISABLE_REASONING_MODELS", "").split(",")
        if item.strip()
    }
    return model.strip().lower() in configured_models


def _our_structured_output_mode() -> str:
    """Select a gateway transport without changing the action contract."""
    mode = os.getenv("BIRD_OUR_STRUCTURED_OUTPUT_MODE", "prompt").strip().lower()
    if mode not in {"json_object", "prompt"}:
        raise ValueError(
            "BIRD_OUR_STRUCTURED_OUTPUT_MODE must be 'json_object' or 'prompt'."
        )
    return mode


def _our_timeout_seconds() -> float:
    """Match Our's per-turn budget to the headless comparison adapters."""

    raw_value = os.getenv(
        "BIRD_OUR_TIMEOUT_SECONDS",
        os.getenv("BIRD_HEADLESS_TIMEOUT_SECONDS", "600"),
    )
    try:
        return max(float(raw_value), 1.0)
    except ValueError:
        return 600.0


def _our_structured_token_budget(name: str, default: int) -> int:
    """Read optional BIRD-only output budgets without changing product defaults."""
    try:
        return max(int(os.getenv(name, str(default))), 1)
    except ValueError:
        return default


@dataclass
class OurAdapter:
    """Use TableFlow's stateful Direct plus Repair interactive pipeline."""

    model: str
    api_base: str | None = None
    api_key: str | None = None
    join_evidence_repair: bool = False
    direct_debug_repair: bool = False
    grounded_query_spec: bool = False
    backend_name: str = "our"
    runtime_metadata: dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        disable_reasoning = _disable_reasoning_for_model(self.model)
        structured_output_mode = _our_structured_output_mode()
        timeout_seconds = _our_timeout_seconds()
        action_max_tokens = _our_structured_token_budget(
            "BIRD_OUR_ACTION_MAX_TOKENS", 4000
        )
        repair_plan_max_tokens = _our_structured_token_budget(
            "BIRD_OUR_REPAIR_PLAN_MAX_TOKENS", 500
        )
        query_spec_max_tokens = _our_structured_token_budget(
            "BIRD_OUR_QUERY_SPEC_MAX_TOKENS", 700
        )
        self._planner = InteractiveSQLAgent(
            model=self.model,
            api_base=self.api_base,
            api_key=self.api_key,
            timeout_seconds=timeout_seconds,
            disable_reasoning=disable_reasoning,
            structured_output_mode=structured_output_mode,
            action_max_tokens=action_max_tokens,
            repair_plan_max_tokens=repair_plan_max_tokens,
            query_spec_max_tokens=query_spec_max_tokens,
            external_feedback_repair=ExternalFeedbackRepairPolicy(
                enabled=True,
                require_plan=True,
                # A generic external rejection provides no diagnosis. The only
                # legal new semantic evidence in c-interact is a focused user
                # clarification, so require it when the protocol permits one.
                require_clarification_for_generic_rejection=True,
                direct_debug_on_generic_rejection=self.direct_debug_repair,
            ),
            # This is an opt-in interactive capability. It does not alter the
            # product's autonomous one-shot extraction configuration.
            semantic_contract=SemanticContractPolicy(
                enabled=True,
                gate_deterministic_omissions=True,
                preserve_accepted_phase=True,
                # The public-evidence shortcut remains an experiment. It cut
                # latency in c8 but did not meet the quality gate, so the
                # normal BIRD configuration retains explicit repair planning.
                prefer_public_evidence_on_rejection=False,
                # The following evidence/relationship experiments are retained
                # for ablation, but did not pass the c8/c3 quality gate.
                enforce_formula_provenance=False,
                ask_complete_definition_for_ambiguous_class=False,
                enforce_relationship_output_contract=False,
                # Explicit FK evidence is an optional Repair-only ablation.
                # It never changes the autonomous one-shot product path.
                include_join_evidence_in_repair=self.join_evidence_repair,
                # QuerySpec planning and phase-delta preservation are an
                # interactive-only ablation. The regular one-shot product
                # path never constructs this adapter or enables the policy.
                query_spec_planning=self.grounded_query_spec,
                enforce_phase_delta_contract=self.grounded_query_spec,
            ),
        )
        self.runtime_metadata = {
            "adapter": type(self).__name__,
            "pipeline": "interactive_direct_repair",
            "session_runtime": "resumable_action_runtime",
            "external_feedback_repair": "enabled",
            "semantic_contract": "enabled",
            "join_evidence_repair": self.join_evidence_repair,
            "direct_debug_repair": self.direct_debug_repair,
            "grounded_query_spec": self.grounded_query_spec,
            "disable_model_reasoning": disable_reasoning,
            "structured_output_mode": structured_output_mode,
            "request_timeout_seconds": timeout_seconds,
            "action_max_tokens": action_max_tokens,
            "repair_plan_max_tokens": repair_plan_max_tokens,
            "query_spec_max_tokens": query_spec_max_tokens,
            "model": self.model,
            "api_base_host": _safe_host(self._planner.api_base),
            "usage_source": "provider_response",
            "input_token_semantics": "provider_reported_uncached",
        }

    def next_action(self, state: BirdTurnState) -> tuple[BirdAction, dict[str, int]]:
        original_timeout = self._planner.timeout_seconds
        remaining = state.time_remaining_seconds
        if remaining is not None:
            self._planner.timeout_seconds = min(original_timeout, max(remaining, 0.1))
        try:
            decision = self._planner.next_action(_interactive_turn_from_state(state))
        except ValueError as exc:
            raise BirdActionProtocolError(
                f"TableFlow interactive agent emitted an invalid action plan: {exc}"
            ) from exc
        finally:
            self._planner.timeout_seconds = original_timeout
        if decision.model != self.model:
            raise RuntimeError(
                f"Resolved model {decision.model!r} does not match {self.model!r}."
            )
        self.runtime_metadata["resolved_model"] = decision.model
        return BirdAction.from_mapping(
            {
                "action": decision.action,
                "arguments": decision.arguments,
                "metadata": decision.repair_metadata,
            }
        ), decision.usage


def _headless_cli_timeout_seconds() -> float:
    """Return the auditable per-turn CLI timeout used by BIRD adapters."""

    raw_value = os.getenv("BIRD_HEADLESS_TIMEOUT_SECONDS", "600")
    try:
        return max(float(raw_value), 1.0)
    except ValueError:
        return 600.0


def _cli_action_max_tokens() -> int | None:
    """Expose the optional shared BIRD action-output cap in run metadata."""

    try:
        value = int(os.getenv("BIRD_CLI_ACTION_MAX_TOKENS", "0"))
    except ValueError:
        return None
    return value if value > 0 else None


def _codex_minimal_tools_enabled() -> bool:
    """Disable unrelated Codex workstation tools for an action-only task."""

    return os.getenv("BIRD_CODEX_MINIMAL_TOOLS", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _codex_action_output_schema_enabled() -> bool:
    """Request Codex's native final-message JSON-schema enforcement."""

    return os.getenv("BIRD_CODEX_ACTION_OUTPUT_SCHEMA", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _claude_action_output_schema_enabled() -> bool:
    """Request Claude Code's native final-message JSON-schema enforcement."""

    return os.getenv("BIRD_CLAUDE_ACTION_OUTPUT_SCHEMA", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _claude_bare_mode_enabled() -> bool:
    """Skip workstation integrations that cannot reach BIRD services."""

    return os.getenv("BIRD_CLAUDE_BARE_MODE", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _bird_action_output_schema(allowed_actions: Sequence[str]) -> dict[str, Any]:
    """Return the transport-only schema for one runner-dispatched action."""

    return {
        "type": "object",
        "required": ["action", "arguments"],
        "properties": {
            "action": {"type": "string", "enum": list(allowed_actions)},
            "arguments": {"type": "object", "additionalProperties": True},
        },
        "additionalProperties": False,
    }


def _native_mcp_timeout_seconds() -> float:
    """Return the bounded timeout for one native CLI phase."""

    raw_value = os.getenv("BIRD_NATIVE_MCP_TIMEOUT_SECONDS", "480")
    try:
        return max(float(raw_value), 1.0)
    except ValueError:
        return 480.0


@dataclass
class HeadlessCLIAdapter:
    """Run one isolated machine-readable CLI decision per benchmark turn."""

    backend_name: str
    executable: str
    model: str
    command_args: Sequence[str]
    api_base: str | None = None
    api_key: str | None = None
    # The evaluator can select a bounded per-decision profile for providers
    # whose action JSON otherwise stalls. Production extraction is unaffected.
    timeout_seconds: float = field(
        default_factory=lambda: _headless_cli_timeout_seconds()
    )
    prompt_via_stdin: bool = False
    input_includes_cached: bool = False
    runtime_metadata: dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        resolved = shutil.which(self.executable)
        if not resolved:
            raise RuntimeError(f"Headless CLI {self.executable!r} is not on PATH.")
        self.executable = resolved
        version = _command_version(self.executable)
        self.runtime_metadata = {
            "adapter": type(self).__name__,
            "cli": self.executable,
            "cli_version": version,
            "request_timeout_seconds": self.timeout_seconds,
            "disable_model_reasoning": _disable_reasoning_for_model(self.model),
            "action_max_tokens": _cli_action_max_tokens(),
            "minimal_codex_tools": _codex_minimal_tools_enabled()
            if self.backend_name == "codex"
            else False,
            "codex_action_output_schema": _codex_action_output_schema_enabled()
            if self.backend_name == "codex"
            else False,
            "claude_action_output_schema": _claude_action_output_schema_enabled()
            if self.backend_name == "claude-code"
            else False,
            "claude_bare_mode": _claude_bare_mode_enabled()
            if self.backend_name == "claude-code"
            else False,
            "efficient_action_guidance": _headless_efficiency_guidance_enabled(),
            "efficient_action_target": _headless_efficiency_target(),
            "model": self.model,
            "api_base_host": _safe_host(self.api_base or ""),
            "usage_source": "cli_machine_output",
            "input_token_semantics": (
                "uncached_after_cached_subtraction"
                if self.input_includes_cached
                else "provider_reported_uncached"
            ),
        }

    def next_action(self, state: BirdTurnState) -> tuple[BirdAction, dict[str, int]]:
        prompt = _headless_prompt(state)
        base_command = [self.executable, *self.command_args]
        replacements = {
            "{model}": self.model,
            "{api_base}": str(self.api_base or "").rstrip("/"),
        }
        base_command = [
            _replace_tokens(part, replacements)
            for part in base_command
        ]
        environment = os.environ.copy()
        if self.api_key:
            environment["OPENAI_API_KEY"] = self.api_key
            environment["ANTHROPIC_API_KEY"] = self.api_key
        if self.api_base:
            environment["OPENAI_BASE_URL"] = self.api_base
            environment["OPENAI_API_BASE"] = self.api_base
            environment["ANTHROPIC_BASE_URL"] = _anthropic_base(self.api_base)

        def invoke(prompt_text: str) -> str:
            command = list(base_command)
            if not self.prompt_via_stdin:
                command.append(prompt_text)
            with tempfile.TemporaryDirectory(prefix="tableflow-bird-agent-") as directory:
                use_output_schema = (
                    self.backend_name == "codex"
                    and _codex_action_output_schema_enabled()
                ) or (
                    self.backend_name == "claude-code"
                    and _claude_action_output_schema_enabled()
                )
                if use_output_schema:
                    # The CLI validates only its final assistant message. The
                    # runner remains the authority for action arguments and
                    # official BIRD budget checks.
                    schema = json.dumps(_bird_action_output_schema(state.allowed_actions))
                    if self.backend_name == "codex":
                        schema_path = Path(directory) / "bird-action.schema.json"
                        schema_path.write_text(schema, encoding="utf-8")
                        command.extend(("--output-schema", str(schema_path)))
                    else:
                        command.extend(("--json-schema", schema))
                remaining = state.time_remaining_seconds
                timeout_seconds = self.timeout_seconds
                if remaining is not None:
                    timeout_seconds = min(timeout_seconds, max(remaining, 0.1))
                completed = _run_cli_with_timeout(
                    command,
                    input_text=prompt_text if self.prompt_via_stdin else None,
                    environment=environment,
                    directory=directory,
                    timeout_seconds=timeout_seconds,
                )
            if completed.returncode:
                detail = ((completed.stderr or "") + "\n" + (completed.stdout or ""))[-8000:]
                raise RuntimeError(
                    f"{self.backend_name} headless command exited "
                    f"{completed.returncode}: {detail}"
                )
            return str(completed.stdout or "")

        def parse_action(stdout: str) -> tuple[BirdAction, dict[str, int], str]:
            action_payload, usage, resolved_model = _parse_cli_output(stdout)
            usage = _normalize_usage(
                usage,
                input_includes_cached=self.input_includes_cached,
            )
            return BirdAction.from_mapping(action_payload), usage, resolved_model

        stdout = invoke(prompt)
        try:
            action, usage, resolved_model = parse_action(stdout)
        except ValueError as exc:
            # Both CLIs sometimes return a prose/json status event instead of
            # the requested action object. Restarting the stateless decision
            # once with the same public state is an output-protocol repair,
            # not a new evidence-gathering turn.
            try:
                first_usage, first_model = _usage_from_cli_output(
                    stdout, input_includes_cached=self.input_includes_cached
                )
            except ValueError:
                first_usage, first_model = (
                    {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0},
                    "",
                )
            retry_prompt = (
                prompt
                + "\n\nOUTPUT PROTOCOL REPAIR: Your prior output was rejected because "
                + str(exc)
                + ". Return exactly one JSON object with an allowed action and its "
                "required non-empty arguments. Do not return analysis, status, Markdown, "
                "or any other JSON shape."
            )
            try:
                action, retry_usage, resolved_model = parse_action(invoke(retry_prompt))
            except ValueError as retry_exc:
                raise BirdActionProtocolError(
                    f"{self.backend_name} did not emit a legal BIRD action after "
                    f"one output-protocol retry: {retry_exc}"
                ) from retry_exc
            usage = {
                key: int(first_usage.get(key) or 0) + int(retry_usage.get(key) or 0)
                for key in retry_usage
            }
            resolved_model = resolved_model or first_model
            self.runtime_metadata["output_protocol_retries"] = (
                int(self.runtime_metadata.get("output_protocol_retries") or 0) + 1
            )
        self.runtime_metadata["resolved_model"] = resolved_model or self.model
        self.runtime_metadata["resolved_model_source"] = (
            "cli_output" if resolved_model else "cli_argument"
        )
        if resolved_model and resolved_model != self.model:
            raise RuntimeError(
                f"Resolved model {resolved_model!r} does not match {self.model!r}."
            )
        self.runtime_metadata["usage_available"] = bool(sum(usage.values()))
        return action, usage


def ClaudeCodeAdapter(
    *, model: str, api_base: str | None = None, api_key: str | None = None
) -> HeadlessCLIAdapter:
    # Claude Code speaks Anthropic Messages. Route through the local bridge
    # whenever one is configured so gateways that expose Claude only through
    # OpenAI-compatible Chat Completions use the same verified transport.
    bridge_base = os.getenv("BIRD_CLAUDE_API_BASE")
    claude_api_base = bridge_base or api_base
    command_args: list[str] = [
        "-p",
        "--output-format",
        "json",
        "--model",
        "{model}",
        "--permission-mode",
        "dontAsk",
        "--tools",
        "",
    ]
    if _claude_bare_mode_enabled():
        command_args.append("--bare")
    adapter = HeadlessCLIAdapter(
        backend_name="claude-code",
        executable=os.getenv("BIRD_CLAUDE_EXECUTABLE", "claude"),
        model=model,
        api_base=claude_api_base,
        api_key=api_key,
        command_args=tuple(command_args),
        prompt_via_stdin=True,
    )
    if claude_api_base != api_base and api_base:
        adapter.runtime_metadata.update(
            {
                "gateway_upstream_host": _safe_host(api_base),
                "gateway_protocol_bridge": "anthropic_messages_to_openai",
            }
        )
    return adapter


def _codex_bridge_base(model: str, api_base: str | None) -> tuple[str | None, str | None]:
    """Select the compatible local Responses bridge without changing a model."""

    deepseek_bridge = os.getenv("BIRD_CODEX_DEEPSEEK_API_BASE")
    if model == "deepseek-v4-flash" and deepseek_bridge:
        return deepseek_bridge, "responses_to_chat_completions"
    return os.getenv("BIRD_CODEX_API_BASE") or api_base, "responses_to_gateway"


def CodexAdapter(
    *, model: str, api_base: str | None = None, api_key: str | None = None
) -> HeadlessCLIAdapter:
    codex_api_base, bridge_kind = _codex_bridge_base(model, api_base)
    command_args: list[str] = [
        "exec",
        "--json",
        "--model",
        "{model}",
        "-c",
        "model_provider=tableflow_gateway",
        "-c",
        "model_providers.tableflow_gateway.name=TableFlowGateway",
        "-c",
        "model_providers.tableflow_gateway.base_url={api_base}",
        "-c",
        "model_providers.tableflow_gateway.env_key=OPENAI_API_KEY",
        "-c",
        "model_providers.tableflow_gateway.wire_api=responses",
        "-c",
        "model_providers.tableflow_gateway.requires_openai_auth=false",
    ]
    if _codex_minimal_tools_enabled():
        # BIRD exposes its entire allowed action surface in the prompt. These
        # local workstation tools cannot access that isolated service surface
        # and otherwise encourage unrelated tool loops inside one CLI turn.
        for feature in ("apps", "browser_use", "computer_use", "shell_tool"):
            command_args.extend(("--disable", feature))
    command_args.extend((
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
    ))
    adapter = HeadlessCLIAdapter(
        backend_name="codex",
        executable=os.getenv("BIRD_CODEX_EXECUTABLE", "codex"),
        model=model,
        api_base=codex_api_base,
        api_key=api_key,
        command_args=tuple(command_args),
        prompt_via_stdin=True,
        input_includes_cached=True,
    )
    if codex_api_base != api_base and api_base:
        adapter.runtime_metadata.update(
            {
                "gateway_upstream_host": _safe_host(api_base),
                "gateway_protocol_bridge": bridge_kind,
            }
        )
    return adapter


@dataclass
class NativeMCPCLIAdapter:
    """Run one BIRD phase in a CLI session with only task-scoped MCP tools.

    This is deliberately separate from ``HeadlessCLIAdapter``.  The latter
    evaluates text-to-JSON action selection, while this adapter evaluates the
    CLI's native tool loop against the same official services and budgets.
    """

    backend_name: str
    executable: str
    model: str
    api_base: str | None = None
    api_key: str | None = None
    timeout_seconds: float = field(default_factory=_native_mcp_timeout_seconds)
    input_includes_cached: bool = False
    runtime_metadata: dict[str, Any] = field(init=False)
    _services: BirdServiceUrls | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        resolved = shutil.which(self.executable)
        if not resolved:
            raise RuntimeError(f"Headless CLI {self.executable!r} is not on PATH.")
        self.executable = resolved
        self.runtime_metadata = {
            "adapter": type(self).__name__,
            "cli": self.executable,
            "cli_version": _command_version(self.executable),
            "model": self.model,
            "api_base_host": _safe_host(self.api_base or ""),
            "usage_source": "cli_machine_output",
            "native_mcp_tools": True,
            "request_timeout_seconds": self.timeout_seconds,
            "input_token_semantics": (
                "uncached_after_cached_subtraction"
                if self.input_includes_cached
                else "provider_reported_uncached"
            ),
        }

    def configure_services(self, urls: BirdServiceUrls) -> None:
        self._services = urls

    def run_native_phase(self, state: BirdTurnState) -> NativePhaseResult:
        if self._services is None:
            raise RuntimeError("Bird service URLs were not configured for native MCP adapter.")
        with tempfile.TemporaryDirectory(prefix="tableflow-bird-native-mcp-") as directory:
            root = Path(directory)
            event_log = root / "events.jsonl"
            config_path = root / "bird-mcp.json"
            config_path.write_text(
                json.dumps(
                    {
                        "task_id": state.task.instance_id,
                        "mode": state.mode,
                        "phase": state.phase,
                        "allowed_actions": state.allowed_actions,
                        "budget_remaining": state.budget_remaining,
                        "reserved_submit_budget": state.reserved_submit_budget,
                        "clarification_remaining": state.clarification_remaining,
                        "max_actions": 40,
                        "max_submissions": 2,
                        "event_log": str(event_log),
                        "services": {
                            "database": self._services.database,
                            "user_simulator": self._services.user_simulator,
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            environment = self._environment(config_path, event_log, root)
            command = self._command(config_path, root)
            if self.backend_name == "codex":
                _verify_codex_mcp_registration(
                    self.executable,
                    environment=environment,
                    directory=directory,
                )
            timeout_seconds = self.timeout_seconds
            if state.time_remaining_seconds is not None:
                timeout_seconds = min(
                    timeout_seconds, max(state.time_remaining_seconds, 0.1)
                )
            completed = _run_cli_with_timeout(
                command,
                input_text=_native_prompt(state),
                environment=environment,
                directory=directory,
                timeout_seconds=timeout_seconds,
            )
            if completed.returncode:
                detail = ((completed.stderr or "") + "\n" + (completed.stdout or ""))[-8000:]
                raise RuntimeError(
                    f"{self.backend_name} native MCP command exited {completed.returncode}: {detail}"
                )
            usage, resolved_model = _usage_from_cli_output(
                completed.stdout, input_includes_cached=self.input_includes_cached
            )
            self.runtime_metadata["resolved_model"] = resolved_model or self.model
            self.runtime_metadata["resolved_model_source"] = (
                "cli_output" if resolved_model else "cli_argument"
            )
            self.runtime_metadata["usage_available"] = bool(sum(usage.values()))
            if resolved_model and resolved_model != self.model:
                raise RuntimeError(
                    f"Resolved model {resolved_model!r} does not match {self.model!r}."
                )
            events, terminal_reason = _read_mcp_events(event_log)
            self.runtime_metadata["native_mcp_event_count"] = len(events)
            if not events and terminal_reason is None:
                terminal_reason = "no_mcp_actions"
            return NativePhaseResult(events, usage, terminal_reason)

    def _environment(self, config_path: Path, event_log: Path, root: Path) -> dict[str, str]:
        environment = os.environ.copy()
        if self.api_key:
            environment["OPENAI_API_KEY"] = self.api_key
            environment["ANTHROPIC_API_KEY"] = self.api_key
        if self.api_base:
            environment["OPENAI_BASE_URL"] = self.api_base
            environment["OPENAI_API_BASE"] = self.api_base
            environment["ANTHROPIC_BASE_URL"] = _anthropic_base(self.api_base)
        environment["BIRD_MCP_CONFIG"] = str(config_path)
        environment["BIRD_MCP_EVENT_LOG"] = str(event_log)
        if self.backend_name == "codex":
            # A fresh CODEX_HOME triggers a full plugin-cache bootstrap before
            # every task, which can consume the entire task timeout without a
            # model request or BIRD action. Keep only Codex's static runtime
            # cache across tasks; each invocation remains --ephemeral and gets
            # a new workspace, MCP config, action budget, database, and event
            # log, so no task conversation or BIRD evidence is reused.
            runtime_home = _codex_runtime_home()
            environment["CODEX_HOME"] = str(runtime_home)
            (runtime_home / "config.toml").write_text(
                _codex_config(self.api_base or "", config_path, event_log, root), encoding="utf-8"
            )
        return environment

    def _command(self, config_path: Path, root: Path) -> list[str]:
        if self.backend_name == "claude-code":
            return [
                self.executable,
                "-p",
                "--output-format", "json",
                "--model", self.model,
                "--bare",
                "--strict-mcp-config",
                "--mcp-config", str(_claude_mcp_config(config_path, root)),
                "--permission-mode", "dontAsk",
                "--allowedTools", ",".join(
                    f"mcp__bird__{action}" for action in state_actions_from_config(config_path)
                ),
            ]
        return [
            self.executable,
            "--enable", "mcp_2026_07_28",
            "exec",
            "--json",
            "--model", self.model,
            "--sandbox", "read-only",
            "--cd", str(root),
            "--skip-git-repo-check",
            "--ephemeral",
            "--ignore-rules",
        ]


def NativeClaudeCodeAdapter(
    *, model: str, api_base: str | None = None, api_key: str | None = None
) -> NativeMCPCLIAdapter:
    # Keep native MCP on the same verified Anthropic-to-OpenAI bridge used by
    # the legacy adapter.  MCP changes only tool orchestration.
    bridge_base = os.getenv("BIRD_CLAUDE_API_BASE")
    claude_api_base = bridge_base or api_base
    adapter = NativeMCPCLIAdapter(
        backend_name="claude-code",
        executable=os.getenv("BIRD_CLAUDE_EXECUTABLE", "claude"),
        model=model,
        api_base=claude_api_base,
        api_key=api_key,
    )
    if claude_api_base != api_base and api_base:
        adapter.runtime_metadata.update(
            {
                "gateway_upstream_host": _safe_host(api_base),
                "gateway_protocol_bridge": "anthropic_messages_to_openai",
            }
        )
    return adapter


def NativeCodexAdapter(
    *, model: str, api_base: str | None = None, api_key: str | None = None
) -> NativeMCPCLIAdapter:
    codex_api_base, bridge_kind = _codex_bridge_base(model, api_base)
    adapter = NativeMCPCLIAdapter(
        backend_name="codex",
        executable=os.getenv("BIRD_CODEX_EXECUTABLE", "codex"),
        model=model,
        api_base=codex_api_base,
        api_key=api_key,
        input_includes_cached=True,
    )
    if codex_api_base != api_base and api_base:
        adapter.runtime_metadata.update(
            {
                "gateway_upstream_host": _safe_host(api_base),
                "gateway_protocol_bridge": bridge_kind,
            }
        )
    return adapter


def _headless_prompt(state: BirdTurnState) -> str:
    decisions_used = sum(
        1
        for row in state.history
        if str(row.get("action") or "") in ACTION_DESCRIPTIONS
    )
    public_task = {
        "instance_id": state.task.instance_id,
        "selected_database": state.task.selected_database,
        "query": state.task.amb_user_query,
        "has_follow_up": state.task.has_follow_up,
    }
    payload = {
        "task": public_task,
        "mode": state.mode,
        "phase": state.phase,
        "phase_objective": state.objective or state.message,
        "message": state.message,
        "allowed_actions": {
            name: ACTION_DESCRIPTIONS[name] for name in state.allowed_actions
        },
        "history": state.history,
        "budget_remaining": state.budget_remaining,
        "clarification_remaining": state.clarification_remaining,
        "debug_attempt": state.debug_attempt,
        "decision_turns_used": decisions_used,
    }
    efficiency_guidance = ""
    if _headless_efficiency_guidance_enabled():
        target = _headless_efficiency_target()
        payload["decision_turns_target"] = target
        try:
            action_limit = int(os.getenv("BIRD_ACTION_HARNESS_LIMIT", "0"))
        except ValueError:
            action_limit = 0
        if action_limit > 0:
            payload["decision_turns_limit"] = action_limit
            payload["decision_turns_remaining"] = max(0, action_limit - decisions_used)
        efficiency_guidance = (
            " Work efficiently while preserving correctness. Do not enumerate all "
            "knowledge definitions or column descriptions unless each is relevant "
            "to the objective. First obtain schema and only targeted evidence, then "
            "validate a candidate with SQL and submit when the evidence is sufficient. "
            f"Aim to finish within about {target} decisions; this is a target rather "
            "than a hard limit for genuinely complex tasks."
        )
        if decisions_used >= target:
            efficiency_guidance += (
                " You have reached that target: return submit_sql now using the "
                "best evidence already collected; do not request more evidence."
            )
        elif decisions_used >= max(target - 2, 1):
            efficiency_guidance += (
                " You are in the final decision window: do not request additional "
                "schema, column, or knowledge metadata. Only execute SQL to validate "
                "an already formed candidate, or submit_sql if it is ready."
            )
        if action_limit > 0:
            efficiency_guidance += (
                f" The harness stops after {action_limit} official actions; "
                f"{max(0, action_limit - decisions_used)} remain."
            )
    return (
        "Act as a headless interactive data extraction agent. Choose exactly one "
        "allowed action using runtime evidence in history."
        + efficiency_guidance
        + " Return only JSON with "
        "shape {\"action\": string, \"arguments\": object}.\n"
        + json.dumps(payload, ensure_ascii=False, default=str)
    )


def _headless_efficiency_guidance_enabled() -> bool:
    value = os.getenv("BIRD_HEADLESS_EFFICIENCY_GUIDANCE", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _headless_efficiency_target() -> int:
    try:
        return max(1, int(os.getenv("BIRD_HEADLESS_ACTION_TARGET", "8")))
    except ValueError:
        return 8


def _native_prompt(state: BirdTurnState) -> str:
    objective = state.objective or state.message
    payload = {
        "task": {
            "instance_id": state.task.instance_id,
            "selected_database": state.task.selected_database,
            "query": state.task.amb_user_query,
            "has_follow_up": state.task.has_follow_up,
        },
        "mode": state.mode,
        "phase": state.phase,
        "phase_objective": objective,
        "message": state.message,
        "allowed_actions": state.allowed_actions,
        "initial_context": state.history,
        "budget_remaining": state.budget_remaining,
        "clarification_remaining": state.clarification_remaining,
    }
    return (
        "Solve exactly this current BIRD phase using only the available MCP tools. "
        "Treat tool results as authoritative. For a-interact, inspect schema and test SQL before "
        "submitting when useful. For c-interact, ask only a specific ambiguity question; do not ask "
        "broad questions about what the user wants. Before submitting, account for every requested "
        "output, grouping, ordering, calculation, and filter. If the request uses an undefined score, "
        "index, threshold, classification rule, business criterion, or formula, ask one focused question "
        "for the missing definition instead of guessing. Submit only after you have a justified SQL. "
        "After a successful submit_sql, stop. If it is rejected, use the rejection evidence and make "
        "one materially different correction; do not merely rename aliases or repeat equivalent SQL. "
        "Do not access files, shell, web, or non-MCP tools."
        + "\n"
        + json.dumps(payload, ensure_ascii=False, default=str)
    )


def _claude_mcp_config(config_path: Path, root: Path) -> Path:
    path = root / "claude-mcp.json"
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "bird": {
                        "command": sys.executable,
                        "args": ["-m", "tableflow_bench.extraction.bird_interact.native_mcp"],
                        "env": {
                            "BIRD_MCP_CONFIG": str(config_path),
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def state_actions_from_config(config_path: Path) -> list[str]:
    """Read the per-phase allowlist once when constructing the Claude command."""
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    return [str(action) for action in payload.get("allowed_actions") or []]


def _codex_config(api_base: str, config_path: Path, event_log: Path, workspace_root: Path) -> str:
    # JSON string literals are also valid TOML basic strings for these values.
    quote = json.dumps
    return "\n".join(
        [
            'model_provider = "tableflow_gateway"',
            "[model_providers.tableflow_gateway]",
            'name = "TableFlowGateway"',
            f"base_url = {quote(api_base.rstrip('/'))}",
            'env_key = "OPENAI_API_KEY"',
            'wire_api = "responses"',
            "requires_openai_auth = false",
            # ZCloud exposes an OpenAI-compatible gateway, not OpenAI's
            # private Responses namespace extension. Flatten MCP actions to
            # ordinary function schemas before the local protocol bridge.
            "[model_providers.tableflow_gateway.capabilities]",
            "namespace_tools = false",
            # Terra normally nests tools inside Code Mode. The task-scoped
            # BIRD namespace must stay direct: it has no shell or filesystem
            # capability and its actions are the benchmark's only contract.
            "[features.code_mode]",
            'direct_only_tool_namespaces = ["mcp__bird"]',
            "[non_prefixed_mcp_tool_names]",
            'server_names = ["bird"]',
            "[mcp_servers.bird]",
            "enabled = true",
            # The BIRD server is task-scoped, locally launched, and exposes
            # only the official action allowlist. Native headless Codex has
            # no UI to answer an MCP approval prompt, so approve this server
            # alone while retaining the read-only CLI sandbox.
            'default_tools_approval_mode = "approve"',
            f"command = {quote(sys.executable)}",
            'args = ["-m", "tableflow_bench.extraction.bird_interact.native_mcp"]',
            "[mcp_servers.bird.env]",
            f"BIRD_MCP_CONFIG = {quote(str(config_path))}",
            f"BIRD_MCP_EVENT_LOG = {quote(str(event_log))}",
            f"[projects.{quote(str(workspace_root)).replace(chr(34), chr(39))}]",
            'trust_level = "trusted"',
            "",
        ]
    )


def _codex_runtime_home() -> Path:
    """Return the static, task-data-free Codex bootstrap cache location."""

    configured = os.getenv("BIRD_CODEX_RUNTIME_HOME", "").strip()
    if configured:
        home = Path(configured).expanduser()
    else:
        local_app_data = os.getenv("LOCALAPPDATA") or tempfile.gettempdir()
        home = Path(local_app_data) / "DataFlow-Table" / "bird-codex-runtime"
    home.mkdir(parents=True, exist_ok=True)
    return home


def _verify_codex_mcp_registration(
    executable: str, *, environment: Mapping[str, str], directory: str
) -> None:
    """Fail before a model call if Codex did not load the task MCP server."""

    completed = _run_cli_with_timeout(
        [executable, "mcp", "list"],
        input_text=None,
        environment=environment,
        directory=directory,
        timeout_seconds=20.0,
    )
    output = (completed.stdout or "") + "\n" + (completed.stderr or "")
    if completed.returncode or not re.search(r"(?m)^bird\s+", output):
        detail = output[-2000:].strip()
        raise RuntimeError(
            "Codex did not load the required task-scoped BIRD MCP server before the model call. "
            f"codex mcp list: {detail}"
        )


def _read_mcp_events(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    if not path.exists():
        return [], None
    events: list[dict[str, Any]] = []
    terminal_reason = None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("type") == "terminal":
            terminal_reason = str(row.get("reason") or "") or terminal_reason
        elif row.get("action"):
            events.append(row)
    return events, terminal_reason


def _usage_from_cli_output(
    stdout: str, *, input_includes_cached: bool
) -> tuple[dict[str, int], str]:
    rows: list[dict[str, Any]] = []
    raw = str(stdout or "").strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            rows.append(parsed)
    except json.JSONDecodeError:
        for line in raw.splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                rows.append(item)
    if not rows:
        raise ValueError("Headless CLI produced no machine-readable JSON output.")
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
    model = ""
    for row in rows:
        model = str(row.get("model") or model)
        if not model and isinstance(row.get("modelUsage"), Mapping):
            names = list(row["modelUsage"])
            if len(names) == 1:
                model = str(names[0])
        for usage_row in _usage_rows(row):
            _add_usage(usage, usage_row)
    return _normalize_usage(usage, input_includes_cached=input_includes_cached), model


def _parse_cli_output(stdout: str) -> tuple[dict[str, Any], dict[str, int], str]:
    rows: list[dict[str, Any]] = []
    raw = str(stdout or "").strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            rows.append(parsed)
    except json.JSONDecodeError:
        for line in raw.splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                rows.append(item)
    if not rows:
        raise ValueError("Headless CLI produced no machine-readable JSON output.")

    usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
    resolved_model = ""
    text_candidates: list[str] = []
    for row in rows:
        resolved_model = str(row.get("model") or resolved_model)
        if not resolved_model and isinstance(row.get("modelUsage"), Mapping):
            model_names = list(row["modelUsage"])
            if len(model_names) == 1:
                resolved_model = str(model_names[0])
        for usage_row in _usage_rows(row):
            _add_usage(usage, usage_row)
        # CLI versions do not all use the same JSON event shape. Traverse only
        # known text-bearing fields so a nested final assistant message is not
        # mistaken for a missing BIRD action.
        text_candidates.extend(_cli_text_candidates(row))
    for candidate in reversed(text_candidates):
        try:
            payload = _json_action_object(candidate)
        except ValueError:
            continue
        if payload.get("action"):
            return payload, usage, resolved_model
    for row in reversed(rows):
        if row.get("action"):
            return row, usage, resolved_model
    raise ValueError("Headless CLI JSON did not contain an action object.")


def _cli_text_candidates(value: Any, *, _depth: int = 0) -> list[str]:
    """Collect textual assistant output from supported CLI JSON event shapes."""

    if _depth > 6:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [text for item in value for text in _cli_text_candidates(item, _depth=_depth + 1)]
    if not isinstance(value, Mapping):
        return []

    candidates: list[str] = []
    for key in ("result", "text", "content", "message", "item", "output", "response"):
        if key in value:
            candidates.extend(_cli_text_candidates(value[key], _depth=_depth + 1))
    return candidates


def _json_action_object(text: str) -> dict[str, Any]:
    """Extract one structured action from machine-readable CLI text."""

    raw = str(text or "").strip()
    candidates = [raw]
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start : end + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    raise ValueError("Machine-readable CLI text did not contain a JSON object.")


def _usage_rows(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Prefer populated top-level usage, then Claude Code's per-model usage."""

    direct = payload.get("usage")
    if isinstance(direct, Mapping) and any(
        _token_value(direct, key)
        for key in (
            "input_tokens",
            "prompt_tokens",
            "inputTokens",
            "output_tokens",
            "completion_tokens",
            "outputTokens",
        )
    ):
        return [direct]
    model_usage = payload.get("modelUsage")
    if isinstance(model_usage, Mapping):
        return [value for value in model_usage.values() if isinstance(value, Mapping)]
    return [direct] if isinstance(direct, Mapping) else []


def _token_value(usage: Mapping[str, Any], *keys: str) -> int:
    for key in keys:
        value = usage.get(key)
        if value not in (None, ""):
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return 0


def _add_usage(total: dict[str, int], source: Mapping[str, Any]) -> None:
    total["input_tokens"] += _token_value(
        source, "input_tokens", "prompt_tokens", "inputTokens"
    )
    total["output_tokens"] += _token_value(
        source, "output_tokens", "completion_tokens", "outputTokens"
    )
    total["cached_input_tokens"] += _token_value(
        source,
        "cached_input_tokens",
        "cache_read_input_tokens",
        "cacheReadInputTokens",
    )


def _normalize_usage(
    usage: Mapping[str, int], *, input_includes_cached: bool
) -> dict[str, int]:
    normalized = {key: int(value or 0) for key, value in usage.items()}
    if input_includes_cached:
        normalized["input_tokens"] = max(
            normalized.get("input_tokens", 0)
            - normalized.get("cached_input_tokens", 0),
            0,
        )
    return normalized


def _command_version(executable: str) -> str:
    completed = subprocess.run(
        _platform_command([executable, "--version"]),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    if completed.returncode:
        raise RuntimeError(f"Cannot execute {shlex.quote(executable)} --version")
    return (completed.stdout or completed.stderr or "").strip()


def _run_cli_with_timeout(
    command: Sequence[str],
    *,
    input_text: str | None,
    environment: Mapping[str, str],
    directory: str | Path,
    timeout_seconds: float,
) -> subprocess.CompletedProcess[str]:
    """Run a headless CLI and terminate its whole process tree on timeout.

    Windows CLI shims commonly launch Node and a native binary below a ``.cmd``
    wrapper. ``subprocess.run(..., timeout=...)`` only terminates that wrapper,
    which can leave an orphaned model call consuming budget indefinitely.
    """
    platform_command = _platform_command(command)
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    process = subprocess.Popen(
        platform_command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=dict(environment),
        cwd=str(directory),
        creationflags=creationflags,
    )
    try:
        stdout, stderr = process.communicate(input=input_text, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        if os.name == "nt":
            # ``taskkill`` itself can hang while a CLI wrapper is shutting
            # down a child Node process. Bound both termination and reaping so
            # a 90-second action timeout cannot silently become 20 minutes.
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=10,
                )
            except subprocess.TimeoutExpired:
                pass
        else:
            process.kill()
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            # ``taskkill /T`` may have killed descendants but not reaped the
            # original shim yet. Kill that parent as a final bounded fallback.
            try:
                process.kill()
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate(timeout=5)
        raise RuntimeError(
            f"Headless CLI exceeded its {timeout_seconds:.0f}s timeout; "
            "the CLI process tree was terminated."
        ) from exc
    return subprocess.CompletedProcess(platform_command, process.returncode, stdout, stderr)


def _platform_command(command: Sequence[str]) -> list[str]:
    """Run Windows CLI shims through their host shells."""
    executable = str(command[0])
    extension = os.path.splitext(executable)[1].lower()
    if os.name == "nt" and extension in {".cmd", ".bat"}:
        return [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/s",
            "/c",
            subprocess.list2cmdline(list(command)),
        ]
    if os.name == "nt" and extension == ".ps1":
        return [
            shutil.which("powershell.exe") or "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            executable,
            *list(command[1:]),
        ]
    return list(command)


def _safe_host(api_base: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(str(api_base or "")).netloc


def _anthropic_base(api_base: str) -> str:
    base = str(api_base or "").rstrip("/")
    return base[:-3] if base.lower().endswith("/v1") else base


def _replace_tokens(value: str, replacements: Mapping[str, str]) -> str:
    result = value
    for token, replacement in replacements.items():
        result = result.replace(token, replacement)
    return result
