from __future__ import annotations

import copy
import gzip
import json
import threading
import time
import uuid
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from .contracts import UsageMetrics
from .provider_proxy import (
    clip_intervals_to_window,
    interval_union_seconds,
    operational_failure_reason,
    response_error_excerpt,
    usage_from_provider_mapping,
)


@dataclass
class _BridgeCallState:
    limit: int
    lock: threading.RLock = field(default_factory=threading.RLock)
    count: int = 0
    in_flight: int = 0
    forwarded: int = 0
    reserved_total: int = 0
    next_call_index: int = 0
    limit_reached: bool = False
    consecutive_failures: int = 0
    operational_halt_reason: str | None = None
    usage: UsageMetrics = field(default_factory=UsageMetrics)
    upstream_wait_seconds: float = 0.0
    request_intervals: list[tuple[float, float]] = field(default_factory=list)
    in_flight_started: dict[int, float] = field(default_factory=dict)
    timing_missing_count: int = 0
    reserved_calls: dict[int, str] = field(default_factory=dict)
    closing: bool = False
    closing_rejection_count: int = 0

    def begin_upstream(
        self,
        call_index: int | None,
        started_at: float | None = None,
    ) -> None:
        if call_index is None:
            return
        with self.lock:
            self.in_flight_started[call_index] = (
                started_at if started_at is not None else time.perf_counter()
            )
            if call_index in self.reserved_calls:
                self.reserved_calls[call_index] = "forwarded"
                self.forwarded += 1

    def reserve(self) -> int | None:
        with self.lock:
            if self.closing or self.operational_halt_reason is not None:
                if self.closing:
                    self.closing_rejection_count += 1
                return None
            if self.reserved_total >= self.limit:
                self.limit_reached = True
                return None
            self.next_call_index += 1
            self.in_flight += 1
            self.reserved_total += 1
            self.reserved_calls[self.next_call_index] = "reserved"
            return self.next_call_index

    def begin_closing(self) -> None:
        with self.lock:
            self.closing = True

    def complete(
        self,
        *,
        successful: bool,
        value: Any = None,
        status_code: int | None = None,
        error: str | None = None,
        call_index: int | None = None,
        upstream_finished_at: float | None = None,
        upstream_wait_seconds: float | None = None,
    ) -> None:
        usage = usage_from_provider_mapping(value)
        with self.lock:
            measured_wait = 0.0
            if call_index is not None:
                self.reserved_calls.pop(call_index, None)
                started = self.in_flight_started.pop(call_index, None)
                if started is None:
                    self.timing_missing_count += 1
                else:
                    finished = (
                        upstream_finished_at
                        if upstream_finished_at is not None
                        else time.perf_counter()
                    )
                    finished = max(started, finished)
                    self.request_intervals.append((started, finished))
                    measured_wait = finished - started
            if upstream_wait_seconds is not None and measured_wait <= 0:
                measured_wait = max(0.0, upstream_wait_seconds)
            self.upstream_wait_seconds += measured_wait
            self.in_flight = max(0, self.in_flight - 1)
            if successful:
                self.count += 1
                self.consecutive_failures = 0
            else:
                self.consecutive_failures += 1
                reason = operational_failure_reason(
                    status_code=status_code,
                    consecutive_failures=self.consecutive_failures,
                    error=error,
                )
                if reason is not None:
                    self.operational_halt_reason = reason
            self.usage.input_tokens += usage.input_tokens
            self.usage.output_tokens += usage.output_tokens
            self.usage.cache_read_tokens += usage.cache_read_tokens
            self.usage.cache_write_tokens += usage.cache_write_tokens
            if usage.reported_cost_usd is not None:
                self.usage.reported_cost_usd = (
                    (self.usage.reported_cost_usd or 0.0) + usage.reported_cost_usd
                )
            if usage.reported_credit_usage is not None:
                self.usage.reported_credit_usage = (
                    (self.usage.reported_credit_usage or 0.0)
                    + usage.reported_credit_usage
                )
                if self.usage.reported_credit_unit is None:
                    self.usage.reported_credit_unit = usage.reported_credit_unit
                elif (
                    usage.reported_credit_unit is not None
                    and self.usage.reported_credit_unit
                    != usage.reported_credit_unit
                ):
                    self.usage.reported_credit_unit = "mixed"


