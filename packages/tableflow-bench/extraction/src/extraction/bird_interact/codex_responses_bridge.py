"""Local-only OpenAI Responses to Chat Completions bridge for Codex evaluation.

Codex 0.147 requires the Responses wire API.  Some gateway model routes expose
only Chat Completions, so this bridge translates the text-only subset used by
the BIRD headless action adapter.  It never changes prompt text or task data;
requests with unsupported built-in tools fail explicitly instead of silently
removing capabilities.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from .claude_messages_bridge import _content_text, apply_bird_action_transport_controls
from .step_budget import StepBudgetRegistry, apply_final_phase_guidance, bearer_token
from .usage_ledger import append_usage_event


# Codex 0.147 serializes MCP tools as a proprietary Responses ``namespace``
# item. Third-party OpenAI-compatible gateways do not expand that item, so the
# model receives no callable BIRD actions. The bridge exposes the identical
# public MCP contract as ordinary OpenAI functions, then restores Codex's
# namespace on the response path. Task allowlists and official action checks
# still live in the task-scoped MCP server.
_BIRD_MCP_NAMESPACE = "mcp__bird"
_BIRD_MCP_FUNCTIONS: tuple[dict[str, Any], ...] = (
    {"name": "get_schema", "description": "Return the isolated PostgreSQL schema.", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_all_column_meanings", "description": "Return public column descriptions for the current task database.", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_column_meaning", "description": "Return one column description.", "parameters": {"type": "object", "properties": {"table_name": {"type": "string"}, "column_name": {"type": "string"}}, "required": ["table_name", "column_name"], "additionalProperties": False}},
    {"name": "get_all_external_knowledge_names", "description": "List public external-knowledge entries.", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_knowledge_definition", "description": "Read a named public external-knowledge entry.", "parameters": {"type": "object", "properties": {"knowledge_name": {"type": "string"}}, "required": ["knowledge_name"], "additionalProperties": False}},
    {"name": "get_all_knowledge_definitions", "description": "Read all public external-knowledge entries.", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ask_user", "description": "Ask the official user simulator one focused business clarification.", "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"], "additionalProperties": False}},
    {"name": "execute_sql", "description": "Execute SQL in the isolated task database without scoring.", "parameters": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"], "additionalProperties": False}},
    {"name": "submit_sql", "description": "Submit final SQL to the official BIRD evaluator.", "parameters": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"], "additionalProperties": False}},
)


def _codex_model_entry(model: str, *, enable_workspace_tools: bool = False) -> dict[str, Any]:
    """Return the model metadata required by Codex 0.147 model discovery."""

    return {
        "id": model,
        "object": "model",
        "slug": model,
        "display_name": model,
        "description": "Gateway-backed model used by the TableFlow evaluation harness.",
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [
            {"effort": "low", "description": "Lower-latency reasoning."},
            {"effort": "medium", "description": "Balanced reasoning."},
            {"effort": "high", "description": "Deeper reasoning."},
        ],
        # BIRD exposes its complete action surface through MCP. Generic
        # workspace evaluations (for example Spider2-DBT) opt in to Codex's
        # normal local shell so it can edit and validate the isolated project.
        # Chat-only upstreams cannot drive Codex's ``unified_exec`` code-mode
        # tool reliably: its nested local shell is not present in the CLI
        # runtime, so translated JavaScript cannot touch the workspace. Use
        # Codex's ordinary shell function contract for workspace benchmarks.
        "shell_type": "shell_command" if enable_workspace_tools else "disabled",
        "visibility": "list",
        "minimal_client_version": [0, 147, 0],
        "supported_in_api": True,
        "priority": 1,
        "additional_speed_tiers": [],
        "service_tiers": [],
        "availability_nux": None,
        "upgrade": None,
        # The benchmark supplies its complete action contract in the task
        # prompt, so the bridge must not inject model-specific instructions.
        "base_instructions": "",
        "support_verbosity": False,
        "default_verbosity": None,
        "apply_patch_tool_type": "freeform" if enable_workspace_tools else None,
        "web_search_tool_type": "text",
        "truncation_policy": {"mode": "bytes", "limit": 10000},
        "supports_parallel_tool_calls": False,
        "supports_image_detail_original": False,
        "context_window": 200000,
        "max_context_window": 200000,
        "experimental_supported_tools": [],
        "input_modalities": ["text"],
        "supports_search_tool": False,
        "use_responses_lite": False,
        "tool_mode": "default_tools" if enable_workspace_tools else "code_mode_only",
    }


def _chat_message_text(content: Any) -> str:
    """Read text from both scalar and block-style Chat message content."""

    if content is None:
        return ""
    try:
        return _content_text(content)
    except ValueError:
        return ""


def _input_shape(input_value: Any) -> dict[str, Any]:
    """Log only Responses protocol shapes when a client-version edge fails."""

    if isinstance(input_value, str):
        return {"input_type": "str"}
    if not isinstance(input_value, Sequence) or isinstance(input_value, (bytes, bytearray)):
        return {"input_type": type(input_value).__name__}
    items: list[dict[str, Any]] = []
    for item in input_value[:16]:
        if not isinstance(item, Mapping):
            items.append({"item_type": type(item).__name__})
            continue
        content = item.get("content")
        items.append(
            {
                "type": item.get("type"),
                "role": item.get("role"),
                "keys": sorted(str(key) for key in item),
                "content_type": type(content).__name__,
                "content_block_types": (
                    [block.get("type") if isinstance(block, Mapping) else type(block).__name__ for block in content[:8]]
                    if isinstance(content, Sequence) and not isinstance(content, (str, bytes, bytearray))
                    else None
                ),
                "nested_tool_count": (
                    len(item.get("tools"))
                    if isinstance(item.get("tools"), Sequence)
                    and not isinstance(item.get("tools"), (str, bytes, bytearray))
                    else None
                ),
                "nested_tools": _tool_shape(item.get("tools")),
            }
        )
    return {"input_type": "sequence", "item_count": len(input_value), "items": items}


def _tool_shape(tools: Any) -> list[dict[str, Any]]:
    """Describe declared tools without retaining task text or schema details."""

    if not isinstance(tools, Sequence) or isinstance(tools, (str, bytes, bytearray)):
        return []
    return [
        {
            "type": item.get("type"),
            "name": item.get("name"),
            "server_label": item.get("server_label"),
            "keys": sorted(str(key) for key in item),
            "has_parameters": isinstance(item.get("parameters") or item.get("input_schema"), Mapping),
            "child_tool_count": (
                len(item.get("tools"))
                if isinstance(item.get("tools"), Sequence)
                and not isinstance(item.get("tools"), (str, bytes, bytearray))
                else None
            ),
            "children": _tool_shape(item.get("tools")) if item.get("type") == "namespace" else [],
        }
        for item in tools[:32]
        if isinstance(item, Mapping)
    ]


def _declares_bird_mcp(input_value: Any) -> bool:
    """Return whether Codex's request actually includes the BIRD MCP server."""

    if not isinstance(input_value, Sequence) or isinstance(input_value, (str, bytes, bytearray)):
        return False
    for item in input_value:
        if not isinstance(item, Mapping) or item.get("type") != "additional_tools":
            continue
        tools = item.get("tools")
        if not isinstance(tools, Sequence) or isinstance(tools, (str, bytes, bytearray)):
            continue
        if any(
            isinstance(tool, Mapping) and tool.get("type") == "namespace" and tool.get("name") == _BIRD_MCP_NAMESPACE
            for tool in tools
        ):
            return True
    return False


