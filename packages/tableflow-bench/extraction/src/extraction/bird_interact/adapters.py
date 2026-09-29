"""Concrete action adapters for TableFlow, Claude Code, and Codex."""

from __future__ import annotations

import json
import os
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
    "get_all_column_meanings": "Return all available column descriptions.",
    "get_column_meaning": "Return one column meaning; arguments: table_name, column_name.",
    "get_all_external_knowledge_names": "List available external knowledge names.",
    "get_knowledge_definition": "Read one external knowledge definition; argument: knowledge_name.",
    "get_all_knowledge_definitions": "Read all available external knowledge definitions.",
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
    return InteractiveExtractionTurn(
        task_id=state.task.instance_id,
        mode=state.mode,
        phase=state.phase,
        objective=state.objective or state.message,
        feedback=state.message,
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
        self._planner = InteractiveSQLAgent(
            model=self.model,
            api_base=self.api_base,
            api_key=self.api_key,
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
            "model": self.model,
            "api_base_host": _safe_host(self._planner.api_base),
            "usage_source": "provider_response",
            "input_token_semantics": "provider_reported_uncached",
        }

    def next_action(self, state: BirdTurnState) -> tuple[BirdAction, dict[str, int]]:
        try:
            decision = self._planner.next_action(_interactive_turn_from_state(state))
        except ValueError as exc:
            raise BirdActionProtocolError(
                f"TableFlow interactive agent emitted an invalid action plan: {exc}"
            ) from exc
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


@dataclass
class HeadlessCLIAdapter:
    """Run one isolated machine-readable CLI decision per benchmark turn."""

    backend_name: str
    executable: str
    model: str
    command_args: Sequence[str]
    api_base: str | None = None
    api_key: str | None = None
    timeout_seconds: float = 180.0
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
                completed = subprocess.run(
                    _platform_command(command),
                    input=prompt_text if self.prompt_via_stdin else None,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=environment,
                    cwd=directory,
                    timeout=self.timeout_seconds,
                    check=False,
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
    return HeadlessCLIAdapter(
        backend_name="claude-code",
        executable=os.getenv("BIRD_CLAUDE_EXECUTABLE", "claude"),
        model=model,
        api_base=api_base,
        api_key=api_key,
        command_args=(
            "-p",
            "--output-format",
            "json",
            "--model",
            "{model}",
            "--permission-mode",
            "dontAsk",
            "--tools",
            "",
        ),
        prompt_via_stdin=True,
    )


def CodexAdapter(
    *, model: str, api_base: str | None = None, api_key: str | None = None
) -> HeadlessCLIAdapter:
    codex_api_base = os.getenv("BIRD_CODEX_API_BASE") or api_base
    adapter = HeadlessCLIAdapter(
        backend_name="codex",
        executable=os.getenv("BIRD_CODEX_EXECUTABLE", "codex"),
        model=model,
        api_base=codex_api_base,
        api_key=api_key,
        command_args=(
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
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
        ),
        prompt_via_stdin=True,
        input_includes_cached=True,
    )
    if codex_api_base != api_base and api_base:
        adapter.runtime_metadata.update(
            {
                "gateway_upstream_host": _safe_host(api_base),
                "gateway_protocol_bridge": "responses_to_anthropic_messages",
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
    timeout_seconds: float = 600.0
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
            completed = subprocess.run(
                _platform_command(command),
                input=_native_prompt(state),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=environment,
                cwd=directory,
                timeout=self.timeout_seconds,
                check=False,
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
            environment["CODEX_HOME"] = str(root / "codex-home")
            Path(environment["CODEX_HOME"]).mkdir(parents=True, exist_ok=True)
            (Path(environment["CODEX_HOME"]) / "config.toml").write_text(
                _codex_config(self.api_base or "", config_path, event_log), encoding="utf-8"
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
            "exec",
            "--json",
            "--model", self.model,
            "--sandbox", "read-only",
            "--skip-git-repo-check",
            "--ephemeral",
            "--ignore-rules",
        ]


def NativeClaudeCodeAdapter(
    *, model: str, api_base: str | None = None, api_key: str | None = None
) -> NativeMCPCLIAdapter:
    return NativeMCPCLIAdapter(
        backend_name="claude-code",
        executable=os.getenv("BIRD_CLAUDE_EXECUTABLE", "claude"),
        model=model,
        api_base=api_base,
        api_key=api_key,
    )


def NativeCodexAdapter(
    *, model: str, api_base: str | None = None, api_key: str | None = None
) -> NativeMCPCLIAdapter:
    codex_api_base = os.getenv("BIRD_CODEX_API_BASE") or api_base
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
                "gateway_protocol_bridge": "responses_to_anthropic_messages",
            }
        )
    return adapter


def _headless_prompt(state: BirdTurnState) -> str:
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
    }
    return (
        "Act as a headless interactive data extraction agent. Choose exactly one "
        "allowed action using runtime evidence in history. Return only JSON with "
        "shape {\"action\": string, \"arguments\": object}.\n"
        + json.dumps(payload, ensure_ascii=False, default=str)
    )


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


def _codex_config(api_base: str, config_path: Path, event_log: Path) -> str:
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
            "[mcp_servers.bird]",
            f"command = {quote(sys.executable)}",
            'args = ["-m", "tableflow_bench.extraction.bird_interact.native_mcp"]',
            "[mcp_servers.bird.env]",
            f"BIRD_MCP_CONFIG = {quote(str(config_path))}",
            f"BIRD_MCP_EVENT_LOG = {quote(str(event_log))}",
            "",
        ]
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
            usage["input_tokens"] += int(usage_row.get("input_tokens") or usage_row.get("prompt_tokens") or 0)
            usage["output_tokens"] += int(usage_row.get("output_tokens") or usage_row.get("completion_tokens") or 0)
            usage["cached_input_tokens"] += int(usage_row.get("cached_input_tokens") or usage_row.get("cache_read_input_tokens") or 0)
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
            usage["input_tokens"] += int(
                usage_row.get("input_tokens")
                or usage_row.get("prompt_tokens")
                or 0
            )
            usage["output_tokens"] += int(
                usage_row.get("output_tokens")
                or usage_row.get("completion_tokens")
                or 0
            )
            usage["cached_input_tokens"] += int(
                usage_row.get("cached_input_tokens")
                or usage_row.get("cache_read_input_tokens")
                or 0
            )
        for candidate in (
            row.get("result"),
            row.get("text"),
            (row.get("item") or {}).get("text") if isinstance(row.get("item"), dict) else None,
            (row.get("message") or {}).get("content") if isinstance(row.get("message"), dict) else None,
        ):
            if isinstance(candidate, str):
                text_candidates.append(candidate)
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
    rows: list[Mapping[str, Any]] = []
    direct = payload.get("usage")
    if isinstance(direct, Mapping):
        rows.append(direct)
    model_usage = payload.get("modelUsage")
    if not rows and isinstance(model_usage, Mapping):
        rows.extend(value for value in model_usage.values() if isinstance(value, Mapping))
    return rows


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
