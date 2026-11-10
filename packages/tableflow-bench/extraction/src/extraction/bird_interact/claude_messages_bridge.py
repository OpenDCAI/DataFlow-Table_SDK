"""Local-only Anthropic Messages to OpenAI Chat Completions bridge.

Claude Code speaks the Anthropic Messages protocol even when the selected model
is exposed by a gateway only through OpenAI-compatible Chat Completions.  This
module is deliberately an evaluation transport adapter: it preserves model and
conversation content, never reads task files, and does not implement tools.
Both text-only and native-MCP evaluation paths use this bridge. Native MCP
calls are translated to ordinary OpenAI function calls; the evaluated CLI still
executes the tools locally through the task-scoped MCP server.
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

from .step_budget import StepBudgetRegistry, apply_final_phase_guidance, bearer_token
from .usage_ledger import append_usage_event


def _truthy_environment(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def apply_bird_action_transport_controls(
    payload: dict[str, Any], *, model: str
) -> dict[str, Any]:
    """Apply an opt-in, model-wide bound for one BIRD action decision.

    The action-json profile starts a fresh CLI process for each BIRD action.
    A provider that spends thousands of hidden reasoning tokens per tiny JSON
    action can turn an otherwise normal extraction into a multi-minute loop.
    These controls are enabled only by an explicit evaluation environment:
    they apply identically to Claude Code, Codex (via its bridge), and Our's
    structured-action request, while preserving the full action surface and
    every BIRD evidence/repair step.
    """
    configured = {
        item.strip().lower()
        for item in os.getenv("BIRD_DISABLE_REASONING_MODELS", "").split(",")
        if item.strip()
    }
    if _truthy_environment("BIRD_DISABLE_MODEL_REASONING") or model.lower() in configured:
        payload["enable_thinking"] = False

    raw_limit = os.getenv("BIRD_CLI_ACTION_MAX_TOKENS", "").strip()
    if raw_limit:
        try:
            limit = int(raw_limit)
        except ValueError:
            limit = 0
        if limit > 0:
            current = payload.get("max_tokens")
            payload["max_tokens"] = min(int(current), limit) if isinstance(current, int) else limit
    return payload


def _content_text(content: Any) -> str:
    """Flatten the text-only content shapes shared by both protocols."""

    if isinstance(content, str):
        return content
    # Codex Responses may send one text block directly rather than wrapping it
    # in an array. Treat this as the one-element form of the same protocol.
    if isinstance(content, Mapping):
        content = [content]
    if not isinstance(content, Sequence) or isinstance(content, (bytes, bytearray)):
        raise ValueError("Message content must be text or a sequence of text blocks.")
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, Mapping) and block.get("type", "text") in {
            "text",
            "input_text",
            "output_text",
        }:
            text = block.get("text")
            if not isinstance(text, str):
                raise ValueError("Text content blocks require a string text field.")
            parts.append(text)
        else:
            raise ValueError("This local bridge supports text messages only.")
    return "\n".join(part for part in parts if part)


def _tool_result_text(block: Mapping[str, Any]) -> str:
    """Flatten an Anthropic tool-result block without treating it as a prompt."""
    content = block.get("content")
    if isinstance(content, str):
        return content
    return _content_text(content or "")


def _messages_to_chat(source_messages: Sequence[Any]) -> list[dict[str, Any]]:
    """Translate text, tool-use and tool-result message history losslessly."""
    translated: list[dict[str, Any]] = []
    for source in source_messages:
        if not isinstance(source, Mapping):
            raise ValueError("Each message must be an object.")
        role = source.get("role")
        # Claude Code's beta endpoint can replay locally executed shell calls
        # as OpenAI-style tool messages. Preserve that history here; a later
        # provider-specific pass can fold it into user/assistant text when
        # the upstream gateway does not accept the tool role.
        if role == "tool":
            translated.append(
                {
                    "role": "tool",
                    "tool_call_id": str(source.get("tool_call_id") or source.get("id") or "local_tool"),
                    "content": _content_text(source.get("content") or ""),
                }
            )
            continue
        if role not in {"system", "developer", "user", "assistant"}:
            raise ValueError("Unsupported message role.")
        if role == "developer":
            role = "system"
        content = source.get("content")
        if isinstance(content, str):
            translated.append({"role": str(role), "content": content})
            continue
        if not isinstance(content, Sequence) or isinstance(content, (bytes, bytearray)):
            raise ValueError("Message content must be text or blocks.")

        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        tool_results: list[dict[str, Any]] = []
        for block in content:
            if isinstance(block, str):
                text_parts.append(block)
                continue
            if not isinstance(block, Mapping):
                raise ValueError("Message content blocks must be objects.")
            block_type = block.get("type", "text")
            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str):
                    raise ValueError("Text content blocks require a string text field.")
                text_parts.append(text)
            elif block_type == "tool_use":
                name = block.get("name")
                call_id = block.get("id")
                if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id:
                    raise ValueError("Tool-use blocks require id and name.")
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                        },
                    }
                )
            elif block_type == "tool_result":
                call_id = block.get("tool_use_id")
                if not isinstance(call_id, str) or not call_id:
                    raise ValueError("Tool-result blocks require tool_use_id.")
                tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": _tool_result_text(block),
                    }
                )
            else:
                raise ValueError(f"Unsupported Anthropic content block: {block_type!r}.")
        if tool_results:
            # Anthropic sends tool results in a user message. OpenAI requires
            # them as individual tool-role messages after the assistant call.
            if text_parts:
                translated.append({"role": "user", "content": "\n".join(text_parts)})
            translated.extend(tool_results)
        else:
            message: dict[str, Any] = {"role": str(role), "content": "\n".join(text_parts) or None}
            if tool_calls:
                message["tool_calls"] = tool_calls
            translated.append(message)
    return translated


def _has_terminal_submission(source_messages: Any) -> bool:
    """Detect the MCP result after the official scorer already accepted SQL.

    Once ``submit_sql`` returns ``terminal_reason=submitted``, the BIRD runner
    has a durable official result and starts any follow-up phase itself. A
    further model completion cannot affect the score, so the bridge may close
    this CLI phase without exposing another model call to transient gateway
    retries.
    """
    if not isinstance(source_messages, Sequence) or isinstance(source_messages, (str, bytes, bytearray)):
        return False
    for message in reversed(source_messages):
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        blocks = content if isinstance(content, Sequence) and not isinstance(content, (str, bytes, bytearray)) else []
        for block in blocks:
            if not isinstance(block, Mapping) or block.get("type") != "tool_result":
                continue
            try:
                raw = _tool_result_text(block)
                parsed = json.loads(raw)
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            if isinstance(parsed, Mapping) and parsed.get("terminal_reason") == "submitted":
                return True
    return False


def _fold_system_into_user(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adapt gateways that accept only user and assistant conversation roles.

    The original system text is retained verbatim and prepended to the first
    user turn. This is enabled only for a provider route that explicitly
    advertises a user/assistant-only chat contract.
    """

    system_parts = [str(message.get("content") or "") for message in messages if message.get("role") == "system"]
    prefix = "\n\n".join(part for part in system_parts if part)
    folded: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            continue
        if role == "tool":
            # Retain the call ID and result as ordinary user context. This is
            # equivalent to a tool-result turn for a gateway that cannot
            # represent OpenAI's dedicated ``tool`` role.
            folded.append(
                {
                    "role": "user",
                    "content": "Tool result (call {0}):\n{1}".format(
                        message.get("tool_call_id") or "unknown",
                        str(message.get("content") or ""),
                    ),
                }
            )
            continue
        if role == "assistant" and message.get("tool_calls"):
            # The next user turn contains the corresponding result. Keep a
            # textual trace of the requested call without sending unsupported
            # Chat-Completions tool-call fields to the restricted gateway.
            rendered_calls = json.dumps(message["tool_calls"], ensure_ascii=False)
            content = str(message.get("content") or "")
            folded.append(
                {
                    "role": "assistant",
                    "content": (content + "\n\nRequested tool call:\n" + rendered_calls).strip(),
                }
            )
            continue
        folded.append(dict(message))
    if not prefix:
        return folded
    for message in folded:
        if message.get("role") == "user":
            message["content"] = f"{prefix}\n\n{str(message.get('content') or '')}".rstrip()
            return folded
    return [{"role": "user", "content": prefix}, *folded]


