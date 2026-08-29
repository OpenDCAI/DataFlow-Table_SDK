"""Small local Responses-to-Chat adapter for the evaluation Codex process.

The evaluation gateway exposes `/v1/chat/completions`, while Codex 0.147
speaks `/v1/responses`. This adapter is benchmark-only and never changes the
SDK or the user's global Codex configuration.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import requests


_USAGE_LOCK = threading.Lock()


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text(item.get("text", item.get("content", "")) if isinstance(item, dict) else item) for item in content)
    if isinstance(content, dict):
        return _text(content.get("text", content.get("content", "")))
    return str(content or "")


def to_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    value = payload.get("input", payload.get("messages", ""))
    if isinstance(value, str):
        value = [{"role": "user", "content": value}]
    messages: list[dict[str, Any]] = []
    instructions = _text(payload.get("instructions", ""))
    if instructions:
        messages.append({"role": "system", "content": instructions})
    for item in value or []:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "")
        if item_type in {"function_call", "custom_tool_call"}:
            arguments = item.get("arguments", item.get("input", "{}"))
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False)
            messages.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": str(item.get("call_id") or item.get("id") or ""),
                            "type": "function",
                            "function": {"name": str(item.get("name") or ""), "arguments": arguments},
                        }
                    ],
                }
            )
            continue
        if item_type in {"function_call_output", "custom_tool_call_output"}:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(item.get("call_id") or ""),
                    "content": _text(item.get("output", item.get("content", ""))),
                }
            )
            continue
        role = str(item.get("role", "user"))
        content = _text(item.get("content", item.get("input", "")))
        if content:
            messages.append({"role": role if role in {"system", "user", "assistant"} else "user", "content": content})
    return messages or [{"role": "user", "content": ""}]


def to_chat_tools(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    tools: list[dict[str, Any]] = []
    source_types: dict[str, str] = {}
    for item in payload.get("tools") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or (item.get("function") or {}).get("name") or "")
        if not name:
            continue
        source_type = str(item.get("type") or "function")
        source_types[name] = source_type
        function = item.get("function") if isinstance(item.get("function"), dict) else item
        parameters = function.get("parameters")
        if not isinstance(parameters, dict):
            parameters = {
                "type": "object",
                "properties": {"input": {"type": "string", "description": "Raw tool input"}},
                "required": ["input"],
                "additionalProperties": False,
            }
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(function.get("description") or ""),
                    "parameters": parameters,
                },
            }
        )
    return tools, source_types


def _normalized_usage(chat_usage: dict[str, Any]) -> dict[str, int]:
    """Normalize gateway Chat Completions usage for billing and Codex."""
    prompt_key = "prompt_tokens" if "prompt_tokens" in chat_usage else "input_tokens"
    completion_key = "completion_tokens" if "completion_tokens" in chat_usage else "output_tokens"
    prompt_tokens = int(chat_usage.get(prompt_key, 0) or 0)
    output_tokens = int(chat_usage.get(completion_key, 0) or 0)
    prompt_details = chat_usage.get("prompt_tokens_details") if isinstance(chat_usage.get("prompt_tokens_details"), dict) else {}
    cache_read = int(chat_usage.get("cache_read_input_tokens", chat_usage.get("cache_read_tokens", prompt_details.get("cached_tokens", 0))) or 0)
    cache_write = int(chat_usage.get("cache_creation_input_tokens", chat_usage.get("cache_write_input_tokens", prompt_details.get("cache_write_tokens", 0))) or 0)
    # This gateway reports the billable prompt count separately from its
    # cache-read counter.  In particular, cached_tokens may exceed
    # prompt_tokens because it describes a reusable prefix, so subtracting it
    # would incorrectly turn real prompts into zero input tokens.
    input_tokens = max(0, prompt_tokens)
    total_tokens = int(chat_usage.get("total_tokens", 0) or 0) or input_tokens + output_tokens + cache_read + cache_write
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
        "total_tokens": total_tokens,
    }


def _task_id(payload: dict[str, Any]) -> str:
    text = "\n".join(_text(message.get("content")) for message in to_messages(payload))
    match = re.search(r"Table directory:\s*(\S+)", text)
    return Path(match.group(1).rstrip("/\\")).name if match else ""


def _experiment_key(payload: dict[str, Any]) -> str:
    text = "\n".join(_text(message.get("content")) for message in to_messages(payload))
    match = re.search(r"Benchmark experiment:\s*(\S+)", text)
    return match.group(1) if match else ""


def _record_usage(payload: dict[str, Any], model: str, usage: dict[str, Any], *, upstream_usage: dict[str, Any] | None = None, status: str = "completed", error: str | None = None) -> None:
    path = os.environ.get("TABLE_PROXY_USAGE_FILE")
    if not path:
        return
    record = {
        "timestamp": time.time(),
        "request_id": "req_" + uuid.uuid4().hex,
        "task_id": _task_id(payload),
        "experiment_key": _experiment_key(payload),
        "model": model,
        "status": status,
        "usage": usage,
    }
    if upstream_usage is not None:
        record["upstream_usage"] = upstream_usage
    if error:
        record["error"] = error[:500]
    usage_path = Path(path)
    usage_path.parent.mkdir(parents=True, exist_ok=True)
    with _USAGE_LOCK, usage_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()


def to_response(chat: dict[str, Any], model: str, source_tool_types: dict[str, str] | None = None) -> dict[str, Any]:
    choice = (chat.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    text = _text(message.get("content", ""))
    usage = _normalized_usage(chat.get("usage") or {})
    response_id = "resp_" + uuid.uuid4().hex
    output: list[dict[str, Any]] = []
    if text:
        output.append(
            {
                "id": "msg_" + uuid.uuid4().hex,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        )
    source_tool_types = source_tool_types or {}
    for call in message.get("tool_calls") or []:
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = str(function.get("name") or "")
        arguments = function.get("arguments") or "{}"
        call_id = str(call.get("id") or "call_" + uuid.uuid4().hex)
        if source_tool_types.get(name) == "custom":
            raw_input = arguments
            try:
                decoded = json.loads(arguments)
                if isinstance(decoded, dict) and isinstance(decoded.get("input"), str):
                    raw_input = decoded["input"]
            except (TypeError, ValueError):
                pass
            output.append(
                {
                    "id": "ctc_" + uuid.uuid4().hex,
                    "type": "custom_tool_call",
                    "status": "completed",
                    "call_id": call_id,
                    "name": name,
                    "input": raw_input,
                }
            )
        else:
            output.append(
                {
                    "id": "fc_" + uuid.uuid4().hex,
                    "type": "function_call",
                    "status": "completed",
                    "call_id": call_id,
                    "name": name,
                    "arguments": str(arguments),
                }
            )
    if not output:
        output.append(
            {
                "id": "msg_" + uuid.uuid4().hex,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "", "annotations": []}],
            }
        )
    return {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": output,
        "output_text": text,
        "usage": {
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
            "cache_read_input_tokens": usage["cache_read_input_tokens"],
            "cache_creation_input_tokens": usage["cache_creation_input_tokens"],
            "total_tokens": usage["total_tokens"],
            "input_tokens_details": {"cached_tokens": usage["cache_read_input_tokens"]},
        },
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        return

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._do_post()
        except Exception as exc:
            detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            error_path = os.environ.get("TABLE_PROXY_ERROR_FILE")
            if error_path:
                path = Path(error_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                with _USAGE_LOCK, path.open("a", encoding="utf-8") as handle:
                    handle.write(detail + "\n")
            try:
                encoded = json.dumps({"error": {"type": "proxy_error", "message": str(exc)}}).encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
            except Exception:
                pass

    def _do_post(self) -> None:
        if self.path.rstrip("/") != "/v1/responses":
            self.send_error(404)
            return
        length = int(self.headers.get("content-length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        base = os.environ["TABLE_API_URL"].rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        headers = {"Authorization": f"Bearer {os.environ['TABLE_API_KEY']}", "Content-Type": "application/json"}
        tools, source_tool_types = to_chat_tools(payload)
        body = {
            "model": payload.get("model", "claude-sonnet-5"),
            "messages": to_messages(payload),
            "max_tokens": payload.get("max_output_tokens", 4096),
            "temperature": payload.get("temperature", 0),
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        debug_path = os.environ.get("TABLE_PROXY_REQUEST_DEBUG")
        if debug_path:
            debug = {
                "input_types": [item.get("type", "message") for item in payload.get("input", []) if isinstance(item, dict)],
                "tools": payload.get("tools") or [],
                "chat_tools": tools,
            }
            Path(debug_path).write_text(json.dumps(debug, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            answer = requests.post(base + "/chat/completions", headers=headers, json=body, timeout=900)
            answer.raise_for_status()
            chat = answer.json()
            response = to_response(chat, str(body["model"]), source_tool_types)
            _record_usage(payload, str(body["model"]), response["usage"], upstream_usage=chat.get("usage") if isinstance(chat.get("usage"), dict) else {})
        except Exception as exc:
            _record_usage(payload, str(body["model"]), {}, status="error", error=f"{type(exc).__name__}: {exc}")
            raise
        if payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            events = [{"type": "response.created", "response": {key: value for key, value in response.items() if key not in {"output", "output_text"}}}]
            for output_index, item in enumerate(response["output"]):
                events.append({"type": "response.output_item.added", "item": item, "output_index": output_index})
                if item["type"] == "message":
                    part = item["content"][0]
                    events.extend(
                        [
                            {"type": "response.content_part.added", "part": part, "item_id": item["id"], "output_index": output_index, "content_index": 0},
                            {"type": "response.output_text.delta", "delta": part["text"], "item_id": item["id"], "output_index": output_index, "content_index": 0},
                            {"type": "response.output_text.done", "text": part["text"], "item_id": item["id"], "output_index": output_index, "content_index": 0},
                            {"type": "response.content_part.done", "part": part, "item_id": item["id"], "output_index": output_index, "content_index": 0},
                        ]
                    )
                elif item["type"] == "function_call":
                    events.append(
                        {
                            "type": "response.function_call_arguments.done",
                            "arguments": item["arguments"],
                            "name": item["name"],
                            "item_id": item["id"],
                            "output_index": output_index,
                        }
                    )
                events.append({"type": "response.output_item.done", "item": item, "output_index": output_index})
            events.append({"type": "response.completed", "response": response})
            for event in events:
                self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        encoded = json.dumps(response, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18765)
    args = parser.parse_args()
    if not os.environ.get("TABLE_API_URL") or not os.environ.get("TABLE_API_KEY"):
        parser.error("TABLE_API_URL and TABLE_API_KEY are required")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
