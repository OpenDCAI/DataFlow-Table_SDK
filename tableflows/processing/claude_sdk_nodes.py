from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Iterable

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from tableagent.llm.text import extract_token_usage_from_response
from tableagent.logger import get_logger
from tableflows.processing.agent_runtime_contract import runtime_context_for_node

logger = get_logger(__name__)


SAFE_NODE_SYSTEM_APPEND = """You are replacing one DataFlow-Table processing workflow node through an optional Claude Agent SDK adapter.

Keep the legacy node contract exactly.

Rules:
- Do not read eval.py, hidden answers, golden files, or unrelated repository files.
- Use only the provided task, metadata, raw inputs explicitly supplied for this run, and observable error feedback.
- Prefer deterministic pandas/openpyxl/Python code.
- Preserve required output file names, rows, columns, column order, sorting, and data types.
- Treat `--input` as the actual ordered file-path list passed by the runner.
- If tools are disabled, do not emit tool calls or shell commands.
"""

MINIMAL_SAFE_NODE_SYSTEM_APPEND = """You are the Claude Agent SDK replacement for one DataFlow-Table workflow node.

Keep the legacy node contract exactly.

Rules:
- Do not read eval.py, hidden answers, golden files, or unrelated repository files.
- Use only the provided task, metadata, raw inputs explicitly supplied for this run, and observable error feedback.
- Prefer deterministic pandas/openpyxl/Python code.
- Preserve required output file names, rows, columns, column order, sorting, and data types.
- Treat `--input` as the actual ordered file-path list passed by the runner.
- If tools are disabled, do not emit tool calls or shell commands.
"""


GENERATOR_FINAL_CONTRACT = """Node: generator.

Final answer contract:
- Return exactly one complete Python script inside a fenced ```python code block.
- The script must define main() and use argparse with required --input and --output_path_dir arguments.
- Read only the provided --input files and write the final output file(s) under --output_path_dir.
- Treat `--input` as the ordered file-path list provided by the runner, not as a directory path.
- Produce the output requested by the task.
- Do not include any prose outside the single code block.
"""


DEBUGGER_FINAL_CONTRACT = """Node: debugger.

Final answer contract:
- Return a JSON object with exactly two top-level keys: "code" and "reason".
- "code" must be the complete corrected Python script.
- The script must define main() and use argparse with required --input and --output_path_dir arguments.
- Read only the provided --input files and write the final output file(s) under --output_path_dir.
- "reason" should briefly describe the bug fixed.
- Do not include Markdown fences or prose outside the JSON object.
"""

MINIMAL_GENERATOR_FINAL_CONTRACT = """Node: generator.

Final answer contract:
- Return exactly one complete Python script inside a fenced ```python code block.
- The script must define main() and use argparse with required --input and --output_path_dir arguments.
- Read only the provided --input files and write the final output file(s) under --output_path_dir.
- Treat `--input` as the ordered file-path list provided by the runner, not as a
  directory path.
- Produce the exact required output schema, column order, sorting, and file name from the task.
- Do not include any prose outside the single code block.
"""

MINIMAL_DEBUGGER_FINAL_CONTRACT = """Node: debugger.

Final answer contract:
- Return a JSON object with exactly two top-level keys: "code" and "reason".
- "code" must be the complete corrected Python script.
- The script must define main() and use argparse with required --input and --output_path_dir arguments.
- Read only the provided --input files and write the final output file(s) under --output_path_dir.
- "reason" should briefly describe the bug fixed.
- Do not include Markdown fences or prose outside the JSON object.
"""


def claude_sdk_node_enabled(node_name: str) -> bool:
    raw = os.getenv("DF_PROCESSING_CLAUDE_SDK_NODES", "").strip()
    if not raw:
        return False
    requested = {item.strip().lower() for item in raw.split(",") if item.strip()}
    if not requested:
        return False
    node = node_name.lower()
    return "*" in requested or "all" in requested or node in requested


def strict_claude_sdk_nodes_enabled() -> bool:
    raw = os.getenv("DF_PROCESSING_STRICT_CLAUDE_SDK_NODES", "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def resolve_node_backend(state: Any) -> str:
    """Resolve adapter backend.

    `sdk` is the true claude_agent_sdk path. `openai_compatible` uses the same
    node prompt/contract through the configured chat endpoint, which lets the
    cached Spark proxy validate changes cheaply before paid DeepSeek acceptance.
    """

    configured = os.getenv("DF_PROCESSING_CLAUDE_SDK_NODE_BACKEND", "auto").strip().lower()
    if configured in {"sdk", "claude_sdk", "claude"}:
        return "sdk"
    if configured in {"openai", "openai_compatible", "spark", "spark_proxy"}:
        return "openai_compatible"
    request = state.get("request", {}) if hasattr(state, "get") else {}
    model = request.get("model", "") if isinstance(request, dict) else getattr(request, "model", "")
    api_url = (
        request.get("chat_api_url", "")
        if isinstance(request, dict)
        else getattr(request, "chat_api_url", "")
    )
    if model == "spark-proxy" or "127.0.0.1" in api_url or "localhost" in api_url:
        return "openai_compatible"
    return "sdk"


def _is_sensitive_key(key: Any) -> bool:
    key_lower = str(key).lower().replace("-", "_")
    sensitive_exact = {
        "key",
        "api_key",
        "apikey",
        "openai_api_key",
        "anthropic_api_key",
        "df_api_key",
        "qdf_api_key",
        "authorization",
        "auth_token",
        "access_token",
        "refresh_token",
        "bearer_token",
        "password",
    }
    return (
        key_lower in sensitive_exact
        or key_lower.endswith("_api_key")
        or "secret" in key_lower
        or "password" in key_lower
    )


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            if _is_sensitive_key(key):
                redacted[key] = "<redacted>"
            else:
                redacted[key] = _redact(item)
        return redacted
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str) and "sk-" in value:
        return "<redacted>"
    return value


def _serialize_message(message: Any) -> Any:
    if is_dataclass(message):
        return _redact(asdict(message))
    if hasattr(message, "__dict__"):
        return _redact(dict(message.__dict__))
    return repr(message)


def _safe_settings_path() -> str | None:
    settings_path = Path.home() / ".claude" / "settings.json"
    return str(settings_path) if settings_path.exists() else None


def _message_role(message: Any) -> str:
    if isinstance(message, SystemMessage):
        return "system"
    if isinstance(message, HumanMessage):
        return "user"
    if isinstance(message, AIMessage):
        return "assistant"
    return getattr(message, "type", "user")