class CodexResponsesBridge(AbstractContextManager["CodexResponsesBridge"]):
    """Expose Responses locally and forward equivalent Chat Completions upstream."""

    def __init__(
        self,
        upstream_base_url: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        trace_path: Path | None = None,
        model_call_limit: int = 50,
        upstream_extra_body: dict[str, Any] | None = None,
    ) -> None:
        if model_call_limit < 1:
            raise ValueError("model_call_limit must be positive")
        base = upstream_base_url.rstrip("/")
        self.upstream_v1 = base if base.endswith("/v1") else base + "/v1"
        self.host = host
        self.port = port
        self.trace_path = trace_path
        self.upstream_extra_body = copy.deepcopy(upstream_extra_body or {})
        forbidden = {"model", "messages", "stream", "tools", "tool_choice"}
        overlap = forbidden.intersection(self.upstream_extra_body)
        if overlap:
            raise ValueError(
                "upstream_extra_body cannot replace request semantics: "
                + ", ".join(sorted(overlap))
            )
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._histories: dict[str, list[dict[str, Any]]] = {}
        self._history_lock = threading.Lock()
        self._observed_models: set[str] = set()
        self._call_state = _BridgeCallState(model_call_limit)

    @property
    def observed_models(self) -> list[str]:
        with self._history_lock:
            return sorted(self._observed_models)

    @property
    def model_call_count(self) -> int:
        with self._call_state.lock:
            return self._call_state.count

    @property
    def model_call_limit(self) -> int:
        return self._call_state.limit

    @property
    def forwarded_attempt_count(self) -> int:
        with self._call_state.lock:
            return self._call_state.forwarded

    @property
    def in_flight_count(self) -> int:
        with self._call_state.lock:
            return self._call_state.in_flight

    @property
    def call_limit_reached(self) -> bool:
        with self._call_state.lock:
            return self._call_state.limit_reached

    @property
    def operational_halt_reason(self) -> str | None:
        with self._call_state.lock:
            return self._call_state.operational_halt_reason

    @property
    def usage(self) -> UsageMetrics:
        with self._call_state.lock:
            return UsageMetrics(**asdict(self._call_state.usage))

    def timing_snapshot(
        self,
        window: tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        with self._call_state.lock:
            intervals = list(self._call_state.request_intervals)
            in_flight = len(
                set(self._call_state.reserved_calls).union(
                    self._call_state.in_flight_started
                )
            )
            missing = self._call_state.timing_missing_count
            cumulative = self._call_state.upstream_wait_seconds
        clipped, outside_count, window_known = clip_intervals_to_window(
            intervals,
            window,
        )
        timing_complete = (
            window_known
            and in_flight == 0
            and missing == 0
            and outside_count == 0
        )
        return {
            "provider_wait_seconds": round(cumulative, 6),
            "provider_wait_wall_seconds": round(
                interval_union_seconds(clipped), 6
            ),
            "provider_request_interval_count": len(intervals),
            "provider_request_interval_clipped_count": outside_count,
            "provider_window_known": window_known,
            "provider_in_flight_count": in_flight,
            "provider_timing_missing_interval_count": missing,
            "provider_timing_complete": timing_complete,
            "provider_timing_unknown_reason": (
                None
                if timing_complete
                else (
                    "adapter_window_unavailable"
                    if not window_known
                    else "request_interval_crossed_adapter_window"
                    if outside_count
                    else "request_reserved_or_interval_in_flight_or_missing"
                )
            ),
            "provider_boundary_note": (
                "bridge_response_conversion_is_after_upstream_interval"
            ),
        }

    def accounting_snapshot(
        self,
        window: tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        with self._call_state.lock:
            timing = self.timing_snapshot(window)
            return {
                "usage": asdict(self._call_state.usage),
                "model_call_count": int(self._call_state.count),
                "forwarded_attempt_count": int(self._call_state.forwarded),
                "reserved_request_count": int(self._call_state.reserved_total),
                "call_limit_reached": bool(self._call_state.limit_reached),
                "operational_halt_reason": self._call_state.operational_halt_reason,
                "observed_models": self.observed_models,
                "timing": timing,
                "pending_calls": [
                    {
                        "call_index": int(index),
                        "state": str(
                            self._call_state.reserved_calls.get(index, "forwarded")
                        ),
                    }
                    for index in sorted(
                        set(self._call_state.reserved_calls).union(
                            self._call_state.in_flight_started
                        )
                    )
                ],
                "closing": bool(self._call_state.closing),
                "closing_rejection_count": int(self._call_state.closing_rejection_count),
            }

    def wait_for_drain(self, timeout_seconds: float = 5.0) -> bool:
        """Bounded accounting barrier for already-forwarded Responses calls."""

        self._call_state.begin_closing()
        deadline = time.perf_counter() + max(0.0, float(timeout_seconds))
        while True:
            with self._call_state.lock:
                pending = bool(self._call_state.reserved_calls)
            if not pending:
                return True
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return False
            time.sleep(min(0.01, remaining))

    @property
    def pending_call_indices(self) -> list[int]:
        with self._call_state.lock:
            return sorted(
                int(index)
                for index in set(self._call_state.reserved_calls).union(
                    self._call_state.in_flight_started
                )
            )

    @property
    def timing(self) -> dict[str, Any]:
        """Compatibility alias for callers that used the initial bridge API."""
        return self.timing_snapshot()

    @property
    def upstream_wait_seconds(self) -> float:
        with self._call_state.lock:
            return self._call_state.upstream_wait_seconds

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("Codex bridge has not started")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "CodexResponsesBridge":
        handler = _handler(
            self.upstream_v1,
            histories=self._histories,
            history_lock=self._history_lock,
            observed_models=self._observed_models,
            trace_path=self.trace_path,
            call_state=self._call_state,
            upstream_extra_body=self.upstream_extra_body,
        )
        self._server = ThreadingHTTPServer((self.host, self.port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="tableflow-codex-responses-bridge",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._call_state.begin_closing()
        if self._server is not None:
            shutdown_thread = threading.Thread(
                target=self._server.shutdown,
                name="tableflow-codex-responses-bridge-shutdown",
                daemon=True,
            )
            shutdown_thread.start()
            shutdown_thread.join(timeout=5)
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _handler(
    upstream_v1: str,
    *,
    histories: dict[str, list[dict[str, Any]]],
    history_lock: threading.Lock,
    observed_models: set[str],
    trace_path: Path | None,
    call_state: _BridgeCallState,
    upstream_extra_body: dict[str, Any],
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                self.send_error(400, "Invalid JSON request")
                return
            if not isinstance(body, dict) or not urlsplit(self.path).path.endswith(
                "/responses"
            ):
                self.send_error(404, "Only /v1/responses is supported")
                return
            call_index = call_state.reserve()
            if call_index is None:
                with call_state.lock:
                    operational_halt = call_state.operational_halt_reason
                    closing = bool(call_state.closing)
                if operational_halt is not None:
                    self._write_json(
                        502,
                        {
                            "error": {
                                "message": operational_halt,
                                "type": "tableflow_bench_operational_halt",
                            }
                        },
                    )
                    return
                if closing:
                    self._write_json(
                        503,
                        {
                            "error": {
                                "message": "Provider accounting is closed for this task; no retry is requested",
                                "type": "tableflow_bench_accounting_closed",
                            }
                        },
                    )
                    return
                self._write_json(
                    400,
                    {
                        "error": {
                            "message": (
                                "Benchmark per-instance model call limit "
                                f"reached ({call_state.limit})"
                            ),
                            "type": "tableflow_bench_call_limit_exceeded",
                        }
                    },
                )
                return
            if trace_path is not None:
                with history_lock:
                    with trace_path.open("a", encoding="utf-8") as trace:
                        trace.write(json.dumps(body, ensure_ascii=False) + "\n")

            headers = {"Content-Type": "application/json"}
            authorization = self.headers.get("Authorization")
            if authorization:
                headers["Authorization"] = authorization
            previous_id = body.get("previous_response_id")
            previous_messages: list[dict[str, Any]] | None = None
            if isinstance(previous_id, str) and previous_id:
                with history_lock:
                    stored = histories.get(previous_id)
                    previous_messages = copy.deepcopy(stored) if stored is not None else None
                if previous_messages is None:
                    call_state.complete(
                        successful=False,
                        status_code=400,
                        error=f"Unknown previous_response_id: {previous_id}",
                        call_index=call_index,
                    )
                    self._write_json(
                        400,
                        {
                            "error": {
                                "message": f"Unknown previous_response_id: {previous_id}",
                                "type": "codex_bridge_unknown_previous_response",
                            }
                        },
                    )
                    return
            try:
                chat_request = responses_request_to_chat(
                    body,
                    previous_messages=previous_messages,
                )
                chat_request.update(copy.deepcopy(upstream_extra_body))
            except Exception as exc:
                call_state.complete(
                    successful=False,
                    status_code=400,
                    error=f"responses_request_conversion_error: {type(exc).__name__}: {exc}",
                    call_index=call_index,
                )
                self._write_json(
                    400,
                    {
                        "error": {
                            "message": f"Invalid Responses request: {type(exc).__name__}",
                            "type": "codex_bridge_request_conversion_error",
                        }
                    },
                )
                return
            upstream_started = time.perf_counter()
            call_state.begin_upstream(call_index, upstream_started)
            try:
                upstream = requests.post(
                    upstream_v1 + "/chat/completions",
                    headers=headers,
                    json=chat_request,
                    timeout=(15, 900),
                )
            except requests.RequestException as exc:
                upstream_finished = time.perf_counter()
                call_state.complete(
                    successful=False,
                    error=f"{type(exc).__name__}: {exc}",
                    call_index=call_index,
                    upstream_finished_at=upstream_finished,
                )
                self._write_json(
                    502,
                    {
                        "error": {
                            "message": str(exc),
                            "type": "codex_bridge_upstream_error",
                        }
                    },
                )
                return
            if upstream.status_code >= 400:
                upstream_finished = time.perf_counter()
                response_error = response_error_excerpt(
                    upstream.content,
                    upstream.headers.get("Content-Type", "application/json"),
                )
                call_state.complete(
                    successful=False,
                    status_code=upstream.status_code,
                    error=response_error,
                    call_index=call_index,
                    upstream_finished_at=upstream_finished,
                )
                if trace_path is not None:
                    with history_lock:
                        with trace_path.open("a", encoding="utf-8") as trace:
                            trace.write(
                                json.dumps(
                                    {
                                        "_tableflow_event": "upstream_error",
                                        "call_index": call_index,
                                        "status_code": upstream.status_code,
                                        "response_error": response_error,
                                        "duration_sec": round(
                                            upstream_finished - upstream_started, 6
                                        ),
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n"
                            )
                self._write_bytes(
                    upstream.status_code,
                    upstream.content,
                    upstream.headers.get("Content-Type", "application/json"),
                )
                return
            try:
                chat_response = upstream.json()
            except requests.JSONDecodeError:
                upstream_finished = time.perf_counter()
                response_error = response_error_excerpt(
                    upstream.content,
                    upstream.headers.get("Content-Type", "text/plain"),
                )
                call_state.complete(
                    successful=False,
                    status_code=502,
                    error=response_error or "Upstream returned invalid JSON",
                    call_index=call_index,
                    upstream_finished_at=upstream_finished,
                )
                self._write_bytes(502, upstream.content, "text/plain")
                return
            upstream_finished = time.perf_counter()
            call_state.complete(
                successful=True,
                value=chat_response.get("usage"),
                call_index=call_index,
                upstream_finished_at=upstream_finished,
            )
            if trace_path is not None:
                with history_lock:
                    with trace_path.open("a", encoding="utf-8") as trace:
                        trace.write(json.dumps({
                            "_tableflow_event": "model_call",
                            "call_index": call_index,
                            "status_code": upstream.status_code,
                            "duration_sec": round(upstream_finished - upstream_started, 6),
                        }, ensure_ascii=False) + "\n")
            response_model = chat_response.get("model")
            if isinstance(response_model, str) and response_model:
                with history_lock:
                    observed_models.add(response_model)
            response = chat_response_to_responses(body, chat_response)
            history = copy.deepcopy(chat_request["messages"])
            history.append(_chat_assistant_message(chat_response))
            with history_lock:
                histories[response["id"]] = history
            if body.get("stream") is True:
                self._write_sse(response)
            else:
                self._write_json(200, response)

        def _write_sse(self, response: dict[str, Any]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for event_name, event in responses_sse_events(response):
                    self.wfile.write(f"event: {event_name}\n".encode("utf-8"))
                    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass
            self.close_connection = True

        def _write_json(self, status: int, value: dict[str, Any]) -> None:
            self._write_bytes(
                status,
                json.dumps(value, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )

        def _write_bytes(self, status: int, payload: bytes, content_type: str) -> None:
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


def responses_request_to_chat(
    request: dict[str, Any],
    *,
    previous_messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    messages = copy.deepcopy(previous_messages) if previous_messages is not None else []
    instructions = request.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        system_message = {"role": "system", "content": instructions}
        if messages and messages[0].get("role") == "system":
            messages[0] = system_message
        else:
            messages.insert(0, system_message)

    raw_input = request.get("input")
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        messages.extend(_input_items_to_chat(raw_input))
    if not messages:
        messages.append({"role": "user", "content": ""})

    chat: dict[str, Any] = {
        "model": request.get("model"),
        "messages": messages,
        "stream": False,
    }
    tools = [
        converted
        for item in (request.get("tools") or [])
        if (converted := _tool_to_chat(item)) is not None
    ]
    if tools:
        chat["tools"] = tools
    tool_choice = _tool_choice_to_chat(request.get("tool_choice"))
    if tool_choice is not None:
        chat["tool_choice"] = tool_choice
    for source, target in (
        ("max_output_tokens", "max_tokens"),
        ("parallel_tool_calls", "parallel_tool_calls"),
        ("temperature", "temperature"),
        ("top_p", "top_p"),
    ):
        if request.get(source) is not None:
            chat[target] = request[source]
    return chat


def _input_items_to_chat(items: list[Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    pending_assistant: dict[str, Any] | None = None

    def flush_assistant() -> None:
        nonlocal pending_assistant
        if pending_assistant is not None:
            messages.append(pending_assistant)
            pending_assistant = None

    for item in items:
        converted = _input_item_to_chat(item)
        if converted is None:
            continue
        if converted.get("role") == "assistant":
            if pending_assistant is None:
                pending_assistant = {"role": "assistant", "content": None}
            content = converted.get("content")
            if content:
                existing = pending_assistant.get("content")
                pending_assistant["content"] = (
                    f"{existing}\n{content}" if existing else content
                )
            if isinstance(converted.get("tool_calls"), list):
                pending_assistant.setdefault("tool_calls", []).extend(
                    converted["tool_calls"]
                )
            continue
        flush_assistant()
        messages.append(converted)
    flush_assistant()
    return messages


def _input_item_to_chat(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    item_type = item.get("type")
    if item_type == "function_call_output":
        return {
            "role": "tool",
            "tool_call_id": str(item.get("call_id") or ""),
            "content": _content_text(item.get("output")),
        }
    if item_type == "function_call":
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(item.get("name") or ""),
                        "arguments": str(item.get("arguments") or "{}"),
                    },
                }
            ],
        }
    if item_type in {"reasoning", "item_reference"}:
        return None
    role = str(item.get("role") or "user")
    if role == "developer":
        role = "system"
    return {"role": role, "content": _content_text(item.get("content"))}


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return "" if value is None else str(value)
    parts: list[str] = []
    for part in value:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") in {
            "input_text",
            "output_text",
            "text",
        }:
            parts.append(str(part.get("text") or ""))
    return "\n".join(item for item in parts if item)


def _tool_to_chat(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or value.get("type") != "function":
        return None
    function = {
        "name": str(value.get("name") or ""),
        "description": str(value.get("description") or ""),
        "parameters": value.get("parameters") or {"type": "object", "properties": {}},
    }
    if value.get("strict") is not None:
        function["strict"] = bool(value["strict"])
    return {"type": "function", "function": function}


def _tool_choice_to_chat(value: Any) -> Any:
    if value in {None, "auto"}:
        return value
    if value in {"none", "required"}:
        return value
    if isinstance(value, dict) and value.get("type") == "function":
        return {
            "type": "function",
            "function": {"name": str(value.get("name") or "")},
        }
    return None


def _chat_assistant_message(chat_response: dict[str, Any]) -> dict[str, Any]:
    choice = (chat_response.get("choices") or [{}])[0]
    raw = choice.get("message") if isinstance(choice, dict) else {}
    raw = raw if isinstance(raw, dict) else {}
    message: dict[str, Any] = {
        "role": "assistant",
        "content": raw.get("content"),
    }
    if isinstance(raw.get("tool_calls"), list):
        message["tool_calls"] = copy.deepcopy(raw["tool_calls"])
    if raw.get("reasoning_content") is not None:
        message["reasoning_content"] = copy.deepcopy(raw["reasoning_content"])
    return message


def chat_response_to_responses(
    request: dict[str, Any],
    chat_response: dict[str, Any],
) -> dict[str, Any]:
    message = _chat_assistant_message(chat_response)
    output: list[dict[str, Any]] = []
    text = _content_text(message.get("content"))
    if text or not message.get("tool_calls"):
        output.append(
            {
                "id": "msg_" + uuid.uuid4().hex,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": text,
                        "annotations": [],
                    }
                ],
            }
        )
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        output.append(
            {
                "id": "fc_" + uuid.uuid4().hex,
                "type": "function_call",
                "status": "completed",
                "call_id": str(call.get("id") or "call_" + uuid.uuid4().hex),
                "name": str(function.get("name") or ""),
                "arguments": str(function.get("arguments") or "{}"),
            }
        )
    usage = chat_response.get("usage") if isinstance(chat_response.get("usage"), dict) else {}
    prompt_details = (
        usage.get("prompt_tokens_details")
        if isinstance(usage.get("prompt_tokens_details"), dict)
        else {}
    )
    completion_details = (
        usage.get("completion_tokens_details")
        if isinstance(usage.get("completion_tokens_details"), dict)
        else {}
    )
    input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    return {
        "id": "resp_" + uuid.uuid4().hex,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "instructions": request.get("instructions"),
        "max_output_tokens": request.get("max_output_tokens"),
        "model": chat_response.get("model") or request.get("model"),
        "output": output,
        "parallel_tool_calls": bool(request.get("parallel_tool_calls", True)),
        "previous_response_id": request.get("previous_response_id"),
        "reasoning": request.get("reasoning"),
        "store": False,
        "temperature": request.get("temperature"),
        "text": request.get("text") or {"format": {"type": "text"}},
        "tool_choice": request.get("tool_choice") or "auto",
        "tools": request.get("tools") or [],
        "top_p": request.get("top_p"),
        "truncation": request.get("truncation") or "disabled",
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {
                "cached_tokens": int(prompt_details.get("cached_tokens") or 0)
            },
            "output_tokens": output_tokens,
            "output_tokens_details": {
                "reasoning_tokens": int(completion_details.get("reasoning_tokens") or 0)
            },
            "total_tokens": int(usage.get("total_tokens") or input_tokens + output_tokens),
        },
        "metadata": {},
    }


def responses_sse_events(response: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    created = copy.deepcopy(response)
    created["status"] = "in_progress"
    created["output"] = []
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "response.created",
            {"type": "response.created", "response": created, "sequence_number": 0},
        )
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
                part = {**content, "text": ""}
                events.append(
                    (
                        "response.content_part.added",
                        {
                            "type": "response.content_part.added",
                            "item_id": item.get("id"),
                            "output_index": output_index,
                            "content_index": content_index,
                            "part": part,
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
            {
                "type": "response.completed",
                "response": response,
                "sequence_number": sequence,
            },
        )
    )
    return events