def _response_shape(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Describe an invalid upstream reply without persisting model content."""

    choices = payload.get("choices")
    first = choices[0] if isinstance(choices, Sequence) and choices and isinstance(choices[0], Mapping) else {}
    message = first.get("message") if isinstance(first.get("message"), Mapping) else {}
    usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
    content = message.get("content")
    return {
        "payload_keys": sorted(str(key) for key in payload),
        "choice_count": len(choices) if isinstance(choices, Sequence) else None,
        "finish_reason": first.get("finish_reason"),
        "message_keys": sorted(str(key) for key in message),
        "content_type": type(content).__name__,
        "content_blocks": len(content) if isinstance(content, Sequence) and not isinstance(content, (str, bytes, bytearray)) else None,
        "tool_call_count": len(message.get("tool_calls")) if isinstance(message.get("tool_calls"), Sequence) else 0,
        "has_function_call": isinstance(message.get("function_call"), Mapping),
        "has_reasoning_content": bool(message.get("reasoning_content") or message.get("reasoning")),
        "prompt_tokens": usage.get("prompt_tokens") or usage.get("input_tokens"),
        "completion_tokens": usage.get("completion_tokens") or usage.get("output_tokens"),
    }


def _chat_payload_from_sse(body: str) -> dict[str, Any]:
    """Reassemble a standard Chat Completions SSE reply into one payload.

    The bridge always requests ``stream: false`` upstream, but some compatible
    gateway replicas still return ``text/event-stream``.  Codex expects the
    bridge to complete that translation synchronously, so treating a valid SSE
    reply as non-JSON leaves it waiting until its task deadline.
    """

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict[str, Any]] = {}
    finish_reason: Any = None
    usage: dict[str, Any] = {}
    response_id = ""
    model = ""
    saw_choice = False

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        encoded = line[5:].strip()
        if not encoded or encoded == "[DONE]":
            continue
        event = json.loads(encoded)
        if not isinstance(event, Mapping):
            continue
        response_id = str(event.get("id") or response_id)
        model = str(event.get("model") or model)
        if isinstance(event.get("usage"), Mapping):
            usage = dict(event["usage"])
        choices = event.get("choices")
        if not isinstance(choices, Sequence) or not choices:
            continue
        choice = choices[0]
        if not isinstance(choice, Mapping):
            continue
        saw_choice = True
        if choice.get("finish_reason") is not None:
            finish_reason = choice.get("finish_reason")
        delta = choice.get("delta")
        message = choice.get("message")
        fragment = delta if isinstance(delta, Mapping) else message if isinstance(message, Mapping) else {}
        text = fragment.get("content")
        if isinstance(text, str) and text:
            content_parts.append(text)
        reasoning = fragment.get("reasoning_content") or fragment.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            reasoning_parts.append(reasoning)
        calls = fragment.get("tool_calls")
        if not isinstance(calls, Sequence):
            continue
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            index = int(call.get("index") or 0)
            assembled = tool_calls.setdefault(
                index,
                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
            )
            assembled["id"] = str(call.get("id") or assembled["id"])
            assembled["type"] = str(call.get("type") or assembled["type"])
            function = call.get("function")
            if isinstance(function, Mapping):
                target = assembled["function"]
                target["name"] = str(function.get("name") or target["name"])
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    target["arguments"] += arguments

    if not saw_choice:
        raise ValueError("SSE response did not include a Chat Completions choice.")
    message: dict[str, Any] = {"content": "".join(content_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[index] for index in sorted(tool_calls)]
    return {
        "id": response_id or f"chatcmpl_bridge_{uuid.uuid4().hex}",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage,
    }


def _empty_response_retry_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Add one protocol-only reminder for a malformed empty Chat response."""

    retry = dict(payload)
    messages = list(payload.get("messages") or [])
    messages.insert(
        0,
        {
            "role": "system",
            "content": (
                "Protocol requirement: return either visible assistant text or one declared "
                "function call. Never return an empty assistant message."
            ),
        },
    )
    retry["messages"] = messages
    return retry


def _builtin_tool_contract(tool_type: str, name: str = "") -> tuple[str, dict[str, Any]]:
    """Describe Codex built-ins clearly enough for a Chat gateway to use them.

    The Responses API represents shell as a built-in rather than a JSON
    function.  A Chat-only upstream needs an equivalent function schema; the
    Codex client still executes the returned call locally in its own sandbox.
    """

    if tool_type == "custom" and name == "exec":
        return (
            "Execute JavaScript orchestration code in Codex's isolated exec runtime. "
            "This is not a shell directly: return JavaScript source in the `code` field. "
            "Call local tools with `await tools.exec_command({...})` for shell commands and "
            "`await tools.apply_patch(patchText)` for file edits; emit useful command output with `text(...)`. "
            "Do not place PowerShell, cmd, or bash source directly in `code`.",
            {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "JavaScript source executed by the Codex exec runtime.",
                    },
                },
                "required": ["code"],
                "additionalProperties": False,
            },
        )
    if tool_type == "custom" and name == "apply_patch":
        return (
            "Apply a patch to files in the isolated workspace. Return the complete patch text in the `patch` field; "
            "it must start with `*** Begin Patch` and end with `*** End Patch`.",
            {
                "type": "object",
                "properties": {
                    "patch": {"type": "string", "description": "Complete apply_patch patch text."},
                },
                "required": ["patch"],
                "additionalProperties": False,
            },
        )
    if tool_type == "shell":
        return (
            "Run a shell command inside the current isolated workspace. Use it to inspect files, "
            "edit project files, and run project validation commands.",
            {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute."},
                    "timeout_ms": {"type": "integer", "description": "Optional command timeout in milliseconds."},
                },
                "required": ["command"],
                "additionalProperties": True,
            },
        )
    return ("Use this tool when it is needed to complete the task.", {"type": "object", "properties": {}, "additionalProperties": True})