def _terminal_messages_response(*, model: str) -> dict[str, Any]:
    """Return the protocol completion required after a scored MCP submission."""
    return {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "Submission recorded."}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def _step_budget_exhausted_response(*, model: str) -> dict[str, Any]:
    response = _terminal_messages_response(model=model)
    response["content"] = [
        {
            "type": "text",
            "text": (
                "The evaluation model-step budget is exhausted. Stop using tools and finish now; "
                "the evaluator will preserve and validate the current workspace state."
            ),
        }
    ]
    return response


async def _message_events(response: Mapping[str, Any]) -> AsyncIterator[str]:
    """Emit the Anthropic Messages SSE lifecycle consumed by Claude Code."""

    def event(name: str, data: Mapping[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps(data)}\n\n"

    start = dict(response)
    blocks = list(start.pop("content", []))
    stop_reason = start.get("stop_reason")
    usage = dict(start.get("usage") or {})
    start["content"] = []
    start["stop_reason"] = None
    start["usage"] = {"input_tokens": int(usage.get("input_tokens") or 0), "output_tokens": 0}
    yield event("message_start", {"type": "message_start", "message": start})
    for index, block in enumerate(blocks):
        block_type = block.get("type")
        if block_type == "text":
            empty = {"type": "text", "text": ""}
            yield event("content_block_start", {"type": "content_block_start", "index": index, "content_block": empty})
            yield event(
                "content_block_delta",
                {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": str(block.get("text") or "")}},
            )
        elif block_type == "tool_use":
            empty = {"type": "tool_use", "id": block.get("id"), "name": block.get("name"), "input": {}}
            yield event("content_block_start", {"type": "content_block_start", "index": index, "content_block": empty})
            yield event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {})},
                },
            )
        else:
            continue
        yield event("content_block_stop", {"type": "content_block_stop", "index": index})
    yield event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": response.get("stop_sequence")},
            "usage": {"output_tokens": int(usage.get("output_tokens") or 0)},
        },
    )
    yield event("message_stop", {"type": "message_stop"})


