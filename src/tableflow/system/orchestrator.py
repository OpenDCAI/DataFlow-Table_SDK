"""The DataFlow router agent.

A thin Claude SDK agent that decides which stages to run and calls them as
coarse-grained MCP tools. It holds NO sub-agents of its own — each stage tool
internally runs that module's full pipeline (which may use its own sub-agents).
This sidesteps the SDK constraint that sub-agents cannot nest.

claude_agent_sdk is imported lazily so the rest of the package imports without it.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path as _Path
from typing import Any

from tableflow.core.agent_runtime import sdk_result_error
from tableflow.core.config import (
    claude_sdk_env,
    claude_setting_sources,
    find_claude_settings_path,
    get_model,
)

from .prompts import build_router_system
from .registry import StageRegistry
from .stage_tools import build_stage_server
from .stages import _stage_emitter

logger = logging.getLogger(__name__)


@dataclass
class RouterArtifacts:
    final_text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    num_turns: int = 0
    cost_usd: float = 0.0
    error: str = ""
    session_id: str = ""
    session_resumed: bool = False
    # Explicit decomposition plan emitted by the router before its first tool
    # call (PLAN protocol). Empty when the task was handled conversationally.
    plan: str = ""


def _load_sdk():
    try:
        from claude_agent_sdk import ClaudeAgentOptions, query
    except ImportError as exc:  # pragma: no cover - env dependent
        raise RuntimeError(
            "DataFlow router requires claude-agent-sdk. Install it before running."
        ) from exc
    return ClaudeAgentOptions, query


def _allowed_tools(registry: StageRegistry) -> list[str]:
    return [f"mcp__dataflow__run_{spec.name}" for spec in registry.all()]


# The router is allowed to use Bash for simple tasks it can handle directly
# (e.g. "show first 5 rows", "deduplicate"). For complex work it should still
# route to the purpose-built stages.
_DISALLOWED_TOOLS = ["WebFetch", "WebSearch", "NotebookEdit"]


def _build_user_prompt(task: str, inputs: dict[str, Any]) -> str:
    import json

    schema_block = _build_schema_preview(inputs)
    prompt = (
        f"User task:\n{task}\n\n"
        f"Provided inputs (JSON):\n{json.dumps(inputs, ensure_ascii=False, default=str)}\n"
    )
    if schema_block:
        # Pre-inject the workspace file inventory + column schemas so the
        # router doesn't burn turns on ls/head exploration (measured: 95% of
        # tool calls in benchmark runs were exploratory Bash/Read).
        prompt += (
            f"\nWorkspace file schemas (pre-scanned — you may skip ls/head for these files):\n"
            f"{schema_block}\n"
        )
    prompt += "\nDecide which stages to run and call them. When done, summarize the result."
    return prompt


def _build_schema_preview(inputs: dict[str, Any], *, max_files: int = 8, max_cols: int = 12) -> str:
    """Deterministically build a compact file→columns preview for the prompt.

    Pure local I/O (no LLM): for each input path, emit one line with the file
    name, row count and first N column names. CSV/TSV read the header only;
    SQLite lists table names and per-table columns. Anything unreadable is
    skipped silently — the preview is an optimization, never a gate.
    """
    import sqlite3

    paths: list[str] = []
    for key in ("input_paths", "selected_input_paths", "artifact_paths"):
        paths.extend(str(p) for p in (inputs.get(key) or []))
    if not paths:
        return ""

    # Video frames (and audio) come as dozens of files; group them into one
    # line so they neither flood the inventory nor crowd real data files out
    # of the cap. Naming the frames explicitly matters for display-scoped
    # questions: the video's shown content is the authoritative row source.
    frame_paths = {p for p in paths if _Path(p).parent.name == "frames"}
    audio_paths = {
        p for p in paths
        if _Path(p).suffix.lower() in {".wav", ".mp3", ".m4a", ".mp4"}
    }
    lines: list[str] = []
    if frame_paths:
        lines.append(
            f"- video/frames [images] {len(frame_paths)} extracted frames of the "
            "task video — for questions about what the video 展示/显示/displays/"
            "shows or defines, these frames are the AUTHORITATIVE content: read "
            "them with the Read tool to enumerate displayed rows/definitions. "
            "Do not point run_extraction's datasource_specs at frames when you "
            "need the displayed TEXT — image-table extraction only finds "
            "structured tables, and the video's shown set is usually smaller "
            "than any database table"
        )
    if audio_paths:
        lines.append(
            f"- video [media] {len(audio_paths)} video/audio file(s) from the task"
        )

    shown_paths = [p for p in dict.fromkeys(paths) if p not in frame_paths and p not in audio_paths]
    for raw in shown_paths:
        if len(lines) >= max_files:
            lines.append(f"… ({len(paths) - max_files} more files)")
            break
        p = _Path(raw)
        suffix = p.suffix.lower()
        try:
            if suffix in {".csv", ".tsv"}:
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    header = fh.readline().strip()
                cols = [c.strip() for c in header.replace("\t", ",").split(",") if c.strip()]
                shown = ", ".join(cols[:max_cols]) + (" …" if len(cols) > max_cols else "")
                lines.append(f"- {p.name} [csv] columns: {shown}")
            elif suffix == ".sqlite" or suffix == ".db":
                with sqlite3.connect(f"file:{p}?mode=ro", uri=True) as conn:
                    tables = [
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        )
                    ]
                table_desc = "; ".join(tables[:max_files])
                lines.append(f"- {p.name} [sqlite] tables: {table_desc}")
            elif suffix in {".md", ".txt", ".markdown"}:
                lines.append(f"- {p.name} [doc] text document (read it if the task needs its definitions)")
            else:
                lines.append(f"- {p.name} [{suffix.lstrip('.') or 'file'}]")
        except Exception:
            # Preview must never break the run — fall back to a bare name.
            lines.append(f"- {p.name} [unscanned]")
    return "\n".join(lines)


async def run_router(
    task: str,
    inputs: dict[str, Any],
    registry: StageRegistry,
    context: dict[str, Any],
    *,
    model_name: str = "",
    permission_mode: str = "bypassPermissions",
    max_turns: int = 20,
    deep_thinking: bool = False,
    resume_session_id: str = "",
) -> dict[str, Any]:
    """Drive the router agent over one task. Returns a result dict.

    context is the run-scoped shared store; stage products and full results
    accumulate in it (context["results"][stage]).

    When deep_thinking is True, the router is forced to route to stages instead
    of handling simple tasks directly with Bash.
    """
    ClaudeAgentOptions, query = _load_sdk()

    # The web app normally points Claude SDK at the bundled localhost
    # Anthropic-to-OpenAI bridge. Start it lazily so users only need to launch
    # the backend and frontend, rather than managing a third process.
    try:
        from tableflow.core.openai_anthropic_proxy import ensure_local_proxy_running

        if ensure_local_proxy_running():
            logger.info("started local OpenAI-compatible Claude proxy")
    except Exception as exc:
        logger.warning("local Claude proxy startup failed: %s", exc)

    # Stash the caller's raw inputs so stage runners can fall back to them
    # (e.g. infer datasource_specs from input_paths) when the router's
    # inputs_json omits a path list it doesn't know how to build.
    context.setdefault("global_inputs", dict(inputs or {}))

    server = build_stage_server(registry, context)

    # In deep_thinking mode, disallow Bash/Read/Write/Edit so the router must
    # route to stages. In normal mode, allow them for simple direct handling.
    if deep_thinking:
        allowed = _allowed_tools(registry)
        disallowed = _DISALLOWED_TOOLS + ["Bash", "Read", "Write", "Edit"]
    else:
        allowed = _allowed_tools(registry) + ["Bash", "Read", "Write", "Edit"]
        disallowed = _DISALLOWED_TOOLS

    option_kwargs = {
        "system_prompt": build_router_system(registry, deep_thinking=deep_thinking),
        "model": model_name or get_model(),
        "mcp_servers": {"dataflow": server},
        "allowed_tools": allowed,
        "disallowed_tools": disallowed,
        "permission_mode": permission_mode,
        "max_turns": max_turns,
        # Pin the SDK subprocess cwd so router Bash/Write tool calls operate
        # inside the caller's work_dir rather than wherever the host process
        # was launched from.
        "cwd": str(context.get("work_dir") or "."),
        "env": claude_sdk_env(),
        "setting_sources": claude_setting_sources("ROUTER"),
    }
    settings_path = find_claude_settings_path("ROUTER")
    if settings_path:
        option_kwargs["settings"] = settings_path
    # Resume support: continuing the SAME session lets follow-up runs (e.g.
    # the answer-contract repair round) see the full prior conversation
    # instead of re-solving the task from scratch. Measured: a repair round
    # started as a fresh session costs ~92% of the main session's input
    # tokens because it re-explores everything; a resumed session pays only
    # the incremental turns.
    if resume_session_id:
        option_kwargs["resume"] = resume_session_id
    options = ClaudeAgentOptions(**option_kwargs)

    artifacts = RouterArtifacts()
    prompt = _build_user_prompt(task, inputs)

    # Live progress for the web timeline: the router's own direct actions
    # (Bash/Read/Write/Edit) and its PLAN block. Stage tool calls are NOT
    # forwarded here — each stage runner already emits its own lifecycle
    # events, and duplicating them would double every stage on the timeline.
    emit_router = _stage_emitter(context, "router")
    router_progress_state: dict[str, Any] = {"plan": ""}

    try:
        async for message in query(prompt=prompt, options=options):
            _capture(message, artifacts)
            _notify_router_progress(
                message, artifacts, emit_router, router_progress_state, context
            )
    except Exception as exc:  # pragma: no cover - runtime/SDK dependent
        captured_error = artifacts.final_text.strip()
        raw_error = str(exc)
        if not artifacts.error or artifacts.error == "Claude Code returned an error result: success":
            if captured_error.lower().startswith("api error:"):
                artifacts.error = captured_error
            elif raw_error != "Claude Code returned an error result: success":
                artifacts.error = raw_error
        logger.warning("router run failed: %s", artifacts.error)

    return {
        "task": task,
        "final_text": artifacts.final_text,
        "plan": artifacts.plan,
        "routing": (
            _routing_digest(context)
            if context.get("artifact_registry")
            else {}
        ),
        "stage_results": context.get("results", {}),
        "products": {
            k: context[k]
            for k in (
                "extracted_csv",
                "processed_folder",
                "visualization_chart",
                "visualization_spec",
                "visualization_source",
            )
            if k in context
        },
        "tool_calls": artifacts.tool_calls,
        "usage": artifacts.usage,
        "num_turns": artifacts.num_turns,
        "cost_usd": artifacts.cost_usd,
        "error": artifacts.error,
        "session_id": artifacts.session_id,
        "session_resumed": bool(resume_session_id),
    }


def _routing_digest(context: dict[str, Any]) -> dict[str, Any]:
    """Auditable record of every intermediate product with its verdict."""
    from .artifacts import routing_digest

    return routing_digest(context)


# Router direct-action tools worth showing on the timeline, mapped to a
# user-facing title, the input field that best describes the action, and the
# stable message key the web UI translates (see webapp/frontend/src/lib/i18n).
_ROUTER_TOOL_TITLES: dict[str, tuple[str, str, str]] = {
    "Bash": ("正在执行命令…", "command", "event.router.bash"),
    "Read": ("正在读取文件…", "file_path", "event.router.read"),
    "Write": ("正在写入文件…", "file_path", "event.router.write"),
    "Edit": ("正在编辑文件…", "file_path", "event.router.edit"),
}


def _parse_plan_steps(plan_text: str) -> list[dict[str, str]]:
    """Parse the router's PLAN block into structured steps for the PlanCard.

    The PLAN protocol (see prompts.py) emits lines of the form
    ``- subtask: <sentence> → <executor>`` and ``- deliver: <sentence>``.
    Parsing is forgiving: any dash line becomes a step, the arrow-suffix (if
    present) becomes the executor, and unknown shapes degrade to plain titles.
    """
    steps: list[dict[str, str]] = []
    for raw_line in (plan_text or "").splitlines():
        line = raw_line.strip()
        # The captured plan text may glue the protocol marker to the first
        # step ("PLAN:- subtask: …"), because the capture strips the text
        # after the marker. Drop the marker so that step is not lost.
        for marker in ("REVISED PLAN:", "PLAN:"):
            if line.upper().startswith(marker):
                line = line[len(marker):].strip()
                break
        if not line.startswith("-"):
            continue
        body = line.lstrip("-").strip()
        if not body:
            continue
        title, _, executor = body.rpartition("→")
        if not title:
            title, _, executor = body.rpartition("->")
        if not title:
            title, executor = body, ""
        title = title.strip()
        kind = "subtask"
        for prefix in ("subtask:", "deliver:"):
            if title.lower().startswith(prefix):
                kind = prefix.rstrip(":")
                title = title[len(prefix):].strip()
                break
        if not title:
            continue
        steps.append({
            "id": f"step-{len(steps) + 1}",
            "title": title[:200],
            "executor": executor.strip()[:60],
            "kind": kind,
        })
    return steps


def _notify_router_progress(
    message: Any,
    artifacts: RouterArtifacts,
    emit: Any,
    state: dict[str, Any],
    context: dict[str, Any],
) -> None:
    """Forward router-level activity to the web timeline (best-effort).

    Two signals per streamed SDK message:
    1. The PLAN block (first appearance or a REVISED PLAN) becomes a ``plan``
       event with parsed steps — the PlanCard's data source.
    2. Direct-action tool_use blocks (Bash/Read/Write/Edit) become router
       stage_events, so "the router handled it directly" is no longer a
       silent gap on the timeline. Stage tools are excluded (their runners
       emit richer lifecycle events themselves).
    """
    if artifacts.plan and artifacts.plan != state.get("plan"):
        revised = bool(state.get("plan"))
        state["plan"] = artifacts.plan
        callback = context.get("progress_callback")
        if callable(callback):
            try:
                callback({
                    "type": "plan",
                    "plan_text": artifacts.plan,
                    "steps": _parse_plan_steps(artifacts.plan),
                    "revised": revised,
                    "ts": int(time.time() * 1000),
                })
            except Exception:  # pragma: no cover - UI must never break a run
                logger.debug("plan progress callback failed", exc_info=True)

    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return
    for block in content:
        name = getattr(block, "name", None)
        if name not in _ROUTER_TOOL_TITLES:
            continue
        title, arg_key, message_key = _ROUTER_TOOL_TITLES[name]
        block_input = getattr(block, "input", None)
        raw = ""
        if isinstance(block_input, dict):
            raw = str(block_input.get(arg_key) or "")
        if name != "Bash" and raw:
            raw = _Path(raw).name
        emit("progress", "running", title,
             detail=raw[:160] or None, message_key=message_key)


def _capture(message: Any, artifacts: RouterArtifacts) -> None:
    """Pull text, tool calls, and usage out of a streamed SDK message."""
    result_error = sdk_result_error(message)
    if result_error:
        artifacts.error = result_error

    content = getattr(message, "content", None)
    if isinstance(content, list):
        for block in content:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text.strip():
                artifacts.final_text = text
                # Capture the first PLAN block the router emits; later
                # "REVISED PLAN:" blocks overwrite it so the result always
                # reflects the plan actually followed.
                if "PLAN:" in text:
                    plan_part = text.split("PLAN:", 1)[1]
                    artifacts.plan = "PLAN:" + plan_part.strip()[:2000]
            name = getattr(block, "name", None)
            if name:
                artifacts.tool_calls.append(
                    {"name": name, "input": getattr(block, "input", None)}
                )

    usage = getattr(message, "usage", None)
    if isinstance(usage, dict) and usage:
        artifacts.usage = usage
    # ResultMessage carries the CLI session id; persist it so callers can
    # resume this conversation (repair rounds, follow-up questions).
    session_id = getattr(message, "session_id", None)
    if isinstance(session_id, str) and session_id:
        artifacts.session_id = session_id
    for attr in ("total_cost_usd", "num_turns"):
        value = getattr(message, attr, None)
        if value is not None:
            if attr == "total_cost_usd":
                artifacts.cost_usd = float(value)
            else:
                artifacts.num_turns = int(value)