def _custom_tool_names(tools: Any) -> set[str]:
    """Return custom Responses tool names which need custom call envelopes."""

    if not isinstance(tools, Sequence) or isinstance(tools, (str, bytes, bytearray)):
        return set()
    return {
        str(tool.get("name"))
        for tool in tools
        if isinstance(tool, Mapping) and tool.get("type") == "custom" and isinstance(tool.get("name"), str)
    }


def responses_to_chat(
    payload: Mapping[str, Any], *, inject_bird_functions: bool = True
) -> dict[str, Any]:
    """Convert the text/function subset of a Responses request to Chat."""

    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError("Responses requests require a model.")
    input_value = payload.get("input")
    messages: list[dict[str, Any]] = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})
    if isinstance(input_value, str):
        messages.append({"role": "user", "content": input_value})
    elif isinstance(input_value, Sequence):
        for item in input_value:
            if not isinstance(item, Mapping):
                raise ValueError("Responses input items must be objects.")
            item_type = item.get("type")
            # Codex labels this metadata as ``developer`` too, so it must be
            # handled before the generic role-based message branch.
            if item_type == "additional_tools":
                continue
            if item_type in {"message", None} or item.get("role"):
                role = item.get("role", "user")
                if role == "developer":
                    # Chat Completions has no developer role; it is the same
                    # instruction tier for this text-only conversion.
                    role = "system"
                if role not in {"system", "user", "assistant"}:
                    raise ValueError("Only system, developer, user, and assistant text messages are supported.")
                messages.append({"role": str(role), "content": _content_text(item.get("content"))})
            elif item_type in {"input_text", "text"}:
                messages.append({"role": "user", "content": _content_text(item)})
            elif item_type == "function_call":
                name = item.get("name")
                call_id = item.get("call_id") or item.get("id")
                if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id:
                    raise ValueError("Function-call history requires name and call_id.")
                messages.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": str(item.get("arguments") or "{}")},
                            }
                        ],
                    }
                )
            elif item_type == "custom_tool_call":
                name = item.get("name")
                call_id = item.get("call_id") or item.get("id")
                if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id:
                    raise ValueError("Custom-tool call history requires name and call_id.")
                raw_input = item.get("input")
                if isinstance(raw_input, str):
                    try:
                        parsed_input = json.loads(raw_input)
                    except json.JSONDecodeError:
                        # Codex custom tools store their free-form payloads.
                        # Reconstruct the Chat function envelope only for the
                        # upstream model's transcript.
                        parsed_input = {
                            "patch" if name == "apply_patch" else "code" if name == "exec" else "input": raw_input
                        }
                else:
                    parsed_input = raw_input if isinstance(raw_input, Mapping) else {}
                messages.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(parsed_input, ensure_ascii=False)},
                            }
                        ],
                    }
                )
            elif item_type in {"function_call_output", "custom_tool_call_output"}:
                call_id = item.get("call_id")
                if not isinstance(call_id, str) or not call_id:
                    raise ValueError("Function-call output requires call_id.")
                messages.append({"role": "tool", "tool_call_id": call_id, "content": _content_text(item.get("output"))})
            elif item_type in {"reasoning", "compaction", "item_reference", "additional_tools"}:
                # These are internal Responses state objects. The upstream
                # chat model never sees them. ``additional_tools`` is Codex's
                # metadata marker; the actual MCP schemas remain in the
                # top-level ``tools`` array translated below.
                continue
            else:
                raise ValueError(f"Unsupported Responses input item type: {item_type!r}.")
    elif _declares_bird_mcp(input_value):
        raise ValueError("Responses requests require string or array input.")
    if not messages:
        raise ValueError("Responses requests require at least one text message.")

    translated: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    max_tokens = payload.get("max_output_tokens") or payload.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        translated["max_tokens"] = max_tokens
    for key in ("temperature", "top_p"):
        if isinstance(payload.get(key), (int, float)):
            translated[key] = payload[key]

    tools = payload.get("tools")
    if tools:
        chat_tools: list[dict[str, Any]] = []
        if not isinstance(tools, Sequence):
            raise ValueError("Responses tools must be an array.")
        for tool in tools:
            if not isinstance(tool, Mapping):
                raise ValueError("Responses tool definitions must be objects.")
            tool_type = tool.get("type")
            if tool_type == "namespace":
                # Codex sends local MCP tools inside its Responses namespace
                # extension.  The OpenAI-compatible gateway accepts ordinary
                # functions only, so expose the namespace's children rather
                # than inventing one callable named ``mcp__bird``.
                nested_tools = tool.get("tools")
                if not isinstance(nested_tools, Sequence):
                    raise ValueError("Responses namespace tools must contain a tools array.")
                for nested_tool in nested_tools:
                    if not isinstance(nested_tool, Mapping):
                        raise ValueError("Responses namespace entries must be objects.")
                    nested_name = nested_tool.get("name")
                    if not isinstance(nested_name, str) or not nested_name:
                        raise ValueError("Responses namespace entries require a name.")
                    nested_parameters = nested_tool.get("parameters") or nested_tool.get("input_schema")
                    if not isinstance(nested_parameters, Mapping):
                        nested_description, nested_parameters = _builtin_tool_contract(
                            str(nested_tool.get("type") or nested_name), nested_name
                        )
                    else:
                        nested_description = str(nested_tool.get("description") or "")
                    chat_tools.append(
                        {
                            "type": "function",
                            "function": {
                                "name": nested_name,
                                "description": nested_description,
                                "parameters": nested_parameters,
                            },
                        }
                    )
                continue
            name = tool.get("name") or tool_type
            if not isinstance(name, str) or not name:
                raise ValueError("Responses tools require a name or type.")
            parameters = tool.get("parameters") or tool.get("input_schema")
            if not isinstance(parameters, Mapping):
                description, parameters = _builtin_tool_contract(str(tool_type), str(name))
            else:
                description = str(tool.get("description") or "")
            chat_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": description,
                        "parameters": parameters,
                    },
                }
            )
        translated["tools"] = chat_tools
    elif inject_bird_functions:
        # Some Codex versions omit a configured MCP namespace altogether for
        # custom Responses providers. Supply the public action schemas only
        # when the client did not send any tool declaration; ordinary native
        # function requests above remain untouched.
        translated["tools"] = [
            {
                "type": "function",
                "function": {
                    # ``non_prefixed_mcp_tool_names`` maps these unique
                    # task-local names back to the BIRD MCP server in Codex.
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["parameters"],
                },
            }
            for tool in _BIRD_MCP_FUNCTIONS
        ]
    return apply_bird_action_transport_controls(translated, model=model)


