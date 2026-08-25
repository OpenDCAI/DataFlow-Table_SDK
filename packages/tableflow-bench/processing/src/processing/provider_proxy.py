from __future__ import annotations

import json
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from .contracts import UsageMetrics


_HOP_BY_HOP_HEADERS = {
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


@dataclass
class _CallState:
    limit: int
    trace_path: Path | None
    lock: threading.Lock = field(default_factory=threading.Lock)
    count: int = 0
    in_flight: int = 0
    forwarded: int = 0
    limit_reached: bool = False
    consecutive_failures: int = 0
    operational_halt_reason: str | None = None
    usage: UsageMetrics = field(default_factory=UsageMetrics)

    def reserve(self) -> int | None:
        with self.lock:
            if self.operational_halt_reason is not None:
                return None
            if self.forwarded >= self.limit:
                self.limit_reached = True
                return None
            self.in_flight += 1
            self.forwarded += 1
            return self.forwarded

    def complete(
        self,
        *,
        successful: bool,
        usage: UsageMetrics | None = None,
        status_code: int | None = None,
        error: str | None = None,
    ) -> None:
        with self.lock:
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
            if usage is not None:
                self.usage.input_tokens += usage.input_tokens
                self.usage.output_tokens += usage.output_tokens
                self.usage.cache_read_tokens += usage.cache_read_tokens
                self.usage.cache_write_tokens += usage.cache_write_tokens
                if usage.reported_cost_usd is not None:
                    self.usage.reported_cost_usd = (
                        (self.usage.reported_cost_usd or 0.0)
                        + usage.reported_cost_usd
                    )

    def append_trace(self, value: dict[str, Any]) -> None:
        if self.trace_path is None:
            return
        with self.lock:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            with self.trace_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(value, ensure_ascii=False, default=str) + "\n")


