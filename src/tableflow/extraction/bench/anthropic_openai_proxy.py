"""Local Anthropic-compatible proxy for OpenAI-compatible gateways."""

from __future__ import annotations

import json
import threading
from contextlib import AbstractContextManager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional

import requests


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")
    parts: List[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "\n".join(parts)


def _anthropic_to_openai_messages(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    system_text = _text_from_content(payload.get("system") or [])
    if system_text:
        messages.append({"role": "system", "content": system_text})

    for msg in payload.get("messages") or []:
        role = msg.get("role") or "user"
        content = msg.get("content") or []
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue

        text_parts: List[str] = []
        tool_calls: List[Dict[str, Any]] = []
        tool_results: List[Dict[str, Any]] = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            typ = block.get("type")
            if typ == "text":
                text_parts.append(str(block.get("text") or ""))
            elif typ == "tool_use":
                tool_calls.append(
                    {
                        "id": str(block.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                        },
                    }
                )
            elif typ == "tool_result":
                tool_results.append(block)

        if role == "assistant" and tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": "\n".join(text_parts) or None,
                    "tool_calls": tool_calls,
                }
            )
        elif text_parts:
            messages.append({"role": role, "content": "\n".join(text_parts)})

        for block in tool_results:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(block.get("tool_use_id") or ""),
                    "content": json.dumps(block.get("content"), ensure_ascii=False, default=str),
                }
            )
    return messages


def _anthropic_tools(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = []
    for item in payload.get("tools") or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": str(item.get("name")),
                    "description": str(item.get("description") or ""),
                    "parameters": item.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
        )
    return tools


def _message_stats(payload: Dict[str, Any], openai_messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    text_chars = 0
    tool_result_count = 0
    tool_use_count = 0
    for msg in payload.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            text_chars += len(content)
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            typ = block.get("type")
            if typ == "text":
                text_chars += len(str(block.get("text") or ""))
            elif typ == "tool_result":
                tool_result_count += 1
                text_chars += len(json.dumps(block.get("content"), ensure_ascii=False, default=str))
            elif typ == "tool_use":
                tool_use_count += 1
                text_chars += len(json.dumps(block.get("input"), ensure_ascii=False, default=str))
    system_chars = len(_text_from_content(payload.get("system") or []))
    return {
        "anthropic_message_count": len(payload.get("messages") or []),
        "openai_message_count": len(openai_messages),
        "system_chars": system_chars,
        "message_text_chars": text_chars,
        "anthropic_tool_count": len(payload.get("tools") or []),
        "tool_result_count": tool_result_count,
        "tool_use_count": tool_use_count,
    }


def _anthropic_response(payload: Dict[str, Any], model_name: str) -> Dict[str, Any]:
    choice = (payload.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content: List[Dict[str, Any]] = []
    if message.get("content"):
        content.append({"type": "text", "text": str(message.get("content"))})
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except Exception:
            args = {}
        content.append(
            {
                "type": "tool_use",
                "id": str(call.get("id") or ""),
                "name": str(fn.get("name") or ""),
                "input": args,
            }
        )
    usage = payload.get("usage") or {}
    finish_reason = choice.get("finish_reason")
    return {
        "id": str(payload.get("id") or "msg_openai_proxy"),
        "type": "message",
        "role": "assistant",
        "model": model_name,
        "content": content or [{"type": "text", "text": ""}],
        "stop_reason": "tool_use" if finish_reason == "tool_calls" else "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def _zero_usage_response(text: str, model_name: str) -> Dict[str, Any]:
    return {
        "id": "msg_proxy_short_circuit",
        "type": "message",
        "role": "assistant",
        "model": model_name,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def _should_short_circuit(payload: Dict[str, Any]) -> str:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if "Generate a concise, sentence-case title" in text:
        return "SQL extraction"
    if "The following skills are available for use with the Skill tool" in text:
        return "OK"
    return ""


class AnthropicOpenAIProxy(AbstractContextManager["AnthropicOpenAIProxy"]):
    def __init__(
        self,
        *,
        api_base: str,
        api_key: str,
        target_model: str = "gpt-4.1",
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self.target_model = target_model
        self.host = host
        self.port = port
        self._server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.request_log: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("proxy is not started")
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> "AnthropicOpenAIProxy":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length", "0") or 0)
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    shortcut = _should_short_circuit(payload)
                    if shortcut:
                        self._write_json(_zero_usage_response(shortcut, outer.target_model))
                        return
                    openai_messages = _anthropic_to_openai_messages(payload)
                    request_payload: Dict[str, Any] = {
                        "model": outer.target_model,
                        "messages": openai_messages,
                        "temperature": 0,
                        "max_tokens": int(payload.get("max_tokens") or 1200),
                    }
                    tools = _anthropic_tools(payload)
                    if tools:
                        request_payload["tools"] = tools
                    stats = _message_stats(payload, openai_messages)
                    response = requests.post(
                        outer.api_base + "/chat/completions",
                        headers={
                            "Authorization": f"Bearer {outer.api_key}",
                            "Content-Type": "application/json",
                        },
                        json=request_payload,
                        timeout=120,
                    )
                    if response.status_code >= 400:
                        outer.record_request(
                            {
                                **stats,
                                "status": response.status_code,
                                "input_tokens": 0,
                                "output_tokens": 0,
                                "total_tokens": 0,
                                "error": response.text[:300],
                            }
                        )
                        self._write_json(
                            {
                                "type": "error",
                                "error": {
                                    "type": "api_error",
                                    "message": response.text[:1000],
                                },
                            },
                            status=response.status_code,
                        )
                        return
                    response_payload = response.json()
                    usage = response_payload.get("usage") or {}
                    outer.record_request(
                        {
                            **stats,
                            "status": response.status_code,
                            "input_tokens": int(usage.get("prompt_tokens") or 0),
                            "output_tokens": int(usage.get("completion_tokens") or 0),
                            "total_tokens": int(usage.get("total_tokens") or 0)
                            or int(usage.get("prompt_tokens") or 0)
                            + int(usage.get("completion_tokens") or 0),
                            "finish_reason": (
                                (response_payload.get("choices") or [{}])[0].get("finish_reason")
                            ),
                        }
                    )
                    self._write_json(_anthropic_response(response_payload, outer.target_model))
                except Exception as exc:
                    self._write_json(
                        {"type": "error", "error": {"type": "proxy_error", "message": str(exc)}},
                        status=500,
                    )

            def _write_json(self, payload: Dict[str, Any], status: int = 200) -> None:
                data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: Any) -> None:
                return

        self._server = HTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def record_request(self, row: Dict[str, Any]) -> None:
        with self._lock:
            row = dict(row)
            row["request_index"] = len(self.request_log)
            self.request_log.append(row)

    def log_index(self) -> int:
        with self._lock:
            return len(self.request_log)

    def log_slice(self, start: int) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self.request_log[start:]]

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
