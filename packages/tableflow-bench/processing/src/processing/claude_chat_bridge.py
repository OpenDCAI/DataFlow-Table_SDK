from __future__ import annotations

import gzip
import json
import threading
import time
from contextlib import AbstractContextManager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from tableflow.core.openai_anthropic_proxy import (
    _anthropic_messages_to_openai,
    _anthropic_response_from_openai,
    _estimate_tokens,
    _json_dumps,
    _system_to_openai,
    _target_max_tokens,
    _to_sse_events,
    _tools_to_openai,
)

from .provider_proxy import usage_from_provider_mapping


class ClaudeChatCompletionsBridge(
    AbstractContextManager["ClaudeChatCompletionsBridge"]
):
    """Expose Anthropic Messages locally and call Chat Completions upstream.

    Claude Code always speaks the Anthropic Messages protocol.  Non-Claude
    gateway models are instead routed through the gateway's OpenAI-compatible
    Chat Completions endpoint.  This wrapper deliberately reuses TableFlow's
    production Messages-to-Chat conversion while keeping all configuration
    per benchmark task, so concurrent tasks cannot leak settings into one
    another through process-global environment variables.
    """

    def __init__(
        self,
        upstream_base_url: str,
        *,
        api_key: str,
        model: str,
        host: str = "127.0.0.1",
        port: int = 0,
        trace_path: Path | None = None,
        response_capture_dir: Path | None = None,
        max_output_tokens: int = 4096,
        max_requests: int | None = None,
        transaction_pointer: Path | None = None,
        max_cost_usd: float | None = None,
        input_cost_per_million: float = 2.0,
        output_cost_per_million: float = 10.0,
        cache_read_cost_per_million: float | None = None,
        cache_write_cost_per_million: float | None = None,
    ) -> None:
        base = upstream_base_url.rstrip("/")
        self.upstream_v1 = base if base.endswith("/v1") else base + "/v1"
        self.api_key = api_key
        self.model = model
        self.host = host
        self.port = port
        self.trace_path = trace_path
        self.response_capture_dir = response_capture_dir
        self.max_output_tokens = max(1, int(max_output_tokens))
        self.max_requests = (
            max(1, int(max_requests)) if max_requests is not None else None
        )
        self.transaction_pointer = transaction_pointer
        self.max_cost_usd = (
            max(0.0, float(max_cost_usd)) if max_cost_usd is not None else None
        )
        self.input_cost_per_million = max(0.0, float(input_cost_per_million))
        self.output_cost_per_million = max(0.0, float(output_cost_per_million))
        self.cache_read_cost_per_million = max(
            0.0,
            float(
                input_cost_per_million
                if cache_read_cost_per_million is None
                else cache_read_cost_per_million
            ),
        )
        self.cache_write_cost_per_million = max(
            0.0,
            float(
                input_cost_per_million
                if cache_write_cost_per_million is None
                else cache_write_cost_per_million
            ),
        )
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._observed_models: set[str] = set()
        self._request_count = 0
        self._budget_state: dict[str, Any] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "estimated_cost_usd": 0.0,
            "reservations": {},
            "budget_exhausted": False,
        }

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("Claude Chat bridge has not started")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def observed_models(self) -> list[str]:
        with self._lock:
            return sorted(self._observed_models)

    @property
    def budget_usage(self) -> dict[str, Any]:
        with self._lock:
            return {
                "input_tokens": int(self._budget_state["input_tokens"]),
                "output_tokens": int(self._budget_state["output_tokens"]),
                "cache_read_tokens": int(self._budget_state["cache_read_tokens"]),
                "cache_write_tokens": int(self._budget_state["cache_write_tokens"]),
                "estimated_cost_usd": round(
                    float(self._budget_state["estimated_cost_usd"]), 8
                ),
                "max_cost_usd": self.max_cost_usd,
                "budget_exhausted": bool(self._budget_state["budget_exhausted"]),
                "pricing": {
                    "input_cost_per_million": self.input_cost_per_million,
                    "output_cost_per_million": self.output_cost_per_million,
                    "cache_read_cost_per_million": self.cache_read_cost_per_million,
                    "cache_write_cost_per_million": self.cache_write_cost_per_million,
                },
            }

    def __enter__(self) -> "ClaudeChatCompletionsBridge":
        handler = _handler(
            upstream_v1=self.upstream_v1,
            api_key=self.api_key,
            model=self.model,
            trace_path=self.trace_path,
            response_capture_dir=self.response_capture_dir,
            lock=self._lock,
            observed_models=self._observed_models,
            next_request_index=self._next_request_index,
            max_output_tokens=self.max_output_tokens,
            max_requests=self.max_requests,
            transaction_pointer=self.transaction_pointer,
            budget_state=self._budget_state,
            max_cost_usd=self.max_cost_usd,
            input_cost_per_million=self.input_cost_per_million,
            output_cost_per_million=self.output_cost_per_million,
            cache_read_cost_per_million=self.cache_read_cost_per_million,
            cache_write_cost_per_million=self.cache_write_cost_per_million,
        )
        self._server = ThreadingHTTPServer((self.host, self.port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="tableflow-claude-chat-completions-bridge",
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

    def _next_request_index(self) -> int:
        with self._lock:
            self._request_count += 1
            return self._request_count


def _transaction_commit_ledger(pointer_path: Path | None) -> dict[str, Any] | None:
    """Read only the public candidate facts needed by the reserved last call."""

    if pointer_path is None or not pointer_path.is_file():
        return None
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        runtime_root = Path(str(pointer.get("private_runtime_root") or "")).resolve()
    except (OSError, UnicodeError, json.JSONDecodeError, RuntimeError):
        return None
    transaction_root = runtime_root / ".p"
    if not transaction_root.is_dir():
        return None
    journals = sorted(
        transaction_root.glob("*/transaction.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not journals:
        return None
    try:
        state = json.loads(journals[0].read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    receipts = {
        str(item.get("candidate_id") or ""): dict(item.get("details") or {})
        for item in state.get("candidate_evidence_records") or []
        if isinstance(item, dict)
        and item.get("evidence_kind") == "candidate_execution_receipt"
    }
    candidates: list[dict[str, Any]] = []
    for item in state.get("executions") or []:
        if not isinstance(item, dict):
            continue
        candidate_id = str(item.get("candidate_id") or "")
        receipt = receipts.get(candidate_id, {})
        artifacts = []
        for artifact in receipt.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            artifacts.append(
                {
                    "name": str(artifact.get("name") or ""),
                    "kind": str(artifact.get("kind") or ""),
                    "readable": bool(artifact.get("readable")),
                    "changed_cell_count": artifact.get("changed_cell_count"),
                    "new_formula_error_cells": list(
                        artifact.get("new_formula_error_cells") or []
                    )[:20],
                }
            )
        candidates.append(
            {
                "candidate_id": candidate_id,
                "submission_eligible": bool(receipt.get("submission_eligible")),
                "deterministic_blockers": list(
                    receipt.get("deterministic_blockers") or []
                ),
                "observed_findings": list(
                    receipt.get("advisory_findings") or []
                )[:8],
                "artifacts": artifacts,
            }
        )
    return {
        "schema_version": "tableflow.processing.terminal_candidate_ledger.v1",
        "submitted_candidate_id": str(
            state.get("submitted_candidate_id") or ""
        ),
        "candidates": candidates,
    }


def _handler(
    *,
    upstream_v1: str,
    api_key: str,
    model: str,
    trace_path: Path | None,
    response_capture_dir: Path | None,
    lock: threading.Lock,
    observed_models: set[str],
    next_request_index: Any,
    max_output_tokens: int,
    max_requests: int | None,
    transaction_pointer: Path | None,
    budget_state: dict[str, Any],
    max_cost_usd: float | None,
    input_cost_per_million: float,
    output_cost_per_million: float,
    cache_read_cost_per_million: float,
    cache_write_cost_per_million: float,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/")
            try:
                body = self._read_json()
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                self._send_json(
                    400,
                    {"type": "error", "error": {"type": "invalid_request_error", "message": "Invalid JSON request"}},
                )
                return
            if path.endswith("/messages/count_tokens"):
                self._send_json(200, {"input_tokens": _estimate_tokens(body)})
                return
            if not path.endswith("/messages"):
                self._send_json(
                    404,
                    {"type": "error", "error": {"type": "not_found_error", "message": path}},
                )
                return
            self._handle_messages(body)

        def _handle_messages(self, body: dict[str, Any]) -> None:
            started = time.perf_counter()
            messages = _system_to_openai(body.get("system"))
            messages.extend(
                _anthropic_messages_to_openai(body.get("messages") or [])
            )
            tools = _tools_to_openai(body.get("tools"))
            chat_body: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": body.get("temperature", 0),
                "max_tokens": _target_max_tokens(
                    body.get("max_tokens"),
                    default_cap=max_output_tokens,
                ),
            }
            if tools:
                chat_body["tools"] = tools
                chat_body["tool_choice"] = "auto"
            request_index = next_request_index()
            if max_requests is not None and request_index > max_requests:
                self._send_json(
                    429,
                    {
                        "type": "error",
                        "error": {
                            "type": "rate_limit_error",
                            "message": "Local task model-call limit exhausted",
                        },
                    },
                )
                return
            terminal_ledger = None
            terminal_selection_forced = False
            if max_requests is not None and request_index == max_requests:
                terminal_ledger = _transaction_commit_ledger(transaction_pointer)
                if terminal_ledger and terminal_ledger.get("candidates"):
                    terminal_selection_forced = True
                    chat_body["messages"].append(
                        {
                            "role": "user",
                            "content": (
                                "This is the reserved terminal transaction call. Do not inspect, execute, "
                                "or revise. Select one existing submission-eligible candidate from the "
                                "ledger and return the normal final JSON with `submitted_candidate_id` and "
                                "an empty `final_script`. If none is acceptable, return the final JSON with "
                                "an empty candidate id and state why.\n\n"
                                + json.dumps(
                                    terminal_ledger,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                    default=str,
                                )
                            ),
                        }
                    )
                    chat_body.pop("tools", None)
                    chat_body.pop("tool_choice", None)
            trace: dict[str, Any] = {
                "request_index": request_index,
                "model": model,
                "message_count": len(chat_body["messages"]),
                "tool_count": len(chat_body.get("tools") or []),
                "tool_result_count": sum(
                    1 for message in messages if message.get("role") == "tool"
                ),
                "max_tokens": chat_body["max_tokens"],
                "request_chars": len(_json_dumps(chat_body)),
                "reserved_terminal_selection": terminal_selection_forced,
            }
            reserved_cost = _reserve_budget(
                state=budget_state,
                request_index=request_index,
                request_body=body,
                request_chars=int(trace["request_chars"]),
                max_output_tokens=int(chat_body["max_tokens"]),
                max_cost_usd=max_cost_usd,
                input_cost_per_million=input_cost_per_million,
                output_cost_per_million=output_cost_per_million,
                lock=lock,
            )
            if reserved_cost is None:
                trace.update(
                    {
                        "status_code": 0,
                        "duration_sec": round(time.perf_counter() - started, 3),
                        "error_type": "local_cost_budget_exhausted",
                        "budget": _budget_snapshot(budget_state, max_cost_usd, lock),
                    }
                )
                _append_trace(trace_path, trace, lock)
                self._send_json(
                    429,
                    {
                        "type": "error",
                        "error": {
                            "type": "rate_limit_error",
                            "message": "Local task cost budget exhausted before upstream request",
                        },
                    },
                )
                return
            trace["reserved_max_cost_usd"] = round(reserved_cost, 8)
            _write_capture(
                response_capture_dir,
                request_index=request_index,
                kind="request",
                value=chat_body,
                lock=lock,
            )
            try:
                response = requests.post(
                    upstream_v1 + "/chat/completions",
                    headers={
                        "authorization": f"Bearer {api_key}",
                        "content-type": "application/json",
                    },
                    json=chat_body,
                    timeout=(15, 900),
                )
            except requests.RequestException as exc:
                _release_budget_reservation(
                    budget_state, request_index=request_index, lock=lock
                )
                trace.update(
                    {
                        "status_code": 0,
                        "duration_sec": round(time.perf_counter() - started, 3),
                        "error_type": type(exc).__name__,
                    }
                )
                _append_trace(trace_path, trace, lock)
                self._send_json(
                    502,
                    {"type": "error", "error": {"type": "api_error", "message": str(exc)}},
                )
                return

            trace.update(
                {
                    "status_code": response.status_code,
                    "duration_sec": round(time.perf_counter() - started, 3),
                }
            )
            try:
                response_body = response.json()
            except (ValueError, json.JSONDecodeError):
                _release_budget_reservation(
                    budget_state, request_index=request_index, lock=lock
                )
                trace["response_error"] = response.text[:1000]
                _append_trace(trace_path, trace, lock)
                self._send_json(
                    502,
                    {"type": "error", "error": {"type": "api_error", "message": "Upstream returned non-JSON data"}},
                )
                return
            _write_capture(
                response_capture_dir,
                request_index=request_index,
                kind="response",
                value=response_body,
                lock=lock,
            )
            if response.status_code >= 400:
                _release_budget_reservation(
                    budget_state, request_index=request_index, lock=lock
                )
                trace["response_error"] = _error_excerpt(response_body)
                _append_trace(trace_path, trace, lock)
                self._send_json(response.status_code, _anthropic_error(response_body))
                return

            choice = (response_body.get("choices") or [{}])[0]
            message = choice.get("message") if isinstance(choice, dict) else {}
            message = message if isinstance(message, dict) else {}
            tool_names = [
                str((call.get("function") or {}).get("name") or "")
                for call in message.get("tool_calls") or []
                if isinstance(call, dict)
            ]
            observed = response_body.get("model")
            if isinstance(observed, str) and observed:
                with lock:
                    observed_models.add(observed)
            usage = response_body.get("usage") or {}
            provider_prompt_tokens = int(usage.get("prompt_tokens") or 0)
            billable_usage = usage_from_provider_mapping(usage)
            input_tokens = int(billable_usage.input_tokens)
            provider_cached_tokens = int(billable_usage.cache_read_tokens)
            provider_cache_write_tokens = int(billable_usage.cache_write_tokens)
            output_tokens = int(usage.get("completion_tokens") or 0)
            if input_tokens + provider_cached_tokens + provider_cache_write_tokens <= 0:
                input_tokens = max(
                    int(_estimate_tokens(body)),
                    max(1, int(trace["request_chars"]) // 3),
                )
            if output_tokens <= 0:
                output_tokens = max(
                    1,
                    len(_json_dumps(message)) // 3,
                )
            cumulative_budget = _record_budget_usage(
                budget_state,
                request_index=request_index,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=provider_cached_tokens,
                cache_write_tokens=provider_cache_write_tokens,
                input_cost_per_million=input_cost_per_million,
                output_cost_per_million=output_cost_per_million,
                cache_read_cost_per_million=cache_read_cost_per_million,
                cache_write_cost_per_million=cache_write_cost_per_million,
                max_cost_usd=max_cost_usd,
                lock=lock,
            )
            trace.update(
                {
                    "input_tokens": input_tokens,
                    "effective_input_tokens": (
                        input_tokens
                        + provider_cached_tokens
                        + provider_cache_write_tokens
                    ),
                    "provider_prompt_tokens": provider_prompt_tokens,
                    "provider_cached_prompt_tokens": provider_cached_tokens,
                    "provider_cache_write_tokens": provider_cache_write_tokens,
                    "input_token_accounting": "uncached_plus_cache_read_plus_cache_write",
                    "output_tokens": output_tokens,
                    "cumulative_estimated_cost_usd": cumulative_budget[
                        "estimated_cost_usd"
                    ],
                    "cost_budget_exhausted": cumulative_budget[
                        "budget_exhausted"
                    ],
                    "observed_model": observed,
                    "finish_reason": choice.get("finish_reason") if isinstance(choice, dict) else None,
                    "tool_names": [name for name in tool_names if name],
                    "has_text": bool(message.get("content")),
                }
            )
            _append_trace(trace_path, trace, lock)
            message = _anthropic_response_from_openai(body, response_body)
            if body.get("stream"):
                self._send_sse(_to_sse_events(message))
            else:
                self._send_json(200, message)

        def _read_json(self) -> dict[str, Any]:
            raw = self.rfile.read(
                int(self.headers.get("Content-Length", "0") or 0)
            )
            if self.headers.get("Content-Encoding", "").strip().lower() == "gzip":
                raw = gzip.decompress(raw)
            value = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(value, dict):
                raise ValueError("JSON request must be an object")
            return value

        def _send_json(self, status: int, value: dict[str, Any]) -> None:
            payload = _json_dumps(value).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True

        def _send_sse(self, events: list[tuple[str, dict[str, Any]]]) -> None:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                for event, value in events:
                    payload = (
                        f"event: {event}\ndata: {_json_dumps(value)}\n\n"
                    ).encode("utf-8")
                    self.wfile.write(payload)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


def _cost_usd(
    input_tokens: int,
    output_tokens: int,
    *,
    input_cost_per_million: float,
    output_cost_per_million: float,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_cost_per_million: float | None = None,
    cache_write_cost_per_million: float | None = None,
) -> float:
    cache_read_rate = (
        input_cost_per_million
        if cache_read_cost_per_million is None
        else cache_read_cost_per_million
    )
    cache_write_rate = (
        input_cost_per_million
        if cache_write_cost_per_million is None
        else cache_write_cost_per_million
    )
    return (
        max(0, int(input_tokens)) * max(0.0, float(input_cost_per_million))
        + max(0, int(output_tokens)) * max(0.0, float(output_cost_per_million))
        + max(0, int(cache_read_tokens)) * max(0.0, float(cache_read_rate))
        + max(0, int(cache_write_tokens)) * max(0.0, float(cache_write_rate))
    ) / 1_000_000.0


def _reserve_budget(
    *,
    state: dict[str, Any],
    request_index: int,
    request_body: dict[str, Any],
    request_chars: int,
    max_output_tokens: int,
    max_cost_usd: float | None,
    input_cost_per_million: float,
    output_cost_per_million: float,
    lock: threading.Lock,
) -> float | None:
    # Characters are deliberately treated as up to two input tokens for a
    # conservative pre-request ceiling across English, CJK, code and JSON.
    estimated_input_tokens = max(
        int(_estimate_tokens(request_body)) * 2,
        max(1, int(request_chars)) * 2,
    )
    reservation = _cost_usd(
        estimated_input_tokens,
        max_output_tokens,
        input_cost_per_million=input_cost_per_million,
        output_cost_per_million=output_cost_per_million,
    )
    with lock:
        existing_reservations = sum(
            float(value) for value in state.get("reservations", {}).values()
        )
        projected = (
            float(state.get("estimated_cost_usd") or 0.0)
            + existing_reservations
            + reservation
        )
        if max_cost_usd is not None and projected > float(max_cost_usd):
            state["budget_exhausted"] = True
            return None
        state.setdefault("reservations", {})[str(request_index)] = reservation
    return reservation


def _release_budget_reservation(
    state: dict[str, Any],
    *,
    request_index: int,
    lock: threading.Lock,
) -> None:
    with lock:
        state.setdefault("reservations", {}).pop(str(request_index), None)


def _record_budget_usage(
    state: dict[str, Any],
    *,
    request_index: int,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    input_cost_per_million: float,
    output_cost_per_million: float,
    cache_read_cost_per_million: float | None = None,
    cache_write_cost_per_million: float | None = None,
    max_cost_usd: float | None,
    lock: threading.Lock,
) -> dict[str, Any]:
    cost = _cost_usd(
        input_tokens,
        output_tokens,
        input_cost_per_million=input_cost_per_million,
        output_cost_per_million=output_cost_per_million,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        cache_read_cost_per_million=cache_read_cost_per_million,
        cache_write_cost_per_million=cache_write_cost_per_million,
    )
    with lock:
        state.setdefault("reservations", {}).pop(str(request_index), None)
        state["input_tokens"] = int(state.get("input_tokens") or 0) + int(
            input_tokens
        )
        state["output_tokens"] = int(state.get("output_tokens") or 0) + int(
            output_tokens
        )
        state["cache_read_tokens"] = int(state.get("cache_read_tokens") or 0) + int(
            cache_read_tokens
        )
        state["cache_write_tokens"] = int(state.get("cache_write_tokens") or 0) + int(
            cache_write_tokens
        )
        state["estimated_cost_usd"] = float(
            state.get("estimated_cost_usd") or 0.0
        ) + cost
        if (
            max_cost_usd is not None
            and float(state["estimated_cost_usd"]) >= float(max_cost_usd)
        ):
            state["budget_exhausted"] = True
        return {
            "estimated_cost_usd": round(float(state["estimated_cost_usd"]), 8),
            "budget_exhausted": bool(state["budget_exhausted"]),
        }


def _budget_snapshot(
    state: dict[str, Any],
    max_cost_usd: float | None,
    lock: threading.Lock,
) -> dict[str, Any]:
    with lock:
        return {
            "input_tokens": int(state.get("input_tokens") or 0),
            "output_tokens": int(state.get("output_tokens") or 0),
            "estimated_cost_usd": round(
                float(state.get("estimated_cost_usd") or 0.0), 8
            ),
            "max_cost_usd": max_cost_usd,
            "budget_exhausted": bool(state.get("budget_exhausted")),
        }


def _append_trace(path: Path | None, value: dict[str, Any], lock: threading.Lock) -> None:
    if path is None:
        return
    with lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(value, ensure_ascii=False, default=str) + "\n")


def _write_capture(
    root: Path | None,
    *,
    request_index: int,
    kind: str,
    value: dict[str, Any],
    lock: threading.Lock,
) -> None:
    """Persist public model traffic without headers or credentials."""

    if root is None:
        return
    with lock:
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{request_index:03d}_{kind}.json"
        path.write_text(
            json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )


def _error_excerpt(value: Any) -> str:
    if isinstance(value, dict):
        error = value.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])[:1000]
        if error:
            return str(error)[:1000]
        if value.get("message"):
            return str(value["message"])[:1000]
    return str(value)[:1000]


def _anthropic_error(value: Any) -> dict[str, Any]:
    return {
        "type": "error",
        "error": {"type": "api_error", "message": _error_excerpt(value)},
    }