class ProviderCallProxy(AbstractContextManager["ProviderCallProxy"]):
    """Pass provider traffic through a per-task hard model-call limit."""

    def __init__(
        self,
        upstream_base_url: str,
        *,
        model_call_limit: int,
        host: str = "127.0.0.1",
        port: int = 0,
        trace_path: Path | None = None,
    ) -> None:
        if model_call_limit < 1:
            raise ValueError("model_call_limit must be positive")
        self.upstream_base_url = upstream_base_url.rstrip("/")
        self.host = host
        self.port = port
        self._state = _CallState(model_call_limit, trace_path)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("Provider call proxy has not started")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def model_call_count(self) -> int:
        with self._state.lock:
            return self._state.count

    @property
    def model_call_limit(self) -> int:
        return self._state.limit

    @property
    def forwarded_attempt_count(self) -> int:
        with self._state.lock:
            return self._state.forwarded

    @property
    def in_flight_count(self) -> int:
        with self._state.lock:
            return self._state.in_flight

    @property
    def call_limit_reached(self) -> bool:
        with self._state.lock:
            return self._state.limit_reached

    @property
    def operational_halt_reason(self) -> str | None:
        with self._state.lock:
            return self._state.operational_halt_reason

    @property
    def usage(self) -> UsageMetrics:
        with self._state.lock:
            return UsageMetrics(**asdict(self._state.usage))

    def __enter__(self) -> "ProviderCallProxy":
        handler = _handler(
            self.upstream_base_url,
            self._state,
        )
        self._server = ThreadingHTTPServer((self.host, self.port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="tableflow-provider-call-proxy",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _handler(
    upstream_base_url: str,
    state: _CallState,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            self._forward()

        def do_POST(self) -> None:  # noqa: N802
            self._forward()

        def _forward(self) -> None:
            started = time.perf_counter()
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            model_call = _is_model_call(self.command, self.path)
            call_index = state.reserve() if model_call else None
            if model_call and call_index is None:
                operational_halt = state.operational_halt_reason
                if operational_halt is not None:
                    state.append_trace(
                        {
                            "event": "operational_halt_rejected",
                            "path": urlsplit(self.path).path,
                            "reason": operational_halt,
                        }
                    )
                    self._write_json(
                        502,
                        {
                            "type": "error",
                            "error": {
                                "type": "tableflow_bench_operational_halt",
                                "message": operational_halt,
                            },
                        },
                    )
                    return
                state.append_trace(
                    {
                        "event": "model_call_rejected",
                        "path": urlsplit(self.path).path,
                        "model_call_limit": state.limit,
                    }
                )
                self._write_json(
                    400,
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": (
                                "Benchmark per-instance model call limit "
                                f"reached ({state.limit})"
                            ),
                        },
                    },
                )
                return

            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in _HOP_BY_HOP_HEADERS
            }
            headers["Accept-Encoding"] = "identity"
            target = _upstream_url(upstream_base_url, self.path)
            try:
                upstream = requests.request(
                    self.command,
                    target,
                    headers=headers,
                    data=raw,
                    stream=True,
                    timeout=(15, 900),
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                if model_call:
                    state.complete(
                        successful=False,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                state.append_trace(
                    {
                        "event": "provider_error",
                        "call_index": call_index,
                        "path": urlsplit(self.path).path,
                        "error_type": type(exc).__name__,
                    }
                )
                self._write_json(
                    502,
                    {
                        "type": "error",
                        "error": {
                            "type": "tableflow_bench_proxy_error",
                            "message": str(exc),
                        },
                    },
                )
                return

            payload = bytearray()
            self.send_response(upstream.status_code)
            for key, value in upstream.headers.items():
                if key.lower() not in _HOP_BY_HOP_HEADERS | {"content-encoding"}:
                    self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            client_connected = True
            stream_error: str | None = None
            try:
                for chunk in upstream.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    payload.extend(chunk)
                    if client_connected:
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except (
                            BrokenPipeError,
                            ConnectionAbortedError,
                            ConnectionResetError,
                        ):
                            client_connected = False
            except (requests.RequestException, OSError) as exc:
                stream_error = f"{type(exc).__name__}: {exc}"
            finally:
                upstream.close()
                self.close_connection = True

            usage = extract_response_usage(
                bytes(payload), upstream.headers.get("Content-Type", "")
            )
            response_error = (
                response_error_excerpt(
                    bytes(payload), upstream.headers.get("Content-Type", "")
                )
                if upstream.status_code >= 400
                else None
            )
            if model_call:
                state.complete(
                    successful=(
                        stream_error is None
                        and 200 <= upstream.status_code < 300
                    ),
                    usage=usage,
                    status_code=upstream.status_code,
                    error=response_error or stream_error,
                )
                state.append_trace(
                    {
                        "event": "model_call",
                        "call_index": call_index,
                        "path": urlsplit(self.path).path,
                        "status_code": upstream.status_code,
                        "duration_sec": round(time.perf_counter() - started, 3),
                        "request_bytes": len(raw),
                        "stream_error": stream_error,
                        "response_error": response_error,
                        "usage": asdict(usage),
                    }
                )

        def _write_json(self, status: int, value: dict[str, Any]) -> None:
            payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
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


def _is_model_call(method: str, raw_path: str) -> bool:
    if method.upper() != "POST":
        return False
    path = urlsplit(raw_path).path.rstrip("/")
    return path.endswith(("/messages", "/chat/completions", "/responses"))


def _upstream_url(base_url: str, raw_path: str) -> str:
    parsed = urlsplit(raw_path)
    path = parsed.path
    if base_url.endswith("/v1") and path.startswith("/v1/"):
        path = path[3:]
    target = base_url + (path if path.startswith("/") else "/" + path)
    return target + (f"?{parsed.query}" if parsed.query else "")


def operational_failure_reason(
    *,
    status_code: int | None,
    consecutive_failures: int,
    error: str | None,
) -> str | None:
    """Stop deterministic client errors immediately and repeated transport errors."""

    immediate_statuses = {400, 401, 403, 404, 405, 413, 422, 429}
    lowered_error = (error or "").lower()
    fatal_provider_markers = (
        "no available channel",
        "channel unavailable",
        "可用渠道不存在",
        "insufficient quota",
        "额度已用尽",
        "unauthorized",
        "failed to authenticate",
    )
    threshold = (
        1
        if status_code in immediate_statuses
        or any(marker in lowered_error for marker in fatal_provider_markers)
        else 3
    )
    if consecutive_failures < threshold:
        return None
    kind = (
        f"upstream_http_{status_code}"
        if status_code is not None
        else "upstream_network_error"
    )
    detail = (error or "no provider error body").strip()[:2000]
    return f"{kind} after {consecutive_failures} consecutive failure(s): {detail}"


def response_error_excerpt(payload: bytes, content_type: str) -> str | None:
    """Extract a bounded provider error without recording the request or API key."""

    if not payload:
        return None
    text = payload.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    if "json" in content_type.lower() or text[:1] in {"{", "["}:
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(value, dict):
                error = value.get("error")
                if isinstance(error, dict) and error.get("message"):
                    return str(error["message"])[:2000]
                if isinstance(error, str):
                    return error[:2000]
                if value.get("message"):
                    return str(value["message"])[:2000]
    return text[:2000]


def extract_response_usage(payload: bytes, content_type: str) -> UsageMetrics:
    candidates: list[dict[str, Any]] = []
    if "text/event-stream" in content_type.lower():
        for line in payload.decode("utf-8", "replace").splitlines():
            if not line.startswith("data:"):
                continue
            value = line[5:].strip()
            if not value or value == "[DONE]":
                continue
            try:
                event = json.loads(value)
            except json.JSONDecodeError:
                continue
            candidates.extend(_usage_candidates(event))
    else:
        try:
            value = json.loads(payload.decode("utf-8", "replace"))
        except (UnicodeError, json.JSONDecodeError):
            value = None
        candidates.extend(_usage_candidates(value))

    result = UsageMetrics()
    for candidate in candidates:
        usage = usage_from_provider_mapping(candidate)
        result.input_tokens = max(result.input_tokens, usage.input_tokens)
        result.output_tokens = max(result.output_tokens, usage.output_tokens)
        result.cache_read_tokens = max(
            result.cache_read_tokens, usage.cache_read_tokens
        )
        result.cache_write_tokens = max(
            result.cache_write_tokens, usage.cache_write_tokens
        )
        if usage.reported_cost_usd is not None:
            result.reported_cost_usd = max(
                result.reported_cost_usd or 0.0, usage.reported_cost_usd
            )
    return result


def _usage_candidates(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    candidates: list[dict[str, Any]] = []
    if isinstance(value.get("usage"), dict):
        candidates.append(value["usage"])
    for key in ("message", "response"):
        nested = value.get(key)
        if isinstance(nested, dict) and isinstance(nested.get("usage"), dict):
            candidates.append(nested["usage"])
    return candidates


def usage_from_provider_mapping(value: Any) -> UsageMetrics:
    data = value if isinstance(value, dict) else {}
    prompt_details = (
        data.get("prompt_tokens_details")
        if isinstance(data.get("prompt_tokens_details"), dict)
        else {}
    )
    input_details = (
        data.get("input_tokens_details")
        if isinstance(data.get("input_tokens_details"), dict)
        else {}
    )
    cached = _int(
        data.get("cache_read_input_tokens")
        or data.get("cached_input_tokens")
        or prompt_details.get("cached_tokens")
        or input_details.get("cached_tokens")
    )
    raw_input = _int(
        data.get("input_tokens") or data.get("input") or data.get("prompt_tokens")
    )
    if cached and cached <= raw_input and (
        prompt_details.get("cached_tokens") is not None
        or input_details.get("cached_tokens") is not None
    ):
        raw_input -= cached
    return UsageMetrics(
        input_tokens=raw_input,
        output_tokens=_int(
            data.get("output_tokens")
            or data.get("output")
            or data.get("completion_tokens")
        ),
        cache_read_tokens=cached,
        cache_write_tokens=_int(
            data.get("cache_creation_input_tokens")
            or data.get("cache_write_input_tokens")
        ),
        reported_cost_usd=_float_or_none(
            data.get("total_cost_usd") or data.get("cost_usd")
        ),
    )


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
