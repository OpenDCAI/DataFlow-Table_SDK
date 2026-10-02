from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, ClassVar

from tableflow.core.config import get_model


DEFAULT_ALLOWED_TOOLS = [
    "Task",
    "mcp__table_processing__inspect_table",
    "mcp__table_processing__processing_help",
    "mcp__table_processing__apply_cell_patch",
    "mcp__table_processing__recalculate_candidate",
    "mcp__table_processing__read_observation",
    "mcp__table_processing__execute_candidate",
    "mcp__table_processing__run_python",
    "mcp__table_processing__submit_candidate",
    "mcp__table_processing__investigate_python",
    "mcp__table_processing__run_bash",
]

DEFAULT_DISALLOWED_TOOLS = [
    "Bash",
    "Edit",
    "Write",
    "WebFetch",
    "WebSearch",
    "NotebookEdit",
]


@dataclass
class SDKProcessingConfig:
    model_name: str
    provider_protocol: str = "claude_agent_sdk"
    chat_max_output_tokens: int = 16000
    chat_temperature: float = 0.0
    # Omitted unless explicitly configured. Native Claude thinking/effort is
    # not silently translated into a vendor-specific Chat Completions option.
    chat_reasoning_effort: str | None = None
    fallback_model: str | None = None
    # One model/session owns task semantics by default. Optional node routing
    # is explicit because a weaker planner must not outrank the main model.
    analysis_model: str | None = None
    fast_model: str | None = None
    node_model_routing: bool = False
    max_turns: int = 24
    subagent_max_turns: int = 10
    repair_rounds: int = 1
    max_budget_usd: float | None = None
    task_budget_tokens: int | None = None
    permission_mode: str = "bypassPermissions"
    effort: str = "medium"
    thinking_enabled: bool = True
    max_thinking_tokens: int = 0  # 0 = auto from effort (medium→4096, high→8192)
    bare_mode: bool = True
    isolate_claude_config: bool = True
    short_context_mode: bool = False
    stable_python_sandbox: bool = True
    candidate_probe_enabled: bool = True
    # One initial artifact plus bounded model-chosen revisions.  Five is an
    # allowance, not a requirement: the model may finish after the first
    # candidate and the runtime never forces review of a satisfactory result.
    candidate_probe_max_executions: int = 5
    candidate_probe_timeout_sec: int = 180
    excel_recalculation_mode: str = "auto"
    excel_executable: str = ""
    allowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_TOOLS))
    disallowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_DISALLOWED_TOOLS))
    extra_env: dict[str, str] = field(default_factory=dict)
    workspace_copy_limit_mb: int = 25
    execution_timeout_sec: int = 600
    task_total_timeout_sec: int = 0  # Optional total deadline, independent of one script.
    # Historical rule/IR/memory diagnostics are offline observability only.
    # Production defaults must not spend latency or fail a task by running them.
    legacy_shadow_diagnostics: bool = False
    # Optional cost guard. Disabled by default so it cannot reduce capability;
    # deployments may enable it when repeated identical blockers are terminal.
    max_repeated_semantic_blockers: int = 0
    explicit_subagent_prepass: bool = False
    # Phase E: Best-of-N candidate generation (generates N scripts, scores, picks best)
    best_of_n: int = 1  # Default off for clean deterministic runs; set DF_PROCESSING_SDK_BEST_OF_N=2 to enable.
    candidate_temperature_diversity: float = 0.5  # Higher = more diverse candidates
    # Run an independent monolithic initial candidate beside a successful
    # incremental candidate only when the public plan is genuinely risky.
    dual_candidate_mode: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_DUAL_CANDIDATE", "off").strip().lower() or "off"
    )
    dual_candidate_abstain_repair_seed: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_DUAL_CANDIDATE_ABSTAIN_REPAIR", "0")
        .strip()
        .lower()
        in {"1", "true", "yes", "on", "enabled"}
    )

    def __post_init__(self) -> None:
        if self.provider_protocol not in {"claude_agent_sdk", "openai_chat", "anthropic_messages_direct"}:
            raise ValueError("Unsupported processing provider_protocol")
        if not 1 <= self.chat_max_output_tokens <= 65536:
            raise ValueError("chat_max_output_tokens must be in 1..65536")
        if not 0 <= self.chat_temperature <= 2:
            raise ValueError("chat_temperature must be in 0..2")

    _ANALYSIS_NODES: ClassVar[frozenset[str]] = frozenset(
        {
            "intent_profiler",
            "plan_decomposer",
            "tabular_optimizer",
            "csv_rule_binder",
            "workbook_editor",
        }
    )

    def model_for_node(self, node_name: str) -> str:
        """Return the concrete provider model assigned to a specialist node."""
        if not self.node_model_routing:
            return self.model_name
        if node_name in self._ANALYSIS_NODES:
            return self.analysis_model or self.model_name
        return self.fast_model or self.model_name

    def subagent_model_for_node(self, node_name: str) -> str:
        """Return an AgentDefinition model, preserving SDK inheritance when off."""
        if not self.node_model_routing:
            return "inherit"
        model = self.model_for_node(node_name)
        # AgentDefinition is transported by the Claude Agent SDK. Non-Claude
        # fast models are therefore used by the explicit HTTP prepass router;
        # the in-agent Task remains on the Claude orchestrator model.
        return model if model.lower().startswith("claude") else "inherit"

    def node_model_manifest(self) -> dict[str, Any]:
        """Return secret-free routing metadata for run summaries and trajectories."""
        return {
            "enabled": bool(self.node_model_routing),
            "orchestrator": self.model_name,
            "analysis_model": self.analysis_model or self.model_name,
            "fast_model": self.fast_model or self.model_name,
            "analysis_nodes": sorted(self._ANALYSIS_NODES),
            "fast_nodes": sorted(
                {
                    "csv_schema_projector",
                    "csv_numeric_order_reviewer",
                    "code_generator",
                    "artifact_finalizer",
                }
            ),
        }

    @classmethod
    def from_state(cls, state: Any) -> "SDKProcessingConfig":
        request = state.get("request", {})
        model_name = (
            (request.get("model") if isinstance(request, dict) else getattr(request, "model", ""))
            or os.getenv("DF_PROCESSING_SDK_MODEL")
            or os.getenv("DF_MODEL")
            or get_model()
        )
        fallback_model = os.getenv("DF_PROCESSING_SDK_FALLBACK_MODEL") or None
        short_context_mode = os.getenv("DF_PROCESSING_SDK_SHORT_CONTEXT", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        allowed_tools = list(DEFAULT_ALLOWED_TOOLS)
        if short_context_mode:
            allowed_tools = [tool for tool in allowed_tools if tool != "Task"]
        return cls(
            model_name=model_name,
            provider_protocol=os.getenv("DF_PROCESSING_SDK_PROVIDER_PROTOCOL", "claude_agent_sdk").strip().lower(),
            chat_max_output_tokens=int(os.getenv("DF_PROCESSING_SDK_CHAT_MAX_OUTPUT_TOKENS", "16000")),
            chat_temperature=float(os.getenv("DF_PROCESSING_SDK_CHAT_TEMPERATURE", "0")),
            chat_reasoning_effort=os.getenv("DF_PROCESSING_SDK_CHAT_REASONING_EFFORT", "").strip() or None,
            fallback_model=fallback_model,
            analysis_model=(
                os.getenv("DF_PROCESSING_SDK_ANALYSIS_MODEL", "claude-opus-4-8").strip() or model_name
            ),
            fast_model=(
                os.getenv("DF_PROCESSING_SDK_FAST_MODEL", "claude-sonnet-4-6").strip() or model_name
            ),
            node_model_routing=os.getenv("DF_PROCESSING_SDK_NODE_MODEL_ROUTING", "0").strip().lower()
            not in {"0", "false", "no", "off"},
            max_turns=int(os.getenv("DF_PROCESSING_SDK_MAX_TURNS", "24")),
            subagent_max_turns=int(os.getenv("DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS", "10")),
            repair_rounds=int(os.getenv("DF_PROCESSING_SDK_REPAIR_ROUNDS", "1")),
            max_budget_usd=_optional_float_env("DF_PROCESSING_SDK_MAX_BUDGET_USD"),
            task_budget_tokens=_optional_int_env("DF_PROCESSING_SDK_TASK_BUDGET_TOKENS"),
            permission_mode=os.getenv("DF_PROCESSING_SDK_PERMISSION_MODE", "bypassPermissions"),
            effort=os.getenv("DF_PROCESSING_SDK_EFFORT", "medium"),
            thinking_enabled=os.getenv("DF_PROCESSING_SDK_THINKING", "1").strip().lower()
            in {"1", "true", "yes", "on", "enabled"},
            max_thinking_tokens=_optional_int_env("DF_PROCESSING_SDK_MAX_THINKING_TOKENS") or 0,
            bare_mode=os.getenv("DF_PROCESSING_SDK_BARE_MODE", "1") not in {"0", "false", "False"},
            isolate_claude_config=os.getenv("DF_PROCESSING_SDK_ISOLATE_CONFIG", "1") not in {"0", "false", "False"},
            short_context_mode=short_context_mode,
            stable_python_sandbox=os.getenv("DF_PROCESSING_STABLE_SANDBOX", "1") not in {"0", "false", "False"},
            candidate_probe_enabled=os.getenv("DF_PROCESSING_SDK_CANDIDATE_PROBE", "1")
            not in {"0", "false", "False", "no", "off"},
            candidate_probe_max_executions=max(
                0, int(os.getenv("DF_PROCESSING_SDK_CANDIDATE_PROBE_MAX", "5"))
            ),
            candidate_probe_timeout_sec=max(
                1, int(os.getenv("DF_PROCESSING_SDK_CANDIDATE_PROBE_TIMEOUT_SEC", "180"))
            ),
            excel_recalculation_mode=(
                os.getenv("DF_PROCESSING_SDK_EXCEL_RECALC", "auto").strip().lower()
                or "auto"
            ),
            excel_executable=os.getenv("DF_PROCESSING_SDK_EXCEL_EXE", "").strip(),
            allowed_tools=allowed_tools,
            extra_env={},
            workspace_copy_limit_mb=int(os.getenv("DF_PROCESSING_SDK_COPY_LIMIT_MB", "25")),
            execution_timeout_sec=int(os.getenv("DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC", "600")),
            task_total_timeout_sec=int(os.getenv(
                "DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC",
                "0",
            )),
            legacy_shadow_diagnostics=os.getenv(
                "DF_PROCESSING_SDK_LEGACY_SHADOW_DIAGNOSTICS", "0"
            )
            .strip()
            .lower()
            in {"1", "true", "yes", "on", "enabled"},
            max_repeated_semantic_blockers=int(os.getenv("DF_PROCESSING_SDK_MAX_REPEATED_SEMANTIC_BLOCKERS", "0")),
            explicit_subagent_prepass=os.getenv("DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS", "0") not in {"0", "false", "False"},
            best_of_n=int(os.getenv("DF_PROCESSING_SDK_BEST_OF_N", "1")),
            candidate_temperature_diversity=float(os.getenv("DF_PROCESSING_SDK_CANDIDATE_TEMP_DIVERSITY", "0.5")),
            dual_candidate_mode=(
                os.getenv("DF_PROCESSING_SDK_DUAL_CANDIDATE", "off").strip().lower() or "off"
            ),
            dual_candidate_abstain_repair_seed=os.getenv(
                "DF_PROCESSING_SDK_DUAL_CANDIDATE_ABSTAIN_REPAIR", "0"
            )
            .strip()
            .lower()
            in {"1", "true", "yes", "on", "enabled"},
        )


def _optional_float_env(name: str) -> float | None:
    value = os.getenv(name)
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _optional_int_env(name: str) -> int | None:
    value = os.getenv(name)
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None