def _usage(payload: Mapping[str, Any]) -> dict[str, Any]:
    usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
    input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    cached_tokens = 0
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
    if isinstance(details, Mapping):
        cached_tokens = int(details.get("cached_tokens") or 0)
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": cached_tokens},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": input_tokens + output_tokens,
    }


def chat_to_response(
    payload: Mapping[str, Any], *, model: str, restore_bird_mcp_calls: bool = False,
    custom_tool_names: set[str] | None = None,
) -> dict[str, Any]:
    """Create an OpenAI Responses envelope from a Chat Completions reply."""

    choices = payload.get("choices")
    if not isinstance(choices, Sequence) or not choices or not isinstance(choices[0], Mapping):
        raise ValueError("Upstream Chat Completions response did not include a choice.")
    message = choices[0].get("message")
    if not isinstance(message, Mapping):
        raise ValueError("Upstream Chat Completions response did not include a message.")
    output_items: list[dict[str, Any]] = []
    custom_tool_names = custom_tool_names or set()
    content = _chat_message_text(message.get("content"))
    if content:
        output_items.append(
            {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": content, "annotations": []}],
            }
        )
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, Sequence):
        for call in tool_calls:
            if not isinstance(call, Mapping) or not isinstance(call.get("function"), Mapping):
                continue
            function = call["function"]
            raw_name = str(function.get("name") or "")
            # The gateway sees flat OpenAI names, while Codex dispatches a
            # task MCP action through its original Responses namespace.  Keep
            # this translation at the protocol boundary rather than exposing
            # a second, benchmark-specific tool surface to the model.
            prefix = f"{_BIRD_MCP_NAMESPACE}__"
            known_bird_action = raw_name in {tool["name"] for tool in _BIRD_MCP_FUNCTIONS}
            if raw_name in custom_tool_names:
                # Codex's local exec tool is a Responses ``custom`` tool.
                # Returning it as a normal function call reaches the tool
                # router but fails before execution with an incompatible
                # payload. Its input is raw JavaScript, not the JSON function
                # envelope generated by the Chat gateway.
                raw_arguments = str(function.get("arguments") or "{}")
                try:
                    parsed_arguments = json.loads(raw_arguments)
                except json.JSONDecodeError:
                    parsed_arguments = {}
                custom_payload = None
                if isinstance(parsed_arguments, Mapping):
                    preferred_fields = (
                        ("patch",) if raw_name == "apply_patch" else
                        ("code", "command") if raw_name == "exec" else
                        ("input",)
                    )
                    custom_payload = next(
                        (
                            parsed_arguments.get(field)
                            for field in preferred_fields
                            if isinstance(parsed_arguments.get(field), str)
                        ),
                        None,
                    )
                custom_input = str(custom_payload) if isinstance(custom_payload, str) else raw_arguments
                item = {
                    "type": "custom_tool_call",
                    "id": str(call.get("id") or f"ctc_{uuid.uuid4().hex}"),
                    "call_id": str(call.get("id") or f"call_{uuid.uuid4().hex}"),
                    "name": raw_name,
                    "input": custom_input,
                    "status": "completed",
                }
            elif raw_name.startswith(prefix) or (restore_bird_mcp_calls and known_bird_action):
                # Codex dispatches a *local* stdio MCP tool from a namespaced
                # Responses function call. ``mcp_call`` is reserved for a
                # remote MCP server executed by the Responses provider; using
                # it here leaves the task-local stdio server idle. The
                # namespace is a separate Responses field, not part of the
                # callable name.
                local_name = raw_name[len(prefix):] if raw_name.startswith(prefix) else raw_name
                item = {
                    "type": "function_call",
                    "id": str(call.get("id") or f"fc_{uuid.uuid4().hex}"),
                    "call_id": str(call.get("id") or f"call_{uuid.uuid4().hex}"),
                    "namespace": _BIRD_MCP_NAMESPACE,
                    "name": local_name,
                    "arguments": str(function.get("arguments") or "{}"),
                    "status": "completed",
                }
            else:
                item = {
                    "type": "function_call",
                    "id": str(call.get("id") or f"fc_{uuid.uuid4().hex}"),
                    "call_id": str(call.get("id") or f"call_{uuid.uuid4().hex}"),
                    "name": raw_name,
                    "arguments": str(function.get("arguments") or "{}"),
                    "status": "completed",
                }
            output_items.append(item)
    legacy_call = message.get("function_call")
    if not output_items and isinstance(legacy_call, Mapping):
        name = legacy_call.get("name")
        if isinstance(name, str) and name:
            call_id = f"call_{uuid.uuid4().hex}"
            output_items.append(
                {
                    "type": "function_call",
                    "id": f"fc_{uuid.uuid4().hex}",
                    "call_id": call_id,
                    "name": name,
                    "arguments": str(legacy_call.get("arguments") or "{}"),
                    "status": "completed",
                }
            )
    if not output_items:
        raise ValueError("Upstream Chat Completions response contained no text or function call.")
    created = int(time.time())
    return {
        "id": f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": created,
        "status": "completed",
        "background": False,
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": None,
        "model": model,
        "output": output_items,
        "parallel_tool_calls": True,
        "previous_response_id": None,
        "reasoning": {"effort": None, "summary": None},
        "store": False,
        "temperature": 1.0,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": [],
        "top_p": 1.0,
        "truncation": "disabled",
        "usage": _usage(payload),
        "user": None,
        "metadata": {},
    }