def _message_content(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    return json.dumps(_redact(content), ensure_ascii=False, default=str)


def _sdk_use_minimal_messages(node_name: str) -> bool:
    if node_name not in {"generator", "debugger"}:
        return False
    return _truthy_env("DF_PROCESSING_CLAUDE_SDK_MINIMAL_MESSAGES", "0")


def _should_use_minimal_messages(
    *,
    node_name: str,
    state: Any,
    pre_tool_results: dict[str, Any],
) -> bool:
    del state, pre_tool_results
    return _sdk_use_minimal_messages(node_name)


def _minimal_node_contract(node_name: str, node_contract: str, use_minimal: bool) -> str:
    if not use_minimal:
        return node_contract
    if node_name == "generator":
        return MINIMAL_GENERATOR_FINAL_CONTRACT
    if node_name == "debugger":
        return MINIMAL_DEBUGGER_FINAL_CONTRACT
    return node_contract


def _json_compact(value: Any, limit: int = 4000) -> str:
    text = json.dumps(_redact(value), ensure_ascii=False, default=str, indent=2)
    return text if len(text) <= limit else text[:limit].rstrip() + "\n... [truncated]"


def _compact_operator_text(value: Any) -> str:
    if not isinstance(value, list):
        return ""
    snippets = []
    for item in value[:2]:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            snippets.append(
                {
                    "task_type": item[0],
                    "snippet": str(item[1])[:600],
                }
            )
        else:
            snippets.append(str(item)[:600])
    return _json_compact(snippets, limit=1600)


def _extract_numbered_rule_lines(objective: str, max_rules: int = 24) -> list[str]:
    text = str(objective or "").strip()
    if not text:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    numbered: list[str] = []
    for line in lines:
        lower = line.lower()
        if lower.startswith("rule ") or re.match(r"^\d+\.\s*", line):
            numbered.append(line)
        if len(numbered) >= max_rules:
            break
    return numbered


def _truncate_text_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n... [truncated]"


def _compact_profile_for_sdk_messages(state: Any) -> dict[str, Any]:
    profiles = state.get("data_profiling", {}) or {}
    raw_paths = state.get("raw_table_paths", []) or []
    if not isinstance(profiles, dict):
        return {}

    compact: dict[str, Any] = {}
    for idx, raw_path in enumerate(raw_paths[:12], start=1):
        path = Path(str(raw_path))
        profile = (
            profiles.get(path.name)
            or profiles.get(path.stem)
            or profiles.get(str(path.name))
            or profiles.get(str(path))
        )
        if not isinstance(profile, dict):
            continue
        columns_obj = profile.get("columns", {})
        ordered_columns: list[str] = []
        sparse_columns: dict[str, int] = {}
        column_value_hints: dict[str, Any] = {}
        if isinstance(columns_obj, dict):
            for column_name, column_meta in list(columns_obj.items())[:120]:
                ordered_columns.append(str(column_name))
                if isinstance(column_meta, dict):
                    null_count = column_meta.get("null_count")
                    if isinstance(null_count, int) and null_count > 0:
                        sparse_columns[str(column_name)] = null_count
                    top_values = column_meta.get("top_values")
                    example_values = column_meta.get("example_values")
                    if isinstance(top_values, dict) and top_values:
                        column_value_hints[str(column_name)] = {
                            "top_values": dict(list(top_values.items())[:5])
                        }
                    elif isinstance(example_values, list) and example_values:
                        column_value_hints[str(column_name)] = {
                            "example_values": example_values[:5]
                        }
        elif isinstance(columns_obj, list):
            ordered_columns = [str(column_name) for column_name in columns_obj[:120]]
        compact[path.name] = {
            "input_index": idx,
            "filename": path.name,
            "num_rows": profile.get("num_rows"),
            "num_columns": profile.get("num_columns"),
            "columns_in_order": ordered_columns,
            "columns_with_nulls": sparse_columns,
            "sample_rows": list(profile.get("sample_rows", [])[:3]),
            "column_value_hints": column_value_hints,
        }
    return compact


def _build_minimal_sdk_messages(
    *,
    node_name: str,
    state: Any,
    pre_tool_results: dict[str, Any],
) -> list[Any]:
    if node_name not in {"generator", "debugger"}:
        return []

    task_name = str(state.get("task_name", "") or "").strip()
    objective = str(state.get("task_objective", "") or "").strip()
    user_query = pre_tool_results.get("user_query", {}) or {}
    task_meta = pre_tool_results.get("task_meta", {}) or {}
    user_input = pre_tool_results.get("user_input", []) or []
    operators = pre_tool_results.get("retrieved_operators", []) or []
    evaluation_feedbacks = state.get("evaluation_feedbacks", []) or []
    error_logs = state.get("error_logs", []) or []
    debug_reasons = state.get("debug_reasons", []) or []
    compact_profile = _compact_profile_for_sdk_messages(state)

    full_objective = objective
    if not full_objective and isinstance(user_input, list) and user_input:
        full_objective = str(user_input[0]).strip()
    numbered_rules = _extract_numbered_rule_lines(full_objective)
    rule_count = len(numbered_rules)
    highest_rule_num = 0
    for rule_line in numbered_rules:
        match = re.search(r"\bRule\s*(\d+)\b", rule_line, flags=re.IGNORECASE)
        if match:
            highest_rule_num = max(highest_rule_num, int(match.group(1)))
    objective_len = len(full_objective)
    long_rule_task = rule_count >= 8 or objective_len >= 3500

    compact_query = {}
    if isinstance(user_query, dict):
        compact_query = {
            key: value
            for key, value in user_query.items()
            if key not in {"user_request", "task_objective", "raw_request", "request"}
        }
    compact_meta = task_meta if isinstance(task_meta, dict) else {}
    error_rules = []
    if isinstance(compact_meta.get("error_rules"), list):
        error_rules = compact_meta.get("error_rules", []) or []

    if node_name == "generator":
        opening = "Write one complete Python script for this table-processing task."
    else:
        opening = (
            "Repair the current Python script for this table-processing task. "
            "Assume the latest score/error means the code is still wrong."
        )

    payload_parts = [
        f"Task: {task_name}" if task_name else "",
        opening,
        (
            "The full task objective below is authoritative. If any abbreviated or "
            "truncated request text appears elsewhere in metadata, ignore the "
            "abbreviated copy and follow the full objective below."
        ),
        "Task objective:",
        _truncate_text_tail(full_objective, 14000),
        "",
        "Input metadata:",
        _json_compact(compact_meta, limit=2200 if long_rule_task else 3200),
    ]
    if compact_profile:
        payload_parts.extend(
            [
                "",
                "Deterministic input profile (authoritative for file order, columns, null patterns, and sample values):",
                _json_compact(compact_profile, limit=3600 if long_rule_task else 6000),
            ]
        )
    if numbered_rules:
        payload_parts.extend(
            [
                "",
                "Numbered rule checklist (execute every rule; the final output must reflect the last rule):",
                "\n".join(numbered_rules),
            ]
        )
    if highest_rule_num:
        payload_parts.extend(
            [
                "",
                (
                    f"Highest numbered rule: Rule {highest_rule_num}. "
                    "Do not stop at an earlier intermediate rule or write an output "
                    "variable/table whose name still indicates an earlier rule result."
                ),
            ]
        )
    if error_rules:
        payload_parts.extend(
            [
                "",
                "Public error rules to satisfy (answer-free, contract-derived):",
                _json_compact(error_rules, limit=2400 if long_rule_task else 3600),
            ]
        )
    if node_name == "debugger":
        if evaluation_feedbacks:
            payload_parts.extend(
                [
                    "",
                    "Latest evaluation feedback:",
                    _json_compact(evaluation_feedbacks[-1], limit=5200),
                ]
            )
        if debug_reasons:
            payload_parts.extend(
                [
                    "",
                    "Previous debugger reasons to avoid repeating:",
                    _json_compact(debug_reasons[-3:], limit=1200),
                ]
            )
        if error_logs:
            payload_parts.extend(
                [
                    "",
                    "Recent execution error logs:",
                    _truncate_text_tail("\n".join(str(item) for item in error_logs[-4:]), 2400),
                ]
            )
    if compact_query and not long_rule_task:
        payload_parts.extend(["", "Parsed user query (non-authoritative helper fields only):", _json_compact(compact_query, limit=1000)])
    include_operator_examples = not long_rule_task and _truthy_env(
        "DF_PROCESSING_CLAUDE_SDK_INCLUDE_OPERATOR_EXAMPLES",
        "0",
    )
    operator_text = _compact_operator_text(operators) if include_operator_examples else ""
    if operator_text:
        payload_parts.extend(["", "Relevant operator examples:", operator_text])

    return [
        SystemMessage(
            content=(
                "You are the Claude Agent SDK replacement for the DataFlow-Table "
                f"{node_name} node. "
                + (
                    "Produce the final processing script quickly and accurately "
                    if node_name == "generator"
                    else "Repair the current processing script accurately "
                )
                + "using only the provided task summary, compact input metadata, "
                "public error rules, and optional operator examples."
            )
        ),
        HumanMessage(content="\n".join(part for part in payload_parts if part)),
    ]


def _truncate_middle(text: str, head: int, tail: int) -> str:
    if len(text) <= head + tail + 32:
        return text
    return (
        text[:head].rstrip()
        + "\n\n[... truncated by Claude SDK adapter for brevity ...]\n\n"
        + text[-tail:].lstrip()
    )


def _condense_message_content(node_contract: str, role: str, content: str) -> str:
    if "Node: generator." not in node_contract and "Node: debugger." not in node_contract:
        return content
    if not _truthy_env("DF_PROCESSING_CLAUDE_SDK_CONDENSE_MESSAGES", "0"):
        return content

    if (
        role == "user"
        and (
            (_sdk_use_minimal_messages("generator") and "Node: generator." in node_contract)
            or (_sdk_use_minimal_messages("debugger") and "Node: debugger." in node_contract)
        )
        and "Task objective:" in content
    ):
        return content

    condensed = content
    if role == "system":
        condensed = _truncate_middle(condensed, 3500, 1200)
    elif role == "user":
        condensed = _truncate_middle(condensed, 2800, 1000)
    else:
        condensed = _truncate_middle(condensed, 2200, 800)
    return condensed


def _format_messages_for_sdk(
    messages: Iterable[Any],
    node_contract: str,
    tools_enabled: bool | None = None,
) -> tuple[str, str]:
    use_minimal_contract = node_contract in {
        MINIMAL_GENERATOR_FINAL_CONTRACT,
        MINIMAL_DEBUGGER_FINAL_CONTRACT,
    }
    system_parts = [
        (
            MINIMAL_SAFE_NODE_SYSTEM_APPEND.strip()
            if use_minimal_contract
            else SAFE_NODE_SYSTEM_APPEND.strip()
        )
    ]
    if tools_enabled is None:
        tools_enabled = _sdk_node_tools_enabled()
    if not tools_enabled:
        system_parts.append(
            "Claude Code tools are disabled for this node run. Answer directly with the "
            "node's final contract; do not ask to inspect files or run shell commands. "
            "Do not emit DSML, XML, JSON, or Markdown tool calls such as read/write/bash; "
            "the workflow cannot execute them in this mode."
        )
    prompt_parts = []
    for message in messages:
        role = _message_role(message)
        content = _condense_message_content(
            node_contract,
            role,
            _message_content(message),
        )
        if role == "system":
            system_parts.append(content)
        else:
            prompt_parts.append(f"[{role.upper()}]\n{content}")
    prompt_parts.append(node_contract)
    runtime_override = _node_runtime_contract_override(node_contract)
    if runtime_override:
        prompt_parts.append(runtime_override)
    return "\n\n".join(system_parts), "\n\n".join(prompt_parts)


def _truthy_env(name: str, default: str = "0") -> bool:
    raw = os.getenv(name, default).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _node_runtime_contract_override(node_contract: str) -> str:
    if "Node: generator." in node_contract and not _truthy_env(
        "DF_PROCESSING_CLAUDE_SDK_GENERATOR_INTERNAL_EXECUTE",
        "1",
    ):
        return (
            "Runtime override for this run:\n"
            "- The unchanged LangGraph workflow will execute your script and pass "
            "low-score/runtime feedback to the debugger node.\n"
            "- Do not spend turns writing and running a candidate script inside "
            "Claude Code for this generator node. Inspect only small samples when "
            "needed, then return the final complete Python script promptly.\n"
            "- Still satisfy the exact generator final answer contract: one fenced "
            "```python code block and no prose outside it."
        )
    if "Node: debugger." in node_contract and not _truthy_env(
        "DF_PROCESSING_CLAUDE_SDK_DEBUGGER_INTERNAL_EXECUTE",
        "1",
    ):
        return (
            "Runtime override for this run:\n"
            "- The unchanged LangGraph workflow will execute the corrected script "
            "after this node. Do not spend turns running the correction inside "
            "Claude Code unless a very small local inspection is essential.\n"
            "- Return the corrected complete script in the required JSON object "
            "promptly."
        )
    return ""


def _sdk_node_tools_enabled() -> bool:
    raw = os.getenv("DF_PROCESSING_CLAUDE_SDK_NODE_ENABLE_TOOLS", "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _sdk_node_tool_names() -> list[str]:
    if not _sdk_node_tools_enabled():
        return []
    raw = os.getenv("DF_PROCESSING_CLAUDE_SDK_NODE_TOOLS", "").strip()
    if raw:
        return [item.strip() for item in raw.split(",") if item.strip()]
    return ["Bash", "Read", "Write", "Edit", "MultiEdit"]


def _sdk_effective_tool_names(state: Any, node_name: str) -> list[str]:
    configured = _sdk_node_tool_names()
    if configured:
        return _limit_sdk_tools_for_state(configured, state)
    if _sdk_is_long_rule_task(state):
        default_tools = ["Bash", "Write", "Edit", "MultiEdit"]
        if node_name == "debugger":
            return default_tools
        return default_tools
    return []


def _limit_sdk_tools_for_state(tool_names: list[str], state: Any) -> list[str]:
    if not _truthy_env("DF_PROCESSING_CLAUDE_SDK_AVOID_FULL_FILE_READ", "1"):
        return tool_names
    raw_paths = [Path(str(path)) for path in state.get("raw_table_paths", []) or []]
    has_tabular_inputs = any(path.suffix.lower() in {".csv", ".tsv", ".xlsx", ".xls"} for path in raw_paths)
    if not has_tabular_inputs:
        return tool_names
    # The Claude Read tool returns whole files. On table benchmarks that can
    # flood the context with hundreds of rows and make OpenAI-compatible models
    # drift into malformed tool-call text. Use Bash/Python sampling instead.
    return [name for name in tool_names if name != "Read"]


def _normalize_sdk_final_text(node_name: str, text: str) -> str:
    if not isinstance(text, str):
        text = str(text)
    cleaned = text.strip()
    if not cleaned:
        return ""
    cleaned = cleaned.lstrip("\ufeff")
    cleaned = cleaned.replace("\r\n", "\n")
    cleaned = re.sub(r"\\(```+)", r"\1", cleaned)

    # Some Claude-compatible models serialize final text with a content-block
    # index marker. Remove it before the unchanged workflow parser sees it.
    cleaned = re.sub(r"^\s*\[\d+\]\s*", "", cleaned, count=1)

    if node_name == "generator":
        recovered_script = _script_from_serialized_tool_text(cleaned) or _script_from_mixed_text(cleaned)
        if recovered_script and _is_complete_processing_script(recovered_script):
            return f"```python\n{recovered_script.strip()}\n```"
        # Keep valid fenced code as-is. If the SDK returns a complete bare
        # script, wrap it so the legacy parser path remains unchanged.
        if cleaned.startswith("```") or "```python" in cleaned:
            return cleaned
        if _looks_like_plain_processing_script(cleaned):
            return f"```python\n{cleaned}\n```"
    elif node_name == "debugger":
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json|python)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned).strip()
            cleaned = re.sub(r"^\s*\[\d+\]\s*", "", cleaned, count=1)
        recovered_script = (
            _script_from_debugger_json_text(cleaned)
            or _script_from_serialized_tool_text(cleaned)
            or _script_from_mixed_text(cleaned)
        )
        if recovered_script and _is_complete_processing_script(recovered_script):
            cleaned = recovered_script
        elif cleaned.startswith("{"):
            return cleaned
        if _looks_like_plain_processing_script(cleaned):
            return json.dumps(
                {
                    "code": cleaned,
                    "reason": "Claude SDK debugger returned a complete script instead of JSON.",
                },
                ensure_ascii=False,
            )
    return cleaned


