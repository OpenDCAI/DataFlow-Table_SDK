"""Small Anthropic Messages API proxy backed by an OpenAI-compatible endpoint.

This is a local development bridge for Claude Agent SDK / Claude Code SDK.
The SDK talks to this process with Anthropic-style ``/v1/messages`` requests;
the proxy forwards the model call to an OpenAI-compatible ``/chat/completions``
endpoint such as the project GPT-4.1 gateway.

It intentionally supports only the subset needed by TableFlow Chat:
messages, tools/function calls, streaming SSE, and count_tokens stubs.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urljoin, urlparse

import requests


_embedded_server: ThreadingHTTPServer | None = None
_embedded_lock = threading.Lock()
_request_trace: list[dict[str, Any]] = []
_request_trace_lock = threading.Lock()


def reset_request_trace() -> None:
    """Clear in-process proxy timings before a sequential benchmark case."""
    with _request_trace_lock:
        _request_trace.clear()


def drain_request_trace() -> list[dict[str, Any]]:
    """Return and clear timings captured by the embedded proxy."""
    with _request_trace_lock:
        rows = [dict(row) for row in _request_trace]
        _request_trace.clear()
    return rows


def _append_request_trace(row: dict[str, Any]) -> None:
    with _request_trace_lock:
        _request_trace.append(dict(row))


def _load_tableflow_config() -> None:
    try:
        import tableflow  # noqa: F401
    except Exception:
        pass


def _target_base_url() -> str:
    explicit = (
        os.getenv("TABLEFLOW_PROXY_OPENAI_API_BASE")
        or os.getenv("OPENAI_API_BASE")
        or os.getenv("EVAL_API_BASE")
        or ""
    ).rstrip("/")
    if explicit:
        return explicit
    from tableflow.core.config import get_openai_proxy_target_url

    return get_openai_proxy_target_url().rstrip("/")


def _target_api_key() -> str:
    explicit = (
        os.getenv("TABLEFLOW_PROXY_OPENAI_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("EVAL_API_KEY")
        or ""
    )
    if explicit:
        return explicit
    from tableflow.core.config import get_api_key

    return get_api_key()


def _target_model(default: str = "gpt-4.1") -> str:
    explicit = (
        os.getenv("OPENAI_TARGET_MODEL")
        or os.getenv("EXTRACTION_OPENAI_TARGET_MODEL")
        or os.getenv("TABLEFLOW_PROXY_OPENAI_MODEL")
        or default
    )
    if explicit != default or any(
        os.getenv(name)
        for name in (
            "TABLEFLOW_PROXY_OPENAI_MODEL",
            "OPENAI_TARGET_MODEL",
            "EXTRACTION_OPENAI_TARGET_MODEL",
        )
    ):
        return explicit
    # Try DF_MODEL and per-stage legacy env vars. If the resolved model is
    # non-claude (e.g. gpt-4.1), it is a valid OpenAI target. Claude model
    # names don't make sense for an OpenAI-compatible endpoint, so skip them.
    for name in ("DF_MODEL", "INSIGHT_SDK_MODEL", "DF_ROUTER_MODEL", "EXTRACTION_SDK_MODEL", "DF_PROCESSING_SDK_MODEL"):
        candidate = (os.getenv(name) or "").strip()
        if candidate and not candidate.lower().startswith("claude"):
            return candidate
    return default


def _target_max_tokens(requested: Any, default_cap: int = 4096) -> int:
    """Clamp Claude Code's large output budget for OpenAI-compatible gateways.

    Claude Code commonly requests 32k output tokens. Some OpenAI-compatible
    gateways reject that during channel selection even when the target model
    otherwise works. Keep a conservative default and allow deployments with a
    larger supported limit to override it explicitly.
    """
    try:
        cap = int(os.getenv("TABLEFLOW_PROXY_MAX_OUTPUT_TOKENS", str(default_cap)))
    except (TypeError, ValueError):
        cap = default_cap
    try:
        value = int(requested or cap)
    except (TypeError, ValueError):
        value = cap
    return max(1, min(value, max(1, cap)))


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _estimate_tokens(payload: Any) -> int:
    text = _json_dumps(payload)
    return max(1, len(text) // 4)


def _anthropic_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            parts.append(str(item))
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text", "")))
        elif kind == "tool_result":
            value = item.get("content", "")
            if isinstance(value, list):
                parts.append(_anthropic_text(value))
            else:
                parts.append(str(value))
    return "\n".join(part for part in parts if part)


def _anthropic_messages_to_openai(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "user")
        content = message.get("content", "")
        if isinstance(content, list):
            tool_results = [
                item
                for item in content
                if isinstance(item, dict) and item.get("type") == "tool_result"
            ]
            tool_uses = [
                item
                for item in content
                if isinstance(item, dict) and item.get("type") == "tool_use"
            ]
            text = _anthropic_text(
                [
                    item
                    for item in content
                    if not (isinstance(item, dict) and item.get("type") in {"tool_use", "tool_result"})
                ]
            )
            if tool_uses:
                converted.append(
                    {
                        "role": "assistant",
                        "content": text or None,
                        "tool_calls": [
                            {
                                "id": str(item.get("id") or f"toolu_{idx}"),
                                "type": "function",
                                "function": {
                                    "name": str(item.get("name") or ""),
                                    "arguments": _json_dumps(item.get("input") or {}),
                                },
                            }
                            for idx, item in enumerate(tool_uses)
                        ],
                    }
                )
            elif tool_results:
                for item in tool_results:
                    converted.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(item.get("tool_use_id") or ""),
                            "content": _anthropic_text(item.get("content", "")),
                        }
                    )
                if text:
                    converted.append({"role": role, "content": text})
            else:
                converted.append({"role": role, "content": text})
        else:
            converted.append({"role": role, "content": str(content)})
    return converted


def _system_to_openai(system: Any) -> list[dict[str, str]]:
    if not system:
        return []
    if isinstance(system, str):
        return [{"role": "system", "content": system}]
    if isinstance(system, list):
        text = _anthropic_text(system)
        return [{"role": "system", "content": text}] if text else []
    return [{"role": "system", "content": str(system)}]


def _tools_to_openai(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "")
        if not name:
            continue
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(tool.get("description") or ""),
                    "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
        )
    return converted


def _anthropic_response_from_openai(payload: dict[str, Any], openai_payload: dict[str, Any]) -> dict[str, Any]:
    choice = (openai_payload.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content_blocks: list[dict[str, Any]] = []
    text = message.get("content")
    if text:
        content_blocks.append({"type": "text", "text": str(text)})
    for idx, call in enumerate(message.get("tool_calls") or []):
        fn = call.get("function") or {}
        raw_args = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw_args)
        except Exception:
            args = {}
        content_blocks.append(
            {
                "type": "tool_use",
                "id": str(call.get("id") or f"toolu_{int(time.time() * 1000)}_{idx}"),
                "name": str(fn.get("name") or ""),
                "input": args,
            }
        )
    if not content_blocks:
        content_blocks.append({"type": "text", "text": ""})
    usage = openai_payload.get("usage") or {}
    finish_reason = str(choice.get("finish_reason") or "stop")
    stop_reason = "tool_use" if any(block.get("type") == "tool_use" for block in content_blocks) else "end_turn"
    if finish_reason == "length":
        stop_reason = "max_tokens"
    return {
        "id": str(openai_payload.get("id") or f"msg_{int(time.time() * 1000)}"),
        "type": "message",
        "role": "assistant",
        "model": str(payload.get("model") or "claude-proxy"),
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or _estimate_tokens(payload)),
            "output_tokens": int(usage.get("completion_tokens") or _estimate_tokens(content_blocks)),
        },
    }


def _to_sse_events(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    message_meta = {k: v for k, v in message.items() if k != "content"}
    message_meta["content"] = []
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": message_meta})
    ]
    for idx, block in enumerate(message.get("content") or []):
        kind = block.get("type")
        if kind == "tool_use":
            start_block = {
                "type": "tool_use",
                "id": block.get("id"),
                "name": block.get("name"),
                "input": {},
            }
            events.append(
                (
                    "content_block_start",
                    {"type": "content_block_start", "index": idx, "content_block": start_block},
                )
            )
            events.append(
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": _json_dumps(block.get("input") or {}),
                        },
                    },
                )
            )
        else:
            events.append(
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {"type": "text", "text": ""},
                    },
                )
            )
            text = str(block.get("text") or "")
            if text:
                events.append(
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": idx,
                            "delta": {"type": "text_delta", "text": text},
                        },
                    )
                )
        events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": message.get("stop_reason") or "end_turn",
                    "stop_sequence": None,
                },
                "usage": {"output_tokens": int((message.get("usage") or {}).get("output_tokens") or 1)},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return events


class ProxyHandler(BaseHTTPRequestHandler):
    server_version = "TableFlowOpenAIAnthropicProxy/0.1"

    def do_GET(self) -> None:  # noqa: N802
        self._send_json({"ok": True, "target_base_url": bool(_target_base_url()), "target_model": _target_model()})

    def do_HEAD(self) -> None:  # noqa: N802
        self.send_response(200)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = int(self.headers.get("content-length", "0") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
            path = urlparse(self.path).path
            if path.endswith("/messages/count_tokens"):
                self._send_json({"input_tokens": _estimate_tokens(payload)})
                return
            if path.endswith("/messages"):
                self._handle_messages(payload)
                return
            self._send_json({"error": {"type": "not_found", "message": path}}, status=404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._send_json({"error": {"type": type(exc).__name__, "message": str(exc)}}, status=500)

    def _handle_messages(self, payload: dict[str, Any]) -> None:
        started_at = time.time()
        started_perf = time.perf_counter()
        target_base = _target_base_url()
        target_key = _target_api_key()
        if not target_base or not target_key:
            self._send_json(
                {
                    "error": {
                        "type": "configuration_error",
                        "message": "Missing OPENAI_API_BASE/EVAL_API_BASE or OPENAI_API_KEY/EVAL_API_KEY for proxy target.",
                    }
                },
                status=500,
            )
            return
        openai_payload: dict[str, Any] = {
            "model": _target_model(),
            "messages": _system_to_openai(payload.get("system"))
            + _anthropic_messages_to_openai(payload.get("messages") or []),
            "temperature": payload.get("temperature", 0),
            "max_tokens": _target_max_tokens(payload.get("max_tokens")),
        }
        tools = _tools_to_openai(payload.get("tools"))
        if tools:
            openai_payload["tools"] = tools
            openai_payload["tool_choice"] = "auto"
        trace = {
            "request_index": 0,
            "started_at": round(started_at, 3),
            "model": _target_model(),
            "message_count": len(openai_payload.get("messages") or []),
            "tool_count": len(tools),
            "tool_result_count": sum(
                1 for message in (openai_payload.get("messages") or [])
                if message.get("role") == "tool"
            ),
            "request_chars": len(_json_dumps(openai_payload)),
        }
        try:
            response = requests.post(
                urljoin(target_base + "/", "chat/completions"),
                headers={"authorization": f"Bearer {target_key}", "content-type": "application/json"},
                json=openai_payload,
                timeout=int(os.getenv("TABLEFLOW_PROXY_TIMEOUT", "180")),
            )
        except Exception as exc:
            trace.update(
                {
                    "duration_ms": round((time.perf_counter() - started_perf) * 1000, 3),
                    "status": 0,
                    "error_type": type(exc).__name__,
                }
            )
            _append_request_trace(trace)
            raise
        trace["duration_ms"] = round((time.perf_counter() - started_perf) * 1000, 3)
        trace["status"] = response.status_code
        if response.status_code >= 400:
            _append_request_trace(trace)
            self._send_json(
                {
                    "error": {
                        "type": "upstream_error",
                        "status_code": response.status_code,
                        "message": response.text[:1000],
                    }
                },
                status=response.status_code,
            )
            return
        response_payload = response.json()
        message = _anthropic_response_from_openai(payload, response_payload)
        usage = response_payload.get("usage") or {}
        choice = (response_payload.get("choices") or [{}])[0]
        trace.update(
            {
                "input_tokens": int(usage.get("prompt_tokens") or 0),
                "output_tokens": int(usage.get("completion_tokens") or 0),
                "finish_reason": str(choice.get("finish_reason") or ""),
            }
        )
        _append_request_trace(trace)
        if payload.get("stream"):
            self._send_sse(_to_sse_events(message))
        else:
            self._send_json(message)

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"[proxy] {self.address_string()} {fmt % args}\n")

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        data = _json_dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_sse(self, events: list[tuple[str, dict[str, Any]]]) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()
        for event, payload in events:
            line = f"event: {event}\ndata: {_json_dumps(payload)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()
        self.close_connection = True


def _is_listening(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_local_proxy_running() -> bool:
    """Start an in-process proxy when Claude SDK targets an unavailable localhost URL.

    Returns True when this call starts the proxy and False when no local proxy
    is configured or another process is already serving it.
    """
    global _embedded_server

    anthropic_url = (
        os.getenv("ANTHROPIC_BASE_URL")
        or os.getenv("DF_API_URL")
        or ""
    ).strip()
    parsed = urlparse(anthropic_url)
    host = parsed.hostname or ""
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    connect_host = "127.0.0.1" if host in {"localhost", "::1"} else host
    if _is_listening(connect_host, port):
        return False
    if not _target_base_url() or not _target_api_key():
        raise RuntimeError(
            "Local Claude compatibility proxy is configured but its OpenAI "
            "target is missing. Set OPENAI_API_BASE and OPENAI_API_KEY."
        )

    with _embedded_lock:
        if _is_listening(connect_host, port):
            return False
        if _embedded_server is not None:
            return False
        try:
            server = ThreadingHTTPServer((connect_host, port), ProxyHandler)
        except OSError:
            if _is_listening(connect_host, port):
                return False
            raise
        thread = threading.Thread(
            target=server.serve_forever,
            name="tableflow-openai-anthropic-proxy",
            daemon=True,
        )
        thread.start()
        _embedded_server = server
    return True


def main() -> None:
    _load_tableflow_config()
    parser = argparse.ArgumentParser(description="Run a local Anthropic-to-OpenAI proxy for TableFlow.")
    parser.add_argument("--host", default=os.getenv("TABLEFLOW_PROXY_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("TABLEFLOW_PROXY_PORT", "18080")))
    args = parser.parse_args()
    if not _target_base_url() or not _target_api_key():
        raise SystemExit("Missing proxy target config: set OPENAI_API_BASE/EVAL_API_BASE and OPENAI_API_KEY/EVAL_API_KEY.")
    server = ThreadingHTTPServer((args.host, args.port), ProxyHandler)
    print(f"TableFlow proxy listening on http://{args.host}:{args.port} -> {_target_base_url()} ({_target_model()})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
