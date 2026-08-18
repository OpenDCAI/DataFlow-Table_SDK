from __future__ import annotations

import copy
import gzip
import json
import threading
from contextlib import AbstractContextManager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import requests


class StreamBridge(AbstractContextManager["StreamBridge"]):
    """Convert non-stream provider responses into protocol-correct SSE streams."""

    def __init__(self, upstream_base_url: str, *, host: str = "127.0.0.1", port: int = 0) -> None:
        self.upstream_base_url = upstream_base_url.rstrip("/")
        self.host = host
        self.port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("Stream bridge has not started")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "StreamBridge":
        handler = _handler(self.upstream_base_url)
        self._server = ThreadingHTTPServer((self.host, self.port), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="tableflow-stream-bridge", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _handler(upstream_base_url: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            self._forward(None)

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            try:
                body = json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeError, json.JSONDecodeError):
                self.send_error(400, "Invalid JSON request")
                return
            self._forward(body)

        def _forward(self, body: Any) -> None:
            path = urlsplit(self.path).path
            wants_stream = isinstance(body, dict) and body.get("stream") is True
            bridge_kind = None
            if wants_stream and path.endswith("/responses"):
                bridge_kind = "responses"
            elif wants_stream and path.endswith("/messages"):
                bridge_kind = "messages"
            upstream_body = copy.deepcopy(body)
            if bridge_kind and isinstance(upstream_body, dict):
                upstream_body["stream"] = False
                upstream_body.pop("stream_options", None)
            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in {"host", "content-length", "content-encoding", "accept-encoding", "connection"}
            }
            try:
                response = requests.request(
                    self.command,
                    upstream_base_url + self.path,
                    headers=headers,
                    json=upstream_body if body is not None else None,
                    timeout=(15, 900),
                )
            except requests.RequestException as exc:
                payload = json.dumps({"error": {"message": str(exc), "type": "stream_bridge_upstream_error"}}).encode()
                self._write_response(502, payload, "application/json")
                return
            if response.status_code >= 400 or bridge_kind is None:
                self._write_response(
                    response.status_code,
                    response.content,
                    response.headers.get("Content-Type", "application/json"),
                )
                return
            try:
                value = response.json()
            except requests.JSONDecodeError:
                self._write_response(502, response.content, response.headers.get("Content-Type", "text/plain"))
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            events = _responses_events(value) if bridge_kind == "responses" else _messages_events(value)
            try:
                for event_name, event in events:
                    self.wfile.write(f"event: {event_name}\n".encode("utf-8"))
                    self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass
            self.close_connection = True

        def _write_response(self, status: int, payload: bytes, content_type: str) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass
            self.close_connection = True

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


def _responses_events(response: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    created = copy.deepcopy(response)
    created["status"] = "in_progress"
    created["output"] = []
    events: list[tuple[str, dict[str, Any]]] = [
        ("response.created", {"type": "response.created", "response": created, "sequence_number": 0})
    ]
    sequence = 1
    for output_index, item in enumerate(response.get("output") or []):
        if not isinstance(item, dict):
            continue
        added = copy.deepcopy(item)
        if item.get("type") == "function_call":
            added["arguments"] = ""
        elif item.get("type") == "message":
            added["content"] = []
        events.append(
            (
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": output_index,
                    "item": added,
                    "sequence_number": sequence,
                },
            )
        )
        sequence += 1
        if item.get("type") == "function_call":
            arguments = str(item.get("arguments") or "")
            if arguments:
                events.append(
                    (
                        "response.function_call_arguments.delta",
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": item.get("id"),
                            "output_index": output_index,
                            "delta": arguments,
                            "sequence_number": sequence,
                        },
                    )
                )
                sequence += 1
            events.append(
                (
                    "response.function_call_arguments.done",
                    {
                        "type": "response.function_call_arguments.done",
                        "item_id": item.get("id"),
                        "output_index": output_index,
                        "arguments": arguments,
                        "sequence_number": sequence,
                    },
                )
            )
            sequence += 1
        elif item.get("type") == "message":
            for content_index, content in enumerate(item.get("content") or []):
                if not isinstance(content, dict) or content.get("type") != "output_text":
                    continue
                text = str(content.get("text") or "")
                empty_part = {**content, "text": ""}
                events.append(
                    (
                        "response.content_part.added",
                        {
                            "type": "response.content_part.added",
                            "item_id": item.get("id"),
                            "output_index": output_index,
                            "content_index": content_index,
                            "part": empty_part,
                            "sequence_number": sequence,
                        },
                    )
                )
                sequence += 1
                if text:
                    events.append(
                        (
                            "response.output_text.delta",
                            {
                                "type": "response.output_text.delta",
                                "item_id": item.get("id"),
                                "output_index": output_index,
                                "content_index": content_index,
                                "delta": text,
                                "sequence_number": sequence,
                            },
                        )
                    )
                    sequence += 1
                events.append(
                    (
                        "response.output_text.done",
                        {
                            "type": "response.output_text.done",
                            "item_id": item.get("id"),
                            "output_index": output_index,
                            "content_index": content_index,
                            "text": text,
                            "sequence_number": sequence,
                        },
                    )
                )
                sequence += 1
                events.append(
                    (
                        "response.content_part.done",
                        {
                            "type": "response.content_part.done",
                            "item_id": item.get("id"),
                            "output_index": output_index,
                            "content_index": content_index,
                            "part": content,
                            "sequence_number": sequence,
                        },
                    )
                )
                sequence += 1
        events.append(
            (
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": output_index,
                    "item": item,
                    "sequence_number": sequence,
                },
            )
        )
        sequence += 1
    events.append(
        (
            "response.completed",
            {"type": "response.completed", "response": response, "sequence_number": sequence},
        )
    )
    return events


def _messages_events(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
    start_message = copy.deepcopy(message)
    start_message["content"] = []
    start_message["stop_reason"] = None
    start_message["stop_sequence"] = None
    start_message["usage"] = {
        "input_tokens": int(usage.get("input_tokens") or 0),
        "cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens") or 0),
        "cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
        "output_tokens": 0,
    }
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": start_message})
    ]
    for index, block in enumerate(message.get("content") or []):
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        start_block = copy.deepcopy(block)
        if block_type in {"text", "thinking"}:
            key = "text" if block_type == "text" else "thinking"
            value = str(block.get(key) or "")
            start_block[key] = ""
            delta = {"type": "text_delta" if block_type == "text" else "thinking_delta", key: value}
        elif block_type == "tool_use":
            value = json.dumps(block.get("input") or {}, ensure_ascii=False, separators=(",", ":"))
            start_block["input"] = {}
            delta = {"type": "input_json_delta", "partial_json": value}
        else:
            continue
        events.append(("content_block_start", {"type": "content_block_start", "index": index, "content_block": start_block}))
        if value:
            events.append(("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta}))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": message.get("stop_reason") or "end_turn",
                    "stop_sequence": message.get("stop_sequence"),
                },
                "usage": {"output_tokens": int(usage.get("output_tokens") or 0)},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return events