def _first_fenced_code(text: str) -> str:
    match = re.search(r"```(?:python|py)?\s*\n?(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
    if match:
        return match.group(1).strip()
    return text.strip()


def _all_fenced_code_blocks(text: str) -> list[str]:
    return [
        match.group(1).strip()
        for match in re.finditer(r"```(?:python|py)?\s*\n?(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
    ]


def _iter_json_objects(text: str) -> Iterable[dict[str, Any]]:
    decoder = json.JSONDecoder()
    index = 0
    while index < len(text):
        start = text.find("{", index)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text[start:])
        except Exception:
            index = start + 1
            continue
        if isinstance(obj, dict):
            yield obj
        index = start + max(end, 1)


def _script_from_serialized_tool_text(text: str) -> str:
    candidates: list[str] = []
    for obj in _iter_json_objects(text):
        if obj.get("type") == "tool_use" and str(obj.get("name", "")).lower() == "write":
            tool_input = obj.get("input")
            if isinstance(tool_input, dict):
                content = tool_input.get("content")
                if isinstance(content, str):
                    candidates.append(content)
        if obj.get("type") == "tool_use" and str(obj.get("name", "")).lower() in {"edit", "multiedit"}:
            tool_input = obj.get("input")
            if isinstance(tool_input, dict):
                new_string = tool_input.get("new_string")
                if isinstance(new_string, str):
                    candidates.append(new_string)
    for candidate in reversed(candidates):
        if _is_complete_processing_script(candidate):
            return _first_fenced_code(candidate)
    return ""


def _serialized_bash_tool_call(text: str) -> dict[str, str]:
    for obj in _iter_json_objects(text):
        obj_type = str(obj.get("type", "")).lower()
        if obj_type == "bash":
            command = obj.get("command")
            if isinstance(command, str) and command.strip():
                return {
                    "command": command.strip(),
                    "description": str(obj.get("description", "")).strip(),
                }
        if obj_type == "tool_use" and str(obj.get("name", "")).lower() == "bash":
            tool_input = obj.get("input")
            if isinstance(tool_input, dict):
                command = tool_input.get("command")
                if isinstance(command, str) and command.strip():
                    return {
                        "command": command.strip(),
                        "description": str(tool_input.get("description", "")).strip(),
                    }
    xmlish = re.search(
        r"<tool_call\s+name=\"Bash\">\s*<command>(.*?)</command>\s*(?:<description>(.*?)</description>)?\s*</tool_call>",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if xmlish:
        command = html.unescape(xmlish.group(1)).strip()
        description = html.unescape((xmlish.group(2) or "")).strip()
        if command:
            return {
                "command": command,
                "description": description,
            }
    tool_use_match = re.search(
        r"<tool_use\b[^>]*name=\"Bash\"[^>]*input=\"(.*?)\"[^>]*>",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if tool_use_match:
        raw_input = html.unescape(tool_use_match.group(1)).strip()
        parsed_input: dict[str, Any] | None = None
        for candidate in (raw_input, raw_input.replace("\\\"", "\"")):
            try:
                maybe = json.loads(candidate)
            except Exception:
                continue
            if isinstance(maybe, dict):
                parsed_input = maybe
                break
        if parsed_input:
            command = parsed_input.get("command")
            if isinstance(command, str) and command.strip():
                return {
                    "command": command.strip(),
                    "description": str(parsed_input.get("description", "")).strip(),
                }
    return {}


def _run_serialized_bash_tool_call(text: str, cwd: Path, timeout_sec: int = 25) -> dict[str, Any]:
    tool_call = _serialized_bash_tool_call(text)
    if not tool_call:
        return {}
    command = tool_call["command"]
    try:
        completed = subprocess.run(
            command,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=max(1, timeout_sec),
        )
    except Exception as exc:
        return {
            "ok": False,
            "command": command,
            "description": tool_call.get("description", ""),
            "error": repr(exc),
        }
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    output = stdout
    if stderr:
        output = f"{output}\n[stderr]\n{stderr}".strip()
    return {
        "ok": completed.returncode == 0,
        "command": command,
        "description": tool_call.get("description", ""),
        "returncode": completed.returncode,
        "output": output[:12000],
    }


def _tool_result_retry_prompt(
    node_name: str,
    prompt: str,
    node_contract: str,
    tool_result: dict[str, Any],
) -> str:
    tool_summary = json.dumps(tool_result, ensure_ascii=False, indent=2)
    return (
        f"{prompt}\n\n"
        "You previously attempted to use the Bash tool. The tool was executed locally and its result is below.\n\n"
        f"{tool_summary}\n\n"
        "Continue from this tool result and return the final node output directly now. "
        "Do not emit tool_use, tool_calls, shell commands, or pseudo-tool syntax. "
        f"{node_contract}"
    )


def _script_from_mixed_text(text: str) -> str:
    for candidate in reversed(_all_fenced_code_blocks(text)):
        if _is_complete_processing_script(candidate):
            return candidate
    if _is_complete_processing_script(text):
        return _first_fenced_code(text)
    return ""


def _script_from_debugger_json_text(text: str) -> str:
    candidates: list[str] = []
    for obj in _iter_json_objects(text):
        code = obj.get("code")
        if isinstance(code, str):
            candidates.append(code)
        result = obj.get("result")
        if isinstance(result, dict):
            code = result.get("code")
            if isinstance(code, str):
                candidates.append(code)
    for candidate in reversed(candidates):
        if _is_complete_processing_script(candidate):
            return _first_fenced_code(candidate)
    return ""


def _looks_like_plain_processing_script(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith("{") or stripped.startswith("["):
        return False
    lowered = stripped.lower()
    return (
        _is_complete_processing_script(stripped)
        and "\"type\": \"tool_use\"" not in lowered
        and "'type': 'tool_use'" not in lowered
        and "\n[user]" not in lowered
        and "<锝" not in lowered
    )


def _is_complete_processing_script(text: str) -> bool:
    if not isinstance(text, str):
        return False
    code = _first_fenced_code(text)
    if not code:
        return False
    lowered = code.lower()
    if not (
        "if __name__" in code
        and "argparse" in lowered
        and "--input" in code
        and "--output_path_dir" in code
    ):
        return False
    try:
        compile(code, "<sdk_processing_script>", "exec")
    except SyntaxError:
        return False
    return True


def _debugger_json_code(text: str) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        payload = json.loads(cleaned)
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    code = payload.get("code")
    return code if isinstance(code, str) else ""


def _augment_messages_for_openai(messages: list[Any], node_contract: str) -> list[Any]:
    augmented = []
    saw_system = False
    use_minimal_contract = node_contract in {
        MINIMAL_GENERATOR_FINAL_CONTRACT,
        MINIMAL_DEBUGGER_FINAL_CONTRACT,
    }
    system_append = (
        MINIMAL_SAFE_NODE_SYSTEM_APPEND.strip()
        if use_minimal_contract
        else SAFE_NODE_SYSTEM_APPEND.strip()
    )
    for message in messages:
        if isinstance(message, SystemMessage):
            saw_system = True
            content = _condense_message_content(node_contract, "system", str(message.content))
            augmented.append(
                SystemMessage(content=f"{system_append}\n\n{content}")
            )
        elif isinstance(message, HumanMessage):
            content = _condense_message_content(node_contract, "user", str(message.content))
            augmented.append(HumanMessage(content=f"{content}\n\n{node_contract}"))
        else:
            content = _condense_message_content(node_contract, _message_role(message), _message_content(message))
            augmented.append(type(message)(content=content) if hasattr(message, "content") else message)
    if not saw_system:
        augmented.insert(0, SystemMessage(content=system_append))
    return augmented


def _node_contract(node_name: str) -> str:
    if node_name == "generator":
        return GENERATOR_FINAL_CONTRACT
    if node_name == "debugger":
        return DEBUGGER_FINAL_CONTRACT
    return "Keep the legacy node output contract exactly."


def _node_run_dir(state: Any, node_name: str) -> Path:
    res_path = Path(state.get("res_path", "."))
    if node_name == "debugger":
        attempt = int(state.get("debug_attempts", 0) or 0) + 1
    else:
        attempt = int(state.get("attempts", 0) or 0) + 1
    run_dir = res_path / "claude_sdk_nodes" / f"{node_name}_{attempt:02d}"
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def _is_forbidden_agent_path(path: Path) -> bool:
    lowered_parts = {part.lower() for part in path.parts}
    forbidden_parts = {
        "gold",
        "golds",
        "answer",
        "answers",
        "ground_truth",
        "groundtruth",
        "expected",
        "hidden",
    }
    forbidden_names = {
        "eval.py",
        "score.py",
        "gt.csv",
        "gt.xlsx",
        "gt.xlsm",
        "answer.csv",
        "answer.xlsx",
        "expected.csv",
        "expected.xlsx",
    }
    return bool(lowered_parts & forbidden_parts) or path.name.lower() in forbidden_names


def _prepare_sdk_workspace_inputs(run_dir: Path, state: Any) -> list[dict[str, Any]]:
    """Expose task inputs inside the SDK workspace without changing raw files."""

    max_bytes = int(
        float(os.getenv("DF_PROCESSING_CLAUDE_SDK_COPY_INPUT_MAX_MB", "25")) * 1024 * 1024
    )
    aliases: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for index, raw_path in enumerate(state.get("raw_table_paths", []) or [], start=1):
        try:
            src = Path(raw_path).resolve()
        except Exception:
            aliases.append({"index": index, "source_path": str(raw_path), "error": "invalid path"})
            continue
        if not src.is_file():
            aliases.append({"index": index, "source_path": str(src), "error": "missing file"})
            continue
        if _is_forbidden_agent_path(src):
            aliases.append(
                {
                    "index": index,
                    "source_path": str(src),
                    "copied": False,
                    "error": "forbidden path blocked by P0 guard",
                }
            )
            continue

        local_name = src.name
        if local_name in seen_names:
            local_name = f"input{index}{src.suffix}"
        seen_names.add(local_name)
        dest = run_dir / local_name
        copied = False
        error = ""
        try:
            size = src.stat().st_size
            if size <= max_bytes:
                if not dest.exists() or dest.stat().st_size != size:
                    shutil.copy2(src, dest)
                copied = True
            else:
                error = f"not copied; file larger than {max_bytes} bytes"
        except Exception as exc:
            error = repr(exc)
        aliases.append(
            {
                "index": index,
                "local_name": local_name,
                "workspace_path": str(dest.resolve()),
                "source_path": str(src),
                "copied": copied,
                "error": error,
            }
        )

    manifest_path = run_dir / "input_manifest.json"
    manifest_path.write_text(
        json.dumps({"inputs": _redact(aliases)}, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    return aliases


def _workspace_input_guidance(aliases: list[dict[str, Any]]) -> str:
    if not aliases:
        return ""
    lines = [
        "SDK workspace input guidance:",
        "- The raw task inputs have been exposed in this node workspace. Read input_manifest.json first if paths are unclear.",
        "- Prefer these local filenames for Read/Bash inspection instead of searching the repository.",
        "- Use short `python -c` inspection commands instead of `find`, `dir /s`, `head`, or recursive shell searches.",
        "- The final script must still read production inputs from argparse `--input`; do not hard-code workspace copy paths.",
    ]
    for item in aliases:
        local_name = item.get("local_name")
        if local_name and item.get("copied"):
            lines.append(f"  input{item.get('index')}: {local_name}")
        elif item.get("source_path"):
            lines.append(f"  input{item.get('index')}: {item.get('source_path')}")
    return "\n".join(lines)


def _build_sdk_node_task_payload(
    *,
    state: Any,
    node_name: str,
    workspace_inputs: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "node": node_name,
        "task_objective": state.get("task_objective", ""),
        "task_name": state.get("task_name", ""),
        "task_type": state.get("task_type", ""),
        "raw_input_paths": [str(path) for path in state.get("raw_table_paths", [])],
        "workspace_inputs": workspace_inputs,
        "res_path": state.get("res_path", ""),
        "score_rule": state.get("score_rule", ""),
        "agent_runtime_context": runtime_context_for_node(
            state.get("agent_runtime_contract", {}),
            node_name,
        ),
    }


def _append_usage_log(run_dir: Path, record: dict[str, Any]) -> None:
    usage_path = run_dir.parent / "usage.jsonl"
    with usage_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_redact(record), ensure_ascii=False, default=str) + "\n")


def _raw_parent_dirs(state: Any) -> list[str]:
    dirs = []
    for raw_path in state.get("raw_table_paths", []) or []:
        try:
            parent = str(Path(raw_path).resolve().parent)
        except Exception:
            continue
        if parent not in dirs:
            dirs.append(parent)
    res_path = state.get("res_path")
    if res_path:
        try:
            dirs.append(str(Path(res_path).resolve()))
        except Exception:
            pass
    return dirs


def _request_model(state: Any) -> str:
    request = state.get("request", {}) if hasattr(state, "get") else {}
    if isinstance(request, dict):
        return request.get("model", "")
    return getattr(request, "model", "")


def _openai_compatible_node_model(agent: Any, state: Any) -> str:
    return _request_model(state) or getattr(agent, "model_name", "")


def _sdk_workspace_roots(run_dir: Path) -> list[Path]:
    roots = [run_dir]
    if run_dir.parent.name == "claude_sdk_nodes":
        roots.append(run_dir.parent.parent)
    roots.append(run_dir.parent)
    unique: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            resolved = root.resolve()
        except Exception:
            resolved = root
        if resolved in seen or not root.is_dir():
            continue
        seen.add(resolved)
        unique.append(root)
    return unique


def _recover_text_from_workspace(run_dir: Path, node_name: str) -> tuple[str, dict[str, Any]]:
    """Recover a usable node answer when the SDK wrote a script but hit max turns.

    Some Claude-compatible backends produce useful workspace files and then stop
    with a non-final result. The workflow contract needs text, so recover the
    script conservatively instead of forcing a legacy fallback.
    """

    preferred_names = ("solution.py", "generated_code.py", "code.py", "answer.py", "main.py", "script.py")
    roots = _sdk_workspace_roots(run_dir)
    candidates = []
    for root in roots:
        candidates.extend(root / name for name in preferred_names)
    for root in roots:
        candidates.extend(sorted(root.glob("*.py")))
    seen = set()
    for path in candidates:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            code = path.read_text(encoding="utf-8")
        except Exception:
            continue
        if not _is_complete_processing_script(code):
            continue
        meta = {"recovered_file": str(path)}
        if node_name == "debugger":
            return (
                json.dumps(
                    {
                        "code": code,
                        "reason": "Recovered corrected script from Claude SDK workspace after non-final result.",
                    },
                    ensure_ascii=False,
                ),
                meta,
            )
        return f"```python\n{code.strip()}\n```", meta
    return "", {}


def _sdk_cwd(run_dir: Path, tools_enabled: bool) -> str:
    if not tools_enabled:
        return str(Path.cwd().resolve())
    resolved = run_dir.resolve()
    max_len = int(os.getenv("DF_PROCESSING_CLAUDE_SDK_RUN_DIR_CWD_MAX_LEN", "240"))
    if len(str(resolved)) > max_len:
        return str(Path.cwd().resolve())
    return str(resolved)


def _sdk_cli_candidates() -> list[str | None]:
    def _existing_file(path: str | Path | None) -> str | None:
        if not path:
            return None
        try:
            candidate = Path(path)
            if candidate.is_file():
                return str(candidate.resolve())
        except Exception:
            return None
        return None

    candidates: list[str | None] = []

    def _append(path: str | None) -> None:
        if path and path not in candidates:
            candidates.append(path)

    configured = (
        os.getenv("DF_PROCESSING_CLAUDE_SDK_CLI_PATH")
        or os.getenv("CLAUDE_CODE_PATH")
        or os.getenv("CLAUDE_PATH")
        or ""
    ).strip()
    if configured:
        _append(_existing_file(configured) or configured)

    try:
        import claude_agent_sdk

        bundled_name = "claude.exe" if os.name == "nt" else "claude"
        bundled_cli = Path(claude_agent_sdk.__file__).resolve().parent / "_bundled" / bundled_name
        if cli := _existing_file(bundled_cli):
            _append(cli)
    except Exception:
        pass

    cli = shutil.which("claude")
    _append(_existing_file(cli) or cli or None)
    if not candidates:
        candidates.append(None)
    return candidates


def _sdk_cli_path() -> str | None:
    return _sdk_cli_candidates()[0]


def _is_cli_launch_error(exc: Exception) -> bool:
    text = repr(exc)
    return (
        "CLINotFoundError" in text
        or "Claude Code not found at" in text
        or "Failed to start Claude Code" in text
    )


def _is_retryable_sdk_result_error(exc: Exception) -> bool:
    text = repr(exc)
    return "Claude Code returned an error result: success" in text


def _sdk_system_prompt_option(run_dir: Path, system_prompt: str) -> str | dict[str, str]:
    threshold = int(os.getenv("DF_PROCESSING_CLAUDE_SDK_SYSTEM_PROMPT_FILE_THRESHOLD", "6000"))
    if len(system_prompt) < threshold:
        return system_prompt
    prompt_path = run_dir / "system_prompt.txt"
    prompt_path.write_text(system_prompt, encoding="utf-8")
    return {"type": "file", "path": str(prompt_path.resolve())}


def _sdk_env() -> dict[str, str]:
    env: dict[str, str] = {
        "PYTHONWARNINGS": os.getenv("PYTHONWARNINGS", "ignore"),
        "PYTHONIOENCODING": os.getenv("PYTHONIOENCODING", "utf-8"),
    }
    base_url = (os.getenv("DF_PROCESSING_CLAUDE_SDK_BASE_URL") or "").strip()
    auth_token = (os.getenv("DF_PROCESSING_CLAUDE_SDK_AUTH_TOKEN") or "").strip()
    if base_url and not auth_token:
        # Claude Code requires an auth token to start even when a local
        # compatibility proxy ignores Authorization. Use a harmless placeholder
        # unless the caller supplied a real token.
        auth_token = os.getenv("DF_PROCESSING_CLAUDE_SDK_PROXY_AUTH_TOKEN", "local-proxy")
    if base_url:
        env["ANTHROPIC_BASE_URL"] = base_url
    if auth_token:
        env["ANTHROPIC_AUTH_TOKEN"] = auth_token
        env["ANTHROPIC_API_KEY"] = auth_token
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
    ):
        value = os.getenv(key)
        if value:
            env[key] = value
    return env


def _sdk_setting_sources() -> list[str] | None:
    raw = os.getenv("DF_PROCESSING_CLAUDE_SDK_SETTING_SOURCES", "user").strip()
    if not raw:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def _sdk_settings_and_sources() -> tuple[str | None, list[str] | None]:
    env = _sdk_env()
    if env.get("ANTHROPIC_BASE_URL"):
        return json.dumps({"env": env}, ensure_ascii=False), []
    return _safe_settings_path(), _sdk_setting_sources()


def optional_float_env(name: str) -> float | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    return float(raw)


def optional_int_env(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    return int(raw)


def _sdk_is_long_rule_task(state: Any) -> bool:
    objective = str(state.get("task_objective", "") or "")
    rule_count = len(_extract_numbered_rule_lines(objective))
    return rule_count >= 8 or len(objective) >= 3500


def _sdk_effective_profile(state: Any, node_name: str) -> tuple[int, str]:
    max_turns = int(
        os.getenv(
            "DF_PROCESSING_CLAUDE_SDK_NODE_MAX_TURNS",
            os.getenv("DF_PROCESSING_CLAUDE_SDK_MAX_TURNS", "8"),
        )
    )
    effort = os.getenv("DF_PROCESSING_CLAUDE_SDK_EFFORT", "medium")
    if _sdk_is_long_rule_task(state) and not _sdk_node_tools_enabled():
        if node_name == "generator":
            max_turns = min(max_turns, 5)
        else:
            max_turns = min(max_turns, 3)
        if effort.lower() not in {"low", "medium", "minimal"}:
            effort = "medium"
    return max_turns, effort


def _empty_retry_prompt(node_name: str, prompt: str, node_contract: str) -> str:
    compact_prompt = prompt
    max_chars = int(os.getenv("DF_PROCESSING_CLAUDE_SDK_EMPTY_RETRY_PROMPT_CHARS", "14000"))
    if len(compact_prompt) > max_chars:
        compact_prompt = compact_prompt[-max_chars:]
    return (
        "The previous SDK node response was empty, which violates the workflow contract.\n"
        f"Node name: {node_name}\n\n"
        "Return the final node output now. Do not return empty text.\n\n"
        f"{node_contract}\n\n"
        "Relevant previous prompt tail:\n"
        f"{compact_prompt}"
    )


def _contract_retry_prompt(
    node_name: str,
    prompt: str,
    node_contract: str,
    reason: str,
) -> str:
    compact_prompt = prompt
    max_chars = int(os.getenv("DF_PROCESSING_CLAUDE_SDK_EMPTY_RETRY_PROMPT_CHARS", "14000"))
    if len(compact_prompt) > max_chars:
        compact_prompt = compact_prompt[-max_chars:]
    return (
        "The previous SDK node response violated the workflow contract.\n"
        f"Node name: {node_name}\n"
        f"Problem: {reason}\n\n"
        "Return the final node output directly now. Do not emit DSML/tool_use/tool_calls "
        "or ask a question. Do not say you will inspect files, do not emit shell "
        "commands, and do not emit `<function>` blocks. If you wrote a candidate file "
        "in the workspace, paste the complete final code in the required node format.\n\n"
        f"{node_contract}\n\n"
        "Relevant previous prompt tail:\n"
        f"{compact_prompt}"
    )


def _looks_like_unsupported_tool_call(text: str) -> bool:
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    if (
        "```python" in lowered
        or "def main(" in lowered
        or '"code"' in lowered
        or ("argparse" in lowered and "--input" in lowered and "--output_path_dir" in lowered)
    ):
        return False
    tool_markers = (
        "<｜｜dsml｜｜tool_calls",
        "<｜｜dsml｜｜invoke",
        "<tool_use",
        "<tool_call",
        '"tool_calls"',
        "'tool_calls'",
        "tool_use",
    )
    return any(marker in lowered for marker in tool_markers)


def _sdk_contract_retry_reason(node_name: str, text: str) -> str:
    if not text:
        return "empty response"
    if _looks_like_unsupported_tool_call(text):
        return "response attempted unsupported tool calls instead of returning the node output"
    if node_name == "generator" and not _is_complete_processing_script(text):
        return (
            "generator response did not contain one complete runnable Python CLI script with "
            "argparse, --input, and --output_path_dir"
        )
    if node_name == "debugger":
        code = _debugger_json_code(text)
        if code:
            if not _is_complete_processing_script(code):
                return (
                    "debugger JSON did not contain a complete runnable CLI script with "
                    "argparse, --input, and --output_path_dir"
                )
            return ""
        if not _is_complete_processing_script(text):
            return (
                "debugger response did not contain the required JSON object with complete "
                "code, or a complete standalone script"
            )
    return ""


async def _collect_sdk_messages(prompt: str, options: Any) -> tuple[list[Any], Any]:
    from claude_agent_sdk import ResultMessage, query

    serialized_messages = []
    result_message = None
    async for message in query(prompt=prompt, options=options):
        serialized_messages.append(_serialize_message(message))
        if isinstance(message, ResultMessage):
            result_message = message
    return serialized_messages, result_message


async def _query_sdk_once(prompt: str, options: Any) -> tuple[list[Any], Any]:
    timeout_sec = optional_float_env("DF_PROCESSING_CLAUDE_SDK_NODE_TIMEOUT_SEC")
    if timeout_sec is None:
        timeout_sec = optional_float_env("DF_PROCESSING_CLAUDE_SDK_TIMEOUT_SEC")
    if timeout_sec is None:
        timeout_sec = 360.0
    if timeout_sec and timeout_sec > 0:
        return await asyncio.wait_for(
            _collect_sdk_messages(prompt, options),
            timeout=timeout_sec,
        )
    return await _collect_sdk_messages(prompt, options)


async def run_claude_sdk_node(
    *,
    agent: Any,
    state: Any,
    node_name: str,
    pre_tool_results: dict[str, Any],
) -> dict[str, Any]:
    use_minimal = _should_use_minimal_messages(
        node_name=node_name,
        state=state,
        pre_tool_results=pre_tool_results,
    )
    messages = (
        _build_minimal_sdk_messages(
            node_name=node_name,
            state=state,
            pre_tool_results=pre_tool_results,
        )
        if use_minimal
        else agent.build_messages(state, pre_tool_results)
    )
    if not messages:
        messages = agent.build_messages(state, pre_tool_results)
        use_minimal = False
    node_contract = _minimal_node_contract(node_name, _node_contract(node_name), use_minimal)
    backend = resolve_node_backend(state)
    if backend == "openai_compatible":
        return await _run_openai_compatible_node(
            agent=agent,
            state=state,
            node_name=node_name,
            messages=messages,
            node_contract=node_contract,
        )
    return await _run_true_sdk_node(
        state=state,
        node_name=node_name,
        messages=messages,
        node_contract=node_contract,
    )


async def _run_openai_compatible_node(
    *,
    agent: Any,
    state: Any,
    node_name: str,
    messages: list[Any],
    node_contract: str,
) -> dict[str, Any]:
    started = time.time()
    run_dir = _node_run_dir(state, node_name)
    augmented = _augment_messages_for_openai(messages, node_contract)
    model_name = _openai_compatible_node_model(agent, state)
    runtime_context = runtime_context_for_node(
        state.get("agent_runtime_contract", {}),
        node_name,
    )
    try:
        had_model_name = hasattr(agent, "model_name")
        original_model_name = getattr(agent, "model_name", None)
        had_max_tokens = hasattr(agent, "max_tokens")
        original_max_tokens = getattr(agent, "max_tokens", None)
        max_tokens_override = optional_int_env("DF_PROCESSING_CLAUDE_SDK_NODE_MAX_TOKENS")
        if model_name and original_model_name != model_name:
            setattr(agent, "model_name", model_name)
        if max_tokens_override and max_tokens_override > 0:
            setattr(agent, "max_tokens", max_tokens_override)
        try:
            llm = agent.create_llm(state, bind_post_tools=False)
        finally:
            if had_model_name:
                setattr(agent, "model_name", original_model_name)
            elif hasattr(agent, "model_name"):
                delattr(agent, "model_name")
            if had_max_tokens:
                setattr(agent, "max_tokens", original_max_tokens)
            elif hasattr(agent, "max_tokens"):
                delattr(agent, "max_tokens")
        timeout_sec = optional_float_env("DF_PROCESSING_CLAUDE_SDK_NODE_TIMEOUT_SEC")
        if timeout_sec is None:
            timeout_sec = optional_float_env("DF_PROCESSING_CLAUDE_SDK_TIMEOUT_SEC")
        if timeout_sec and timeout_sec > 0:
            response = await asyncio.wait_for(llm.ainvoke(augmented), timeout=timeout_sec)
        else:
            response = await llm.ainvoke(augmented)
        text = getattr(response, "content", str(response))
        usage = extract_token_usage_from_response(response)
        record = {
            "ok": True,
            "backend": "openai_compatible",
            "node": node_name,
            "duration_sec": round(time.time() - started, 3),
            "text": text,
            "usage": usage,
            "model": model_name,
            "agent_runtime_context": runtime_context,
        }
    except Exception as exc:
        record = {
            "ok": False,
            "backend": "openai_compatible",
            "node": node_name,
            "duration_sec": round(time.time() - started, 3),
            "error": repr(exc),
            "text": "",
            "usage": {},
            "model": model_name,
            "agent_runtime_context": runtime_context,
        }
    (run_dir / "node_result.json").write_text(
        json.dumps(_redact(record), indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    _append_usage_log(run_dir, {k: v for k, v in record.items() if k != "text"})
    collector = getattr(state, "trajectory_collector", None)
    if collector and record.get("ok"):
        collector.on_llm_call(
            model=record["model"],
            messages=[{"role": _message_role(m), "content": _message_content(m)} for m in augmented],
            response=record.get("text", ""),
            token_usage=record.get("usage", {}),
            temperature=getattr(agent, "temperature", 0.0),
        )
    return record


async def _run_true_sdk_node(
    *,
    state: Any,
    node_name: str,
    messages: list[Any],
    node_contract: str,
) -> dict[str, Any]:
    started = time.time()
    run_dir = _node_run_dir(state, node_name)
    sdk_tools = _sdk_effective_tool_names(state, node_name)
    system_prompt, prompt = _format_messages_for_sdk(
        messages,
        node_contract,
        tools_enabled=bool(sdk_tools),
    )
    workspace_inputs = _prepare_sdk_workspace_inputs(run_dir, state)
    workspace_guidance = _workspace_input_guidance(workspace_inputs)
    if workspace_guidance:
        prompt = f"{workspace_guidance}\n\n{prompt}"
    task_payload = _build_sdk_node_task_payload(
        state=state,
        node_name=node_name,
        workspace_inputs=workspace_inputs,
    )
    runtime_context = task_payload.get("agent_runtime_context", {})
    (run_dir / "node_task.json").write_text(
        json.dumps(_redact(task_payload), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    try:
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query
    except Exception as exc:
        result = {
            "ok": False,
            "backend": "sdk",
            "node": node_name,
            "error": f"claude_agent_sdk unavailable: {exc}",
            "duration_sec": round(time.time() - started, 3),
            "agent_runtime_context": runtime_context,
        }
        (run_dir / "node_result.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return result

    settings_path, setting_sources = _sdk_settings_and_sources()
    effective_max_turns, effective_effort = _sdk_effective_profile(state, node_name)
    option_kwargs = {
        "system_prompt": _sdk_system_prompt_option(run_dir, system_prompt),
        "permission_mode": "bypassPermissions",
        "cwd": _sdk_cwd(run_dir, bool(sdk_tools)),
        "add_dirs": _raw_parent_dirs(state),
        "settings": settings_path,
        "setting_sources": setting_sources,
        "env": _sdk_env(),
        "max_turns": effective_max_turns,
        "max_budget_usd": optional_float_env("DF_PROCESSING_CLAUDE_SDK_NODE_MAX_BUDGET_USD"),
        "effort": effective_effort,
        "model": os.getenv("DF_PROCESSING_CLAUDE_SDK_MODEL") or None,
    }
    option_kwargs["tools"] = sdk_tools
    option_kwargs["allowed_tools"] = sdk_tools

    serialized_messages: list[Any] = []
    result_message = None
    options = None
    cli_launch_errors: list[dict[str, Any]] = []
    launch_retries = max(1, int(os.getenv("DF_PROCESSING_CLAUDE_SDK_CLI_LAUNCH_RETRIES", "2")))
    for cli_path in _sdk_cli_candidates():
        for launch_attempt in range(launch_retries):
            attempt_kwargs = dict(option_kwargs)
            attempt_kwargs["cli_path"] = cli_path
            options = ClaudeAgentOptions(**attempt_kwargs)
            try:
                serialized_messages, result_message = await _query_sdk_once(prompt, options)
                break
            except Exception as exc:
                cli_launch_errors.append(
                    {
                        "cli_path": cli_path,
                        "attempt": launch_attempt + 1,
                        "error": repr(exc),
                    }
                )
                if not (_is_cli_launch_error(exc) or _is_retryable_sdk_result_error(exc)):
                    break
                if launch_attempt + 1 < launch_retries:
                    await asyncio.sleep(0.35)
        if result_message is not None or (
            cli_launch_errors and not _is_cli_launch_error(Exception(cli_launch_errors[-1]["error"]))
        ):
            break
    else:
        options = None

    if result_message is None:
        recovered_text, recovered_meta = _recover_text_from_workspace(run_dir, node_name)
        result = {
            "ok": bool(recovered_text),
            "backend": "sdk",
            "node": node_name,
            "error": cli_launch_errors[-1]["error"] if cli_launch_errors else "SDK query returned no result.",
            "duration_sec": round(time.time() - started, 3),
            "text": recovered_text,
            "agent_runtime_context": runtime_context,
            "recovered_after_error": bool(recovered_text),
            **recovered_meta,
            "cli_launch_errors": cli_launch_errors,
            "messages": serialized_messages,
        }
        (run_dir / "node_result.json").write_text(
            json.dumps(_redact(result), indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        _append_usage_log(run_dir, {k: v for k, v in result.items() if k != "messages"})
        return result
    if cli_launch_errors:
        serialized_messages.insert(0, {"cli_launch_retries": cli_launch_errors})

    parsed = _serialize_message(result_message) if result_message else {}
    text = ""
    if result_message is not None:
        text = _normalize_sdk_final_text(
            node_name,
            getattr(result_message, "result", None) or "",
        )
    empty_retry_count = 0
    contract_retry_count = 0
    max_contract_retries = int(
        os.getenv(
            "DF_PROCESSING_CLAUDE_SDK_CONTRACT_RETRIES",
            os.getenv("DF_PROCESSING_CLAUDE_SDK_EMPTY_RETRIES", "1"),
        )
    )
    max_tool_emulation_retries = int(os.getenv("DF_PROCESSING_CLAUDE_SDK_EMULATED_TOOL_RETRIES", "3"))
    while (
        _sdk_contract_retry_reason(node_name, text)
        and contract_retry_count < max(
            max_contract_retries,
            max_tool_emulation_retries if bool(sdk_tools) else max_contract_retries,
        )
        and result_message is not None
        and not getattr(result_message, "is_error", False)
    ):
        reason = _sdk_contract_retry_reason(node_name, text)
        is_tool_reason = bool(sdk_tools) and "tool call" in (reason or "").lower()
        if contract_retry_count >= max_contract_retries and not is_tool_reason:
            break
        if contract_retry_count >= max_tool_emulation_retries and is_tool_reason:
            break
        contract_retry_count += 1
        if not text:
            empty_retry_count += 1
        retry_prompt = _contract_retry_prompt(node_name, prompt, node_contract, reason)
        tool_result = {}
        if is_tool_reason:
            tool_result = _run_serialized_bash_tool_call(
                text,
                Path(_sdk_cwd(run_dir, True)),
                timeout_sec=int(os.getenv("DF_PROCESSING_CLAUDE_SDK_EMULATED_BASH_TIMEOUT_SEC", "25")),
            )
            if tool_result:
                serialized_messages.append(
                    {
                        "contract_retry": contract_retry_count,
                        "reason": reason,
                        "emulated_tool_result": tool_result,
                    }
                )
                retry_prompt = _tool_result_retry_prompt(node_name, prompt, node_contract, tool_result)
        try:
            retry_messages, retry_result_message = await _query_sdk_once(retry_prompt, options)
        except Exception as exc:
            serialized_messages.append(
                {
                    "contract_retry": contract_retry_count,
                    "reason": reason,
                    "error": repr(exc),
                }
            )
            break
        serialized_messages.append(
            {
                "contract_retry": contract_retry_count,
                "reason": reason,
                "messages": retry_messages,
            }
        )
        result_message = retry_result_message
        if result_message is not None:
            text = _normalize_sdk_final_text(
                node_name,
                getattr(result_message, "result", None) or "",
            )
    recovered_text = ""
    recovered_meta: dict[str, Any] = {}
    final_contract_reason = _sdk_contract_retry_reason(node_name, text)
    if (
        not text
        or final_contract_reason
        or (result_message is not None and getattr(result_message, "is_error", False))
    ):
        recovered_text, recovered_meta = _recover_text_from_workspace(run_dir, node_name)
        if recovered_text:
            text = _normalize_sdk_final_text(node_name, recovered_text)
            final_contract_reason = _sdk_contract_retry_reason(node_name, text)
    result = {
        "ok": bool(text) and not final_contract_reason and (
            bool(recovered_text)
            or (bool(result_message) and not getattr(result_message, "is_error", False))
        ),
        "backend": "sdk",
        "node": node_name,
        "duration_sec": round(time.time() - started, 3),
        "text": text,
        "agent_runtime_context": runtime_context,
        "contract_violation": final_contract_reason,
        "recovered_after_error": bool(recovered_text),
        "empty_retry_count": empty_retry_count,
        "contract_retry_count": contract_retry_count,
        **recovered_meta,
        "result": parsed,
        "messages": serialized_messages,
        "total_cost_usd": getattr(result_message, "total_cost_usd", None) if result_message else None,
        "usage": getattr(result_message, "usage", None) if result_message else None,
        "model_usage": getattr(result_message, "model_usage", None) if result_message else None,
        "num_turns": getattr(result_message, "num_turns", None) if result_message else None,
        "stop_reason": getattr(result_message, "stop_reason", None) if result_message else None,
    }
    (run_dir / "node_result.json").write_text(
        json.dumps(_redact(result), indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    _append_usage_log(run_dir, {k: v for k, v in result.items() if k not in {"text", "messages"}})
    return result


def compact_node_result(result: dict[str, Any]) -> dict[str, Any]:
    if not result:
        return {}
    sdk_result = result.get("result") or {}
    if not isinstance(sdk_result, dict):
        sdk_result = {}
    runtime_context = result.get("agent_runtime_context") or {}
    if not isinstance(runtime_context, dict):
        runtime_context = {}
    return {
        "ok": result.get("ok"),
        "backend": result.get("backend"),
        "node": result.get("node"),
        "runtime_stage": runtime_context.get("stage"),
        "runtime_schema_version": runtime_context.get("runtime_schema_version"),
        "duration_sec": result.get("duration_sec"),
        "error": result.get("error"),
        "recovered_after_error": result.get("recovered_after_error"),
        "recovered_file": result.get("recovered_file"),
        "num_turns": result.get("num_turns") or sdk_result.get("num_turns"),
        "session_id": result.get("session_id") or sdk_result.get("session_id"),
        "uuid": result.get("uuid") or sdk_result.get("uuid"),
        "total_cost_usd": result.get("total_cost_usd") or sdk_result.get("total_cost_usd"),
        "usage": result.get("usage") or sdk_result.get("usage"),
        "model_usage": result.get("model_usage") or sdk_result.get("model_usage"),
        "stop_reason": result.get("stop_reason") or sdk_result.get("stop_reason"),
    }