def messages_to_chat(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Convert one Anthropic Messages request without changing its text."""

    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError("Messages requests require a model.")
    max_tokens = payload.get("max_tokens")
    if not isinstance(max_tokens, int) or max_tokens <= 0:
        raise ValueError("Messages requests require a positive integer max_tokens.")

    messages: list[dict[str, str]] = []
    system = payload.get("system")
    if system:
        messages.append({"role": "system", "content": _content_text(system)})
    source_messages = payload.get("messages")
    if not isinstance(source_messages, Sequence):
        raise ValueError("Messages requests require a messages array.")
    messages.extend(_messages_to_chat(source_messages))
    if not messages:
        raise ValueError("Messages requests require at least one message.")
    if _truthy_environment("TABLEFLOW_CHAT_USER_ASSISTANT_ONLY"):
        messages = _fold_system_into_user(messages)

    translated: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": False,
    }
    for source, target in (("temperature", "temperature"), ("top_p", "top_p")):
        value = payload.get(source)
        if isinstance(value, (int, float)):
            translated[target] = value
    stop_sequences = payload.get("stop_sequences")
    if isinstance(stop_sequences, Sequence) and not isinstance(stop_sequences, str):
        translated["stop"] = list(stop_sequences)
    tools = payload.get("tools")
    if tools:
        if not isinstance(tools, Sequence) or isinstance(tools, (str, bytes, bytearray)):
            raise ValueError("Tools must be an array.")
        chat_tools: list[dict[str, Any]] = []
        for tool in tools:
            if not isinstance(tool, Mapping):
                raise ValueError("Tool definitions must be objects.")
            name = tool.get("name")
            schema = tool.get("input_schema")
            if not isinstance(name, str) or not name or not isinstance(schema, Mapping):
                raise ValueError("Anthropic tools require name and input_schema.")
            chat_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": str(tool.get("description") or ""),
                        "parameters": dict(schema),
                    },
                }
            )
        translated["tools"] = chat_tools
    return apply_bird_action_transport_controls(translated, model=model)


def chat_to_messages(payload: Mapping[str, Any], *, model: str) -> dict[str, Any]:
    """Wrap a Chat Completions text result in the Anthropic response shape."""

    choices = payload.get("choices")
    if not isinstance(choices, Sequence) or not choices or not isinstance(choices[0], Mapping):
        raise ValueError("Upstream Chat Completions response did not include a choice.")
    message = choices[0].get("message")
    if not isinstance(message, Mapping):
        raise ValueError("Upstream Chat Completions response did not include message content.")
    content = message.get("content")
    blocks: list[dict[str, Any]] = []
    if isinstance(content, str) and content:
        blocks.append({"type": "text", "text": content})
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, Sequence) and not isinstance(tool_calls, (str, bytes, bytearray)):
        for call in tool_calls:
            function = call.get("function") if isinstance(call, Mapping) else None
            if not isinstance(function, Mapping):
                continue
            name = function.get("name")
            call_id = call.get("id") if isinstance(call, Mapping) else None
            if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id:
                continue
            raw_arguments = function.get("arguments")
            try:
                arguments = json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
            except json.JSONDecodeError:
                arguments = {}
            blocks.append({"type": "tool_use", "id": call_id, "name": name, "input": arguments or {}})
    if not blocks:
        raise ValueError("Upstream Chat Completions response contained no text or tool call.")
    usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
    input_tokens = int(usage.get("prompt_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or 0)
    finish_reason = choices[0].get("finish_reason")
    return {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": "tool_use" if any(block["type"] == "tool_use" for block in blocks) else ("max_tokens" if finish_reason == "length" else "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


def create_app(*, upstream_base: str, api_key: str, allowed_models: Sequence[str],
               finalization_kind: str = 'workspace') -> FastAPI:
    """Create a localhost-only bridge application for an explicit model allowlist."""

    upstream = upstream_base.rstrip("/")
    if upstream.lower().endswith("/v1"):
        upstream = upstream[:-3]
    models = tuple(dict.fromkeys(model for model in allowed_models if model))
    if not models:
        raise ValueError("Provide at least one allowed model.")
    if finalization_kind not in {'workspace', 'response'}:
        raise ValueError('Unknown finalization contract.')
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    budgets = StepBudgetRegistry()

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": model, "object": "model"} for model in models]}

    @app.get("/v1/tableflow/budget")
    async def budget_status(request: Request) -> dict[str, Any]:
        token = bearer_token(request.headers.get("authorization")) or request.headers.get("x-api-key")
        return budgets.status(token)

    @app.post("/v1/messages")
    async def messages(request: Request) -> Any:
        source = await request.json()
        if not isinstance(source, Mapping):
            raise HTTPException(status_code=400, detail="Messages body must be an object.")
        model = source.get("model")
        if model not in models:
            raise HTTPException(status_code=400, detail="Requested model is not enabled on this bridge.")
        if _has_terminal_submission(source.get("messages")):
            terminal = _terminal_messages_response(model=str(model))
            return StreamingResponse(_message_events(terminal), media_type="text/event-stream") if source.get("stream") else terminal
        # Claude Code sends Anthropic credentials as x-api-key; direct bridge
        # probes and some SDK versions use Authorization: Bearer instead.
        token = bearer_token(request.headers.get("authorization")) or request.headers.get("x-api-key")
        budget = budgets.reserve(token)
        if budget and not budget["allowed"]:
            terminal = _step_budget_exhausted_response(model=str(model))
            return StreamingResponse(_message_events(terminal), media_type="text/event-stream") if source.get("stream") else terminal
        try:
            translated = messages_to_chat(source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        apply_final_phase_guidance(translated, budget, finalization_kind=finalization_kind)
        upstream_started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                response = await client.post(
                    f"{upstream}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=translated,
                )
        except httpx.HTTPError as exc:
            append_usage_event(
                model=str(model), status="network_error",
                elapsed_ms=(time.perf_counter() - upstream_started) * 1000, error=str(exc),
            )
            print(
                f"Claude bridge upstream error model={model} "
                f"elapsed_ms={(time.perf_counter() - upstream_started) * 1000:.0f}",
                file=sys.stderr,
                flush=True,
            )
            raise HTTPException(status_code=502, detail="Upstream gateway request failed.") from exc
        requested_tools = source.get("tools")
        requested_tool_count = (
            len(requested_tools)
            if isinstance(requested_tools, Sequence)
            and not isinstance(requested_tools, (str, bytes, bytearray))
            else 0
        )
        if response.status_code >= 400:
            try:
                error_payload = response.json()
            except ValueError:
                error_payload = None
            append_usage_event(
                model=str(model), status=response.status_code,
                payload=error_payload if isinstance(error_payload, Mapping) else None,
                headers=response.headers,
                elapsed_ms=(time.perf_counter() - upstream_started) * 1000,
                error=response.text[:500],
            )
            print(
                f"Claude bridge upstream model={model} status={response.status_code} "
                f"elapsed_ms={(time.perf_counter() - upstream_started) * 1000:.0f} "
                f"messages={len(translated['messages'])} requested_tools={requested_tool_count} "
                f"returned_tool_calls=0 stream={bool(source.get('stream'))} "
                f"body={response.text[:300].replace(chr(10), ' ')}",
                file=sys.stderr,
                flush=True,
            )
            raise HTTPException(status_code=response.status_code, detail=response.text[:1000])
        try:
            upstream_payload = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=502, detail="Upstream gateway returned a non-JSON response.") from exc
        append_usage_event(
            model=str(model), status=response.status_code, payload=upstream_payload,
            headers=response.headers,
            elapsed_ms=(time.perf_counter() - upstream_started) * 1000,
        )
        message = (
            upstream_payload.get("choices", [{}])[0].get("message", {})
            if isinstance(upstream_payload, Mapping)
            and isinstance(upstream_payload.get("choices"), Sequence)
            and upstream_payload.get("choices")
            and isinstance(upstream_payload["choices"][0], Mapping)
            else {}
        )
        returned_tool_calls = message.get("tool_calls") if isinstance(message, Mapping) else None
        returned_tool_count = (
            len(returned_tool_calls)
            if isinstance(returned_tool_calls, Sequence)
            and not isinstance(returned_tool_calls, (str, bytes, bytearray))
            else 0
        )
        print(
            f"Claude bridge upstream model={model} status={response.status_code} "
            f"elapsed_ms={(time.perf_counter() - upstream_started) * 1000:.0f} "
            f"messages={len(translated['messages'])} requested_tools={requested_tool_count} "
            f"returned_tool_calls={returned_tool_count} stream={bool(source.get('stream'))}",
            file=sys.stderr,
            flush=True,
        )
        try:
            result = chat_to_messages(upstream_payload, model=str(model))
            return StreamingResponse(_message_events(result), media_type="text/event-stream") if source.get("stream") else result
        except ValueError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a localhost Claude Messages to OpenAI Chat bridge")
    parser.add_argument("--port", type=int, default=4015)
    parser.add_argument("--models", nargs="+", required=True)
    args = parser.parse_args()
    api_base = os.getenv("BIRD_API_BASE", "").strip()
    api_key = os.getenv("BIRD_API_KEY", "").strip()
    if not api_base or not api_key:
        raise SystemExit("Set BIRD_API_BASE and BIRD_API_KEY before starting the bridge.")
    uvicorn.run(
        create_app(upstream_base=api_base, api_key=api_key, allowed_models=args.models),
        host="127.0.0.1",
        port=args.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