def _workspace_budget_exhausted_response(*, model: str, completed_calls: int, limit: int) -> dict[str, Any]:
    """End a local-shell session cleanly once its configured budget is spent.

    Returning an HTTP error here makes Codex retry the same terminal request
    until the outer task deadline.  A completed Responses envelope lets the
    CLI preserve the best workspace edits already made and exit immediately.
    No upstream model call is made at this point.
    """

    created = int(time.time())
    return {
        "id": f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": created,
        "status": "completed",
        "background": False,
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": None,
        "model": model,
        "output": [
            {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": (
                            f"Workspace tool budget reached ({completed_calls}/{limit}). "
                            "Stop issuing commands and finalize using the current workspace state."
                        ),
                        "annotations": [],
                    }
                ],
            }
        ],
        "parallel_tool_calls": False,
        "previous_response_id": None,
        "reasoning": {"effort": None, "summary": None},
        "store": False,
        "temperature": 1.0,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": [],
        "top_p": 1.0,
        "truncation": "disabled",
        "usage": {
            "input_tokens": 0,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 0,
        },
        "user": None,
        "metadata": {"local_terminal_reason": "workspace_tool_budget"},
    }


async def _response_events(response: Mapping[str, Any]) -> AsyncIterator[str]:
    """Emit the minimal Responses SSE lifecycle Codex consumes for text output."""

    def event(name: str, data: Mapping[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps(data)}\n\n"

    yield event("response.created", {"type": "response.created", "response": response})
    for output_index, item in enumerate(response["output"]):
        yield event(
            "response.output_item.added",
            {"type": "response.output_item.added", "output_index": output_index, "item": item},
        )
        if item.get("type") == "message":
            content = item["content"][0]
            yield event(
                "response.content_part.added",
                {"type": "response.content_part.added", "item_id": item["id"], "output_index": output_index, "content_index": 0, "part": content},
            )
            yield event(
                "response.output_text.delta",
                {"type": "response.output_text.delta", "item_id": item["id"], "output_index": output_index, "content_index": 0, "delta": content["text"]},
            )
            yield event(
                "response.output_text.done",
                {"type": "response.output_text.done", "item_id": item["id"], "output_index": output_index, "content_index": 0, "text": content["text"]},
            )
            yield event(
                "response.content_part.done",
                {"type": "response.content_part.done", "item_id": item["id"], "output_index": output_index, "content_index": 0, "part": content},
            )
        yield event(
            "response.output_item.done",
            {"type": "response.output_item.done", "output_index": output_index, "item": item},
        )
    yield event("response.completed", {"type": "response.completed", "response": response})


def create_app(
    *,
    upstream_base: str,
    api_key: str,
    allowed_models: Sequence[str],
    inject_bird_functions: bool = True,
    restore_bird_mcp_calls: bool = False,
    enable_workspace_tools: bool = False,
    max_workspace_tool_calls: int = 0,
    finalization_kind: str = 'workspace',
) -> FastAPI:
    upstream = upstream_base.rstrip("/")
    if upstream.lower().endswith("/v1"):
        upstream = upstream[:-3]
    models = tuple(dict.fromkeys(model for model in allowed_models if model))
    if not models:
        raise ValueError("Provide at least one allowed model.")
    if finalization_kind not in {'workspace', 'response'}:
        raise ValueError('Unknown finalization contract.')
    if max_workspace_tool_calls < 0:
        raise ValueError("max_workspace_tool_calls must be non-negative.")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    budgets = StepBudgetRegistry()

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        # ``models`` is included for newer Codex discovery while ``data``
        # keeps the endpoint OpenAI-compatible for the runner's preflight.
        entries = [_codex_model_entry(model, enable_workspace_tools=enable_workspace_tools) for model in models]
        return {"object": "list", "data": entries, "models": entries}

    @app.get("/v1/tableflow/budget")
    async def budget_status(request: Request) -> dict[str, Any]:
        return budgets.status(bearer_token(request.headers.get("authorization")))

    @app.post("/v1/responses")
    async def responses(request: Request) -> Any:
        source = await request.json()
        if not isinstance(source, Mapping):
            raise HTTPException(status_code=400, detail="Responses body must be an object.")
        model = source.get("model")
        if model not in models:
            raise HTTPException(status_code=400, detail="Requested model is not enabled on this bridge.")
        token = bearer_token(request.headers.get("authorization"))
        if enable_workspace_tools and max_workspace_tool_calls:
            completed_calls = _workspace_tool_output_count(source.get("input"))
            if completed_calls >= max_workspace_tool_calls:
                response = _workspace_budget_exhausted_response(
                    model=str(model),
                    completed_calls=completed_calls,
                    limit=max_workspace_tool_calls,
                )
                print(
                    f"Codex workspace tool budget reached model={model} "
                    f"calls={completed_calls} limit={max_workspace_tool_calls}; ending locally.",
                    file=sys.stderr,
                    flush=True,
                )
                if source.get("stream"):
                    return StreamingResponse(_response_events(response), media_type="text/event-stream")
                return response
        try:
            translated = responses_to_chat(
                source, inject_bird_functions=inject_bird_functions
            )
        except ValueError as exc:
            # Log only protocol shape, never task text or credentials. This is
            # needed to diagnose client-version compatibility without turning
            # an agent trace into an additional data sink.
            print(
                "Codex Responses conversion rejected request: "
                f"{exc}; shape={json.dumps(_input_shape(source.get('input')), sort_keys=True)}",
                file=sys.stderr,
                flush=True,
            )
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        debug_protocol = os.getenv("BIRD_CODEX_BRIDGE_DEBUG", "").strip().lower() in {"1", "true", "yes"}
        tool_shape = _tool_shape(source.get("tools"))
        if debug_protocol:
            print(
                f"Codex Responses tool projection: {json.dumps(tool_shape, sort_keys=True)}",
                file=sys.stderr,
                flush=True,
            )
            if not tool_shape:
                print(
                    f"Codex Responses input shape with no top-level tools: {json.dumps(_input_shape(source.get('input')), sort_keys=True)}",
                    file=sys.stderr,
                    flush=True,
                )
        response: dict[str, Any] | None = None
        upstream_payload: Any = None
        request_payload = translated
        async with httpx.AsyncClient(timeout=180.0) as client:
            for conversion_attempt in range(2):
                budget = budgets.reserve(token)
                if budget and not budget["allowed"]:
                    response = _workspace_budget_exhausted_response(
                        model=str(model), completed_calls=int(budget["used"]), limit=int(budget["limit"])
                    )
                    break
                apply_final_phase_guidance(request_payload, budget, finalization_kind=finalization_kind)
                upstream_started = time.perf_counter()
                try:
                    upstream_response = await client.post(
                        f"{upstream}/v1/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json=request_payload,
                    )
                except httpx.HTTPError as exc:
                    append_usage_event(
                        model=str(model), status="network_error",
                        elapsed_ms=(time.perf_counter() - upstream_started) * 1000,
                        error=str(exc),
                    )
                    print(
                        f"Codex bridge upstream error model={model} "
                        f"elapsed_ms={(time.perf_counter() - upstream_started) * 1000:.0f} "
                        f"attempt={conversion_attempt + 1}",
                        file=sys.stderr,
                        flush=True,
                    )
                    raise HTTPException(status_code=502, detail="Upstream gateway request failed.") from exc
                print(
                    f"Codex bridge upstream model={model} status={upstream_response.status_code} "
                    f"elapsed_ms={(time.perf_counter() - upstream_started) * 1000:.0f} "
                    f"attempt={conversion_attempt + 1} messages={len(request_payload['messages'])} "
                    f"body={upstream_response.text[:300].replace(chr(10), ' ')}",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    ledger_payload = upstream_response.json()
                except ValueError:
                    ledger_payload = None
                append_usage_event(
                    model=str(model), status=upstream_response.status_code,
                    payload=ledger_payload if isinstance(ledger_payload, Mapping) else None,
                    headers=upstream_response.headers,
                    elapsed_ms=(time.perf_counter() - upstream_started) * 1000,
                    error=upstream_response.text[:500] if upstream_response.status_code >= 400 else None,
                )
                if upstream_response.status_code >= 400:
                    raise HTTPException(status_code=upstream_response.status_code, detail=upstream_response.text[:1000])
                try:
                    upstream_payload = upstream_response.json()
                except (ValueError, json.JSONDecodeError) as exc:
                    # Some gateway replicas have returned an empty/non-JSON
                    # 2xx response under load.  Treat that as a recoverable
                    # upstream fault instead of leaking a FastAPI traceback
                    # that leaves the CLI waiting until its task timeout.
                    content_type = upstream_response.headers.get("content-type", "")
                    if content_type.casefold().startswith("text/event-stream"):
                        try:
                            upstream_payload = _chat_payload_from_sse(upstream_response.text)
                        except (TypeError, ValueError, json.JSONDecodeError) as sse_exc:
                            raise HTTPException(
                                status_code=502,
                                detail="Upstream gateway returned an invalid SSE response.",
                            ) from sse_exc
                    else:
                        print(
                        f"Codex bridge upstream invalid JSON model={model} "
                        f"status={upstream_response.status_code} "
                        f"bytes={len(upstream_response.content)} "
                        f"content_type={content_type!r}",
                        file=sys.stderr,
                        flush=True,
                        )
                        raise HTTPException(
                            status_code=502,
                            detail="Upstream gateway returned a non-JSON response.",
                        ) from exc
                try:
                    response = chat_to_response(
                        upstream_payload,
                        model=str(model),
                        restore_bird_mcp_calls=restore_bird_mcp_calls,
                        custom_tool_names=_custom_tool_names(source.get("tools")),
                    )
                    break
                except ValueError as exc:
                    shape = _response_shape(upstream_payload) if isinstance(upstream_payload, Mapping) else {"payload_type": type(upstream_payload).__name__}
                    print(
                        f"Codex upstream response conversion failed: {exc}; shape={json.dumps(shape, sort_keys=True)}",
                        file=sys.stderr,
                        flush=True,
                    )
                    if shape.get("finish_reason") == "content_filter":
                        # A provider refusal is a model-route outcome, not an
                        # outage. A 400 prevents Codex's internal 5xx retries.
                        raise HTTPException(status_code=400, detail="upstream_content_filter") from exc
                    if conversion_attempt == 0:
                        request_payload = _empty_response_retry_request(translated)
                        continue
                    raise HTTPException(status_code=400, detail="upstream_empty_response_after_protocol_retry") from exc
        if response is None:
            raise HTTPException(status_code=502, detail="Upstream gateway produced no response.")
        # Keep protocol diagnostics content-free: tool identifiers and output
        # prefixes distinguish a Codex/MCP dispatch mismatch from model latency
        # without persisting task schema or SQL evidence.
        response_tool_names = [
            str(item.get("name"))
            for item in response.get("output", [])
            if isinstance(item, Mapping)
            and item.get("type") in {"function_call", "custom_tool_call"}
        ]
        prior_tool_outputs = [
            {
                "call_id": str(item.get("call_id") or ""),
                "kind": _tool_output_kind(_content_text(item.get("output"))),
            }
            for item in source.get("input", [])
            if isinstance(item, Mapping) and item.get("type") in {"function_call_output", "custom_tool_call_output"}
        ] if isinstance(source.get("input"), Sequence) else []
        # Enough to diagnose the current dispatch transition without retaining
        # an ever-growing transcript of task evidence in local bridge logs.
        prior_tool_outputs = prior_tool_outputs[-4:]
        if debug_protocol and (response_tool_names or prior_tool_outputs):
            print(
                "Codex MCP dispatch diagnostic: "
                f"returned_tools={json.dumps(response_tool_names)} "
                f"prior_tool_outputs={json.dumps(prior_tool_outputs)}",
                file=sys.stderr,
                flush=True,
            )
        if debug_protocol and os.getenv("BIRD_CODEX_BRIDGE_DEBUG_CONTENT", "").strip().lower() in {"1", "true", "yes"}:
            # Explicit opt-in for isolated protocol probes only. Formal runs
            # leave this disabled so task evidence never enters bridge logs.
            custom_inputs = [
                str(item.get("input") or "")[:500]
                for item in response.get("output", [])
                if isinstance(item, Mapping) and item.get("type") == "custom_tool_call"
            ]
            prior_outputs = [
                _content_text(item.get("output"))[:1000]
                for item in source.get("input", [])
                if isinstance(item, Mapping)
                and item.get("type") in {"function_call_output", "custom_tool_call_output"}
            ][-2:]
            print(
                "Codex isolated-probe content diagnostic: "
                f"custom_inputs={json.dumps(custom_inputs)} "
                f"prior_outputs={json.dumps(prior_outputs)}",
                file=sys.stderr,
                flush=True,
            )
        if source.get("stream"):
            return StreamingResponse(_response_events(response), media_type="text/event-stream")
        return response

    return app


def _tool_output_kind(output: str) -> str:
    """Classify local tool feedback without writing task evidence to bridge logs."""

    normalized = output.lower()
    if "unsupported call" in normalized:
        return "unsupported_call"
    if "cancelled mcp tool call" in normalized or "canceled mcp tool call" in normalized:
        return "mcp_call_cancelled"
    if not normalized.strip():
        return "empty"
    return "present"


def _workspace_tool_output_count(input_value: Any) -> int:
    """Count completed local shell calls carried in a Responses history."""

    if not isinstance(input_value, Sequence) or isinstance(input_value, (str, bytes, bytearray)):
        return 0
    return sum(
        1
        for item in input_value
        if isinstance(item, Mapping) and item.get("type") in {"function_call_output", "custom_tool_call_output"}
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a localhost Codex Responses to OpenAI Chat bridge")
    parser.add_argument("--port", type=int, default=4017)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument(
        "--disable-bird-function-injection",
        action="store_true",
        help="Use text-only action-json transport instead of native BIRD MCP functions.",
    )
    parser.add_argument(
        "--restore-bird-mcp-calls",
        action="store_true",
        help="Qualify flat BIRD function replies as task-local Codex MCP calls.",
    )
    parser.add_argument(
        "--enable-workspace-tools",
        action="store_true",
        help="Advertise Codex's local shell for a non-BIRD isolated workspace evaluation.",
    )
    parser.add_argument(
        "--max-workspace-tool-calls",
        type=int,
        default=0,
        help="Optional hard cap for local workspace shell calls; zero disables the cap.",
    )
    args = parser.parse_args()
    api_base = os.getenv("BIRD_API_BASE", "").strip()
    api_key = os.getenv("BIRD_API_KEY", "").strip()
    if not api_base or not api_key:
        raise SystemExit("Set BIRD_API_BASE and BIRD_API_KEY before starting the bridge.")
    uvicorn.run(
        create_app(
            upstream_base=api_base,
            api_key=api_key,
            allowed_models=args.models,
            inject_bird_functions=not args.disable_bird_function_injection,
            restore_bird_mcp_calls=args.restore_bird_mcp_calls,
            enable_workspace_tools=args.enable_workspace_tools,
            max_workspace_tool_calls=args.max_workspace_tool_calls,
        ),
        host="127.0.0.1",
        port=args.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
