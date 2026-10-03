from __future__ import annotations

import copy
import gzip
import json
import math
import re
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


def interval_union_seconds(intervals: list[tuple[float, float]]) -> float:
    """Return wall-clock coverage of possibly overlapping monotonic intervals."""
    total = 0.0
    current_start: float | None = None
    current_end: float | None = None
    for start, end in sorted(intervals):
        if current_start is None:
            current_start, current_end = start, end
        elif start <= (current_end or start):
            current_end = max(current_end or end, end)
        else:
            total += max(0.0, (current_end or current_start) - current_start)
            current_start, current_end = start, end
    if current_start is not None:
        total += max(0.0, (current_end or current_start) - current_start)
    return total


def clip_intervals_to_window(
    intervals: list[tuple[float, float]],
    window: tuple[float, float] | None,
) -> tuple[list[tuple[float, float]], int, bool]:
    """Clip monotonic request intervals to an adapter's measured window.

    The returned tuple contains the clipped intervals, the number of intervals
    that crossed a window boundary, and whether the window itself was valid.
    A crossing interval is still useful for a conservative wall-time estimate,
    but it makes the estimate incomplete because the adapter did not observe
    the whole upstream request.
    """
    if window is None:
        return list(intervals), 0, False
    start, end = window
    if not math.isfinite(start) or not math.isfinite(end) or end < start:
        return [], len(intervals), False
    clipped: list[tuple[float, float]] = []
    outside_count = 0
    for interval_start, interval_end in intervals:
        if not math.isfinite(interval_start) or not math.isfinite(interval_end):
            outside_count += 1
            continue
        if interval_start < start or interval_end > end:
            outside_count += 1
        clipped_start = max(interval_start, start)
        clipped_end = min(interval_end, end)
        if clipped_end > clipped_start:
            clipped.append((clipped_start, clipped_end))
    return clipped, outside_count, True


@dataclass(frozen=True)
class TokenCostBudget:
    """Configured currency, not provider/SDK USD. Checked between requests.

    Already admitted requests may finish over the threshold. Never interrupt
    an executing local tool or discard a response to manufacture a hard cap.
    """
    limit: float
    unit: str
    input_rate: float
    output_rate: float
    cache_read_rate: float
    cache_write_rate: float
    reserve_requests: bool = False

    def __post_init__(self):
        for value in (self.limit, self.input_rate, self.output_rate,
                      self.cache_read_rate, self.cache_write_rate):
            if isinstance(value, bool) or not math.isfinite(value) or value < 0:
                raise ValueError('Cost budget and rates must be finite nonnegative numbers')
        if self.limit <= 0 or not self.unit.strip():
            raise ValueError('Cost budget requires a positive limit and explicit unit')
        if max(self.input_rate, self.output_rate, self.cache_read_rate, self.cache_write_rate) <= 0:
            raise ValueError('Cost budget cannot use all-zero rates')
        if not isinstance(self.reserve_requests, bool):
            raise ValueError('reserve_requests must be a bool')

    def cost(self, usage: UsageMetrics) -> float:
        return (usage.input_tokens * self.input_rate + usage.output_tokens * self.output_rate
                + usage.cache_read_tokens * self.cache_read_rate
                + usage.cache_write_tokens * self.cache_write_rate) / 1e6

    def request_reservation(self, raw: bytes, encoding: str = '') -> float:
        """Conservative configured-rate bound, not a gateway billing guarantee.

        Four UTF-8 bytes-as-tokens allowances cover framing/cache accounting;
        output reserves the full max_tokens. Unknown request shape fails closed.
        Actual usage is retained and checked against this assumption on return.
        """
        if not self.reserve_requests:
            return 0.0
        body = gzip.decompress(raw) if encoding.casefold() == 'gzip' else raw
        payload = json.loads(body)
        maximum = payload.get('max_tokens') if isinstance(payload, dict) else None
        if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum <= 0:
            raise ValueError('cost-reserved requests require a positive max_tokens')
        rate = max(self.input_rate, self.cache_read_rate, self.cache_write_rate)
        return (4 * len(body) * rate + maximum * self.output_rate) / 1e6


@dataclass
class _CallState:
    limit: int
    trace_path: Path | None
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
    observed_models: set[str] = field(default_factory=set)
    cache_observation_count: int = 0
    cache_hit_call_count: int = 0
    cache_write_call_count: int = 0
    cache_miss_after_warmup_count: int = 0
    effective_input_tokens: int = 0
    upstream_wait_seconds: float = 0.0
    request_intervals: list[tuple[float, float]] = field(default_factory=list)
    in_flight_started: dict[int, float] = field(default_factory=dict)
    timing_missing_count: int = 0
    # Every reserved request has an entry, including requests that have not
    # reached the upstream socket yet.  This is the single source of truth for
    # shutdown/drain accounting; ``in_flight_started`` only records intervals
    # after forwarding begins.
    reserved_calls: dict[int, str] = field(default_factory=dict)
    closing: bool = False
    closing_rejection_count: int = 0
    cost_budget: TokenCostBudget | None = None
    cost_stop_reason: str | None = None
    cost_accounting_incomplete: bool = False
    request_reservations: dict[int, float] = field(default_factory=dict)

    def reserve(self, request_cost: float = 0.0) -> int | None:
        with self.lock:
            if self.closing or self.operational_halt_reason is not None:
                if self.closing:
                    self.closing_rejection_count += 1
                return None
            if self.cost_budget is not None:
                if self.cost_accounting_incomplete:
                    self.cost_stop_reason = 'token_cost_accounting_incomplete'
                elif self.cost_budget.cost(self.usage) >= self.cost_budget.limit:
                    self.cost_stop_reason = 'token_cost_limit_reached'
                elif (self.cost_budget.reserve_requests and
                      self.cost_budget.cost(self.usage) + sum(self.request_reservations.values())
                      + request_cost > self.cost_budget.limit):
                    self.cost_stop_reason = 'token_cost_reservation_insufficient'
                if self.cost_stop_reason:
                    return None
            if self.reserved_total >= self.limit:
                self.limit_reached = True
                return None
            self.next_call_index += 1
            self.in_flight += 1
            self.reserved_total += 1
            self.reserved_calls[self.next_call_index] = "reserved"
            if self.cost_budget is not None and self.cost_budget.reserve_requests:
                self.request_reservations[self.next_call_index] = request_cost
            return self.next_call_index

    def begin_closing(self) -> None:
        """Close local request admission before taking an accounting snapshot."""

        with self.lock:
            self.closing = True

    def complete(
        self,
        *,
        successful: bool,
        usage: UsageMetrics | None = None,
        status_code: int | None = None,
        error: str | None = None,
        observed_models: list[str] | None = None,
        call_index: int | None = None,
        upstream_finished_at: float | None = None,
        upstream_wait_seconds: float | None = None,
    ) -> None:
        with self.lock:
            measured_wait = 0.0
            reservation = self.request_reservations.pop(call_index, None)
            if (reservation is not None and usage is not None and self.cost_budget is not None
                    and self.cost_budget.cost(usage) > reservation):
                self.cost_stop_reason = 'token_cost_reservation_assumption_exceeded'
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
            if usage is not None:
                effective_input = (
                    usage.input_tokens
                    + usage.cache_read_tokens
                    + usage.cache_write_tokens
                )
                if successful and effective_input > 0:
                    if (
                        self.cache_observation_count > 0
                        and usage.cache_read_tokens == 0
                    ):
                        self.cache_miss_after_warmup_count += 1
                    self.cache_observation_count += 1
                    self.effective_input_tokens += effective_input
                    if usage.cache_read_tokens > 0:
                        self.cache_hit_call_count += 1
                    if usage.cache_write_tokens > 0:
                        self.cache_write_call_count += 1
                self.usage.input_tokens += usage.input_tokens
                self.usage.output_tokens += usage.output_tokens
                self.usage.cache_read_tokens += usage.cache_read_tokens
                self.usage.cache_write_tokens += usage.cache_write_tokens
                if usage.reported_cost_usd is not None:
                    self.usage.reported_cost_usd = (
                        (self.usage.reported_cost_usd or 0.0)
                        + usage.reported_cost_usd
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
            if (successful or (status_code is not None and 200 <= status_code < 300)) and self.cost_budget is not None and (
                usage is None or sum((usage.input_tokens, usage.output_tokens,
                                      usage.cache_read_tokens, usage.cache_write_tokens)) == 0
            ):
                self.cost_accounting_incomplete = True
            self.observed_models.update(observed_models or [])

    def cost_snapshot(self) -> dict[str, Any] | None:
        with self.lock:
            if self.cost_budget is None:
                return None
            return {**asdict(self.cost_budget), 'estimated_spend': self.cost_budget.cost(self.usage),
                    'in_flight_reserved_cost': sum(self.request_reservations.values()),
                    'stop_reason': self.cost_stop_reason,
                    'accounting_complete': not self.cost_accounting_incomplete,
                    'enforcement': ('conservative_request_reservations; gateway_usage_assumption'
                                    if self.cost_budget.reserve_requests else
                                    'between_request_admission; admitted_requests_may_overshoot'),
                    'actual_billing': False}

    def append_trace(self, value: dict[str, Any]) -> None:
        if self.trace_path is None:
            return
        with self.lock:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            with self.trace_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(value, ensure_ascii=False, default=str) + "\n")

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

    @staticmethod
    def _interval_union_seconds(
        intervals: list[tuple[float, float]],
    ) -> float:
        return interval_union_seconds(intervals)

    def timing_snapshot(
        self,
        window: tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            intervals = list(self.request_intervals)
            in_flight = len(
                set(self.reserved_calls).union(self.in_flight_started)
            )
            missing = self.timing_missing_count
            cumulative = self.upstream_wait_seconds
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
                self._interval_union_seconds(clipped), 6
            ),
            "provider_request_interval_count": len(intervals),
            "provider_request_interval_clipped_count": outside_count,
            "provider_window_known": window_known,
            "provider_in_flight_count": in_flight,
            "provider_timing_missing_interval_count": missing,
            "provider_timing_complete": timing_complete,
            # All endpoints are known after drain. Clipping a completed
            # interval to a known delivery window loses no WITHIN-window time,
            # even when the provider finishes a stream after model submission.
            "provider_window_timing_complete": bool(window_known and in_flight == 0 and missing == 0),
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
                "proxy_stream_body_forwarding_is_inside_interval"
            ),
        }

    def accounting_snapshot(
        self,
        window: tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        """Copy usage, counts, pending requests and timing under one lock."""

        with self.lock:
            timing = self.timing_snapshot(window)
            usage = asdict(self.usage)
            pending = [
                {
                    "call_index": int(index),
                    "state": str(self.reserved_calls.get(index, "forwarded")),
                }
                for index in sorted(
                    set(self.reserved_calls).union(self.in_flight_started)
                )
            ]
            return {
                "usage": usage,
                "model_call_count": int(self.count),
                "forwarded_attempt_count": int(self.forwarded),
                "reserved_request_count": int(self.reserved_total),
                "call_limit_reached": bool(self.limit_reached),
                "token_cost_budget": self.cost_snapshot(),
                "operational_halt_reason": self.operational_halt_reason,
                "observed_models": sorted(self.observed_models),
                "timing": timing,
                "pending_calls": pending,
                "closing": bool(self.closing),
                "closing_rejection_count": int(self.closing_rejection_count),
            }


@dataclass(frozen=True)
class NativeMessagesPolicy:
    """Transport-only controls for a native Anthropic Messages trajectory."""

    thinking: dict[str, Any] | None = None
    output_config: dict[str, Any] | None = None
    cache_control: dict[str, Any] | None = None
    require_messages_endpoint: bool = True

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "transport": "anthropic_messages_native",
            "thinking": copy.deepcopy(self.thinking),
            "output_config": copy.deepcopy(self.output_config),
            "cache_control": copy.deepcopy(self.cache_control),
            "require_messages_endpoint": self.require_messages_endpoint,
            "upstream_connection_scope": "one_persistent_session_per_task",
        }


def native_messages_policy_for_model(
    model: str,
    *,
    effort: str = "medium",
    cache_ttl: str = "5m",
) -> NativeMessagesPolicy | None:
    """Build the native request policy without changing prompt semantics.

    Claude 4.6+ uses adaptive thinking. Older Claude models retain the
    thinking object emitted by their SDK, while still receiving automatic
    prompt caching. Non-Claude aliases are left untouched because compatible
    gateways may define different reasoning fields for them.
    """

    if "claude" not in str(model).strip().casefold():
        return None
    normalized_effort = str(effort or "medium").strip().casefold()
    if normalized_effort not in {"low", "medium", "high", "max"}:
        raise ValueError(f"Unsupported Claude effort: {effort!r}")
    normalized_ttl = str(cache_ttl or "5m").strip().casefold()
    if normalized_ttl not in {"5m", "1h"}:
        raise ValueError(f"Unsupported prompt-cache TTL: {cache_ttl!r}")
    cache_control: dict[str, Any] = {"type": "ephemeral"}
    if normalized_ttl == "1h":
        cache_control["ttl"] = "1h"
    adaptive = _claude_supports_adaptive_thinking(model)
    return NativeMessagesPolicy(
        thinking=(
            {"type": "adaptive", "display": "omitted"}
            if adaptive
            else None
        ),
        output_config=(
            {"effort": normalized_effort}
            if adaptive
            else None
        ),
        cache_control=cache_control,
    )


def _claude_supports_adaptive_thinking(model: str) -> bool:
    normalized = str(model).strip().casefold().replace("_", "-")
    match = re.search(
        r"claude(?:-[a-z]+)*-(\d+)(?:[.-](\d+))?",
        normalized,
    )
    if match is None:
        return False
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return major >= 5 or (major == 4 and minor >= 6)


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
        upstream_extra_body: dict[str, Any] | None = None,
        native_messages_policy: NativeMessagesPolicy | None = None,
        cost_budget: TokenCostBudget | None = None,
    ) -> None:
        if model_call_limit < 1:
            raise ValueError("model_call_limit must be positive")
        self.upstream_base_url = upstream_base_url.rstrip("/")
        self.host = host
        self.port = port
        self.upstream_extra_body = copy.deepcopy(upstream_extra_body or {})
        self.native_messages_policy = native_messages_policy
        forbidden = {"model", "messages", "input", "system", "tools"}
        overlap = forbidden.intersection(self.upstream_extra_body)
        if overlap:
            raise ValueError(
                "upstream_extra_body cannot replace request semantics: "
                + ", ".join(sorted(overlap))
            )
        self._state = _CallState(model_call_limit, trace_path)
        self._state.cost_budget = cost_budget
        self._session = requests.Session()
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
    def cost_stop_reason(self) -> str | None:
        with self._state.lock:
            return self._state.cost_stop_reason

    @property
    def operational_halt_reason(self) -> str | None:
        with self._state.lock:
            return self._state.operational_halt_reason

    @property
    def usage(self) -> UsageMetrics:
        with self._state.lock:
            return UsageMetrics(**asdict(self._state.usage))

    @property
    def upstream_wait_seconds(self) -> float:
        with self._state.lock:
            return self._state.upstream_wait_seconds

    def timing_snapshot(
        self,
        window: tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        return self._state.timing_snapshot(window)

    def accounting_snapshot(
        self,
        window: tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        return copy.deepcopy(self._state.accounting_snapshot(window))

    def wait_for_drain(self, timeout_seconds: float = 5.0) -> bool:
        """Wait for already-forwarded handlers before taking final accounting.

        This is deliberately a bounded accounting barrier, not a new model
        call and not a retry policy.  A false result means the final record
        must carry ``accounting_pending``; callers must not turn unknown usage
        into zero or rerun the task.
        """

        self._state.begin_closing()
        deadline = time.perf_counter() + max(0.0, float(timeout_seconds))
        while True:
            with self._state.lock:
                pending = bool(self._state.reserved_calls)
            if not pending:
                return True
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return False
            time.sleep(min(0.01, remaining))

    @property
    def pending_call_indices(self) -> list[int]:
        """Return bounded public call ids for an incomplete accounting record."""

        with self._state.lock:
            return sorted(
                int(index)
                for index in set(self._state.reserved_calls).union(
                    self._state.in_flight_started
                )
            )

    @property
    def observed_models(self) -> list[str]:
        with self._state.lock:
            return sorted(self._state.observed_models)

    @property
    def request_policy(self) -> dict[str, Any] | None:
        policy = self.native_messages_policy
        return policy.to_audit_dict() if policy is not None else None

    @property
    def cache_health(self) -> dict[str, Any]:
        with self._state.lock:
            effective = int(self._state.effective_input_tokens)
            cached = int(self._state.usage.cache_read_tokens)
            observations = int(self._state.cache_observation_count)
            return {
                "observed_call_count": observations,
                "cache_hit_call_count": int(self._state.cache_hit_call_count),
                "cache_write_call_count": int(self._state.cache_write_call_count),
                "cache_miss_after_warmup_count": int(
                    self._state.cache_miss_after_warmup_count
                ),
                "cache_hit_call_rate_after_first": round(
                    # The first request can already hit a shared cache. Its
                    # hit must not be divided by an after-first denominator.
                    (max(0, observations - 1) - int(self._state.cache_miss_after_warmup_count))
                    / max(1, observations - 1),
                    6,
                ),
                "cache_read_token_rate": round(cached / max(1, effective), 6),
                "effective_input_tokens": effective,
            }

    def __enter__(self) -> "ProviderCallProxy":
        handler = _handler(
            self.upstream_base_url,
            self._state,
            self.upstream_extra_body,
            self.native_messages_policy,
            self._session,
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
        self._state.begin_closing()
        if self._server is not None:
            shutdown_thread = threading.Thread(
                target=self._server.shutdown,
                name="tableflow-provider-call-proxy-shutdown",
                daemon=True,
            )
            shutdown_thread.start()
            shutdown_thread.join(timeout=5)
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._session.close()


def _handler(
    upstream_base_url: str,
    state: _CallState,
    upstream_extra_body: dict[str, Any],
    native_messages_policy: NativeMessagesPolicy | None,
    upstream_session: requests.Session,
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
            if model_call and upstream_extra_body:
                raw = _merge_request_body(
                    raw,
                    content_encoding=self.headers.get("Content-Encoding", ""),
                    extra_body=upstream_extra_body,
                )
            if model_call and native_messages_policy is not None:
                path = urlsplit(self.path).path.rstrip("/")
                if (
                    native_messages_policy.require_messages_endpoint
                    and not path.endswith("/messages")
                ):
                    state.append_trace(
                        {
                            "event": "native_messages_protocol_rejected",
                            "path": path,
                            "required_path_suffix": "/messages",
                        }
                    )
                    self._write_json(
                        400,
                        {
                            "type": "error",
                            "error": {
                                "type": "tableflow_protocol_policy_error",
                                "code": "native_messages_required",
                                "message": (
                                    "Our benchmark adapter requires native "
                                    "Anthropic Messages for this model"
                                ),
                            },
                        },
                    )
                    return
                try:
                    raw = _apply_native_messages_policy(
                        raw,
                        content_encoding=self.headers.get("Content-Encoding", ""),
                        policy=native_messages_policy,
                    )
                except ValueError as exc:
                    state.append_trace(
                        {
                            "event": "native_messages_policy_rejected",
                            "path": path,
                            "error": str(exc),
                        }
                    )
                    self._write_json(
                        400,
                        {
                            "type": "error",
                            "error": {
                                "type": "invalid_request_error",
                                "message": str(exc),
                            },
                        },
                    )
                    return
            request_contract = (
                _request_contract_metadata(
                    raw,
                    content_encoding=self.headers.get("Content-Encoding", ""),
                )
                if model_call
                else None
            )
            request_cost = 0.0
            if model_call and state.cost_budget is not None:
                try:
                    request_cost = state.cost_budget.request_reservation(
                        raw, self.headers.get('Content-Encoding', ''))
                except (ValueError, OSError) as exc:
                    state.append_trace({'event': 'token_cost_reservation_invalid', 'error': str(exc)})
                    self._write_json(400, {'type': 'error', 'error': {
                        'type': 'tableflow_cost_budget_stop', 'message': str(exc)}})
                    return
            call_index = state.reserve(request_cost) if model_call else None
            if model_call and call_index is None:
                if state.cost_stop_reason:
                    state.append_trace({'event': 'token_cost_rejected',
                                        'budget': state.cost_snapshot()})
                    self._write_json(400, {'type': 'error', 'error': {
                        'type': 'tableflow_cost_budget_stop',
                        'message': state.cost_stop_reason + '; task budget stopped; do not retry'}})
                    return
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
                with state.lock:
                    closing = bool(state.closing)
                if closing:
                    state.append_trace(
                        {
                            "event": "accounting_closed_rejected",
                            "path": urlsplit(self.path).path,
                            "reason": "provider_accounting_barrier_closed",
                        }
                    )
                    self._write_json(
                        503,
                        {
                            "type": "error",
                            "error": {
                                "type": "tableflow_bench_accounting_closed",
                                "message": "Provider accounting is closed for this task; no retry is requested",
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
            upstream_started = time.perf_counter()
            if model_call:
                state.begin_upstream(call_index, upstream_started)
            try:
                upstream = upstream_session.request(
                    self.command,
                    target,
                    headers=headers,
                    data=raw,
                    stream=True,
                    timeout=(15, 900),
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                upstream_finished = time.perf_counter()
                if model_call:
                    state.complete(
                        successful=False,
                        error=f"{type(exc).__name__}: {exc}",
                        call_index=call_index,
                        upstream_finished_at=upstream_finished,
                    )
                state.append_trace(
                    {
                        "event": "provider_error",
                        "call_index": call_index,
                        "path": urlsplit(self.path).path,
                        "error_type": type(exc).__name__,
                        "duration_sec": round(
                            upstream_finished - upstream_started, 6
                        ),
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
            try:
                self.send_response(upstream.status_code)
                for key, value in upstream.headers.items():
                    if key.lower() not in _HOP_BY_HOP_HEADERS | {"content-encoding"}:
                        self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError) as exc:
                # A client can time out or cancel while the upstream response is
                # still being opened.  Treat that as a transport failure and
                # close the upstream response; do not let BaseHTTPRequestHandler
                # print a traceback or leave the call state in-flight.
                upstream_finished = time.perf_counter()
                upstream.close()
                self.close_connection = True
                error = f"{type(exc).__name__}: client disconnected before response headers"
                if model_call:
                    state.complete(
                        successful=False,
                        status_code=upstream.status_code,
                        error=error,
                        call_index=call_index,
                        upstream_finished_at=upstream_finished,
                    )
                    state.append_trace(
                        {
                            "event": "client_disconnect",
                            "call_index": call_index,
                            "path": urlsplit(self.path).path,
                            "status_code": upstream.status_code,
                            "error": error,
                            "duration_sec": round(
                                upstream_finished - upstream_started, 3
                            ),
                        }
                    )
                return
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

            upstream_finished = time.perf_counter()

            try:
                usage = extract_response_usage(
                    bytes(payload), upstream.headers.get("Content-Type", "")
                )
                observed_models = extract_response_models(
                    bytes(payload), upstream.headers.get("Content-Type", "")
                )
                response_error = (
                    response_error_excerpt(
                        bytes(payload), upstream.headers.get("Content-Type", "")
                    )
                    if upstream.status_code >= 400
                    else None
                )
            except Exception as exc:  # keep the reserved call from leaking
                usage = UsageMetrics()
                observed_models = []
                response_error = f"response_accounting_parse_error: {type(exc).__name__}: {exc}"
                stream_error = stream_error or response_error
            if model_call:
                state.complete(
                    successful=(
                        stream_error is None
                        and 200 <= upstream.status_code < 300
                    ),
                    usage=usage,
                    status_code=upstream.status_code,
                    error=response_error or stream_error,
                    observed_models=observed_models,
                    call_index=call_index,
                    upstream_finished_at=upstream_finished,
                )
                state.append_trace(
                    {
                        "event": "model_call",
                        "call_index": call_index,
                        "path": urlsplit(self.path).path,
                        "status_code": upstream.status_code,
                        "duration_sec": round(upstream_finished - upstream_started, 3),
                        "request_bytes": len(raw),
                        "request_contract": request_contract,
                        "stream_error": stream_error,
                        "response_error": response_error,
                        "usage": asdict(usage),
                        "usage_audit": response_usage_audit(
                            bytes(payload), upstream.headers.get("Content-Type", "")
                        ),
                        "cache_read_token_rate": round(
                            usage.cache_read_tokens
                            / max(
                                1,
                                usage.input_tokens
                                + usage.cache_read_tokens
                                + usage.cache_write_tokens,
                            ),
                            6,
                        ),
                        "thinking_tokens": extract_response_thinking_tokens(
                            bytes(payload),
                            upstream.headers.get("Content-Type", ""),
                        ),
                        "response_models": observed_models,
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


def _merge_request_body(
    raw: bytes,
    *,
    content_encoding: str,
    extra_body: dict[str, Any],
) -> bytes:
    compressed = content_encoding.strip().lower() == "gzip"
    decoded = gzip.decompress(raw) if compressed else raw
    try:
        body = json.loads(decoded.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, OSError) as exc:
        raise ValueError("Cannot apply provider extra body to a non-JSON request") from exc
    if not isinstance(body, dict):
        raise ValueError("Cannot apply provider extra body to a non-object request")
    body.update(copy.deepcopy(extra_body))
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return gzip.compress(encoded) if compressed else encoded


def _apply_native_messages_policy(
    raw: bytes,
    *,
    content_encoding: str,
    policy: NativeMessagesPolicy,
) -> bytes:
    compressed = content_encoding.strip().lower() == "gzip"
    decoded = gzip.decompress(raw) if compressed else raw
    try:
        body = json.loads(decoded.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, OSError) as exc:
        raise ValueError("Cannot apply native Messages policy to invalid JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("Cannot apply native Messages policy to a non-object request")
    if policy.thinking is not None:
        body["thinking"] = copy.deepcopy(policy.thinking)
    if policy.output_config is not None:
        existing = body.get("output_config")
        if existing is not None and not isinstance(existing, dict):
            raise ValueError("Messages output_config must be an object")
        merged_output = copy.deepcopy(existing or {})
        merged_output.update(copy.deepcopy(policy.output_config))
        body["output_config"] = merged_output
    if policy.cache_control is not None:
        existing_cache = body.get("cache_control")
        if existing_cache is None:
            body["cache_control"] = copy.deepcopy(policy.cache_control)
        elif existing_cache != policy.cache_control:
            raise ValueError(
                "Messages cache_control conflicts with the benchmark cache policy"
            )
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return gzip.compress(encoded) if compressed else encoded


def _request_contract_metadata(
    raw: bytes,
    *,
    content_encoding: str,
) -> dict[str, Any]:
    compressed = content_encoding.strip().lower() == "gzip"
    decoded = gzip.decompress(raw) if compressed else raw
    try:
        body = json.loads(decoded.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, OSError):
        return {"json": False}
    if not isinstance(body, dict):
        return {"json": False}
    thinking = body.get("thinking")
    output_config = body.get("output_config")
    return {
        "json": True,
        "model": str(body.get("model") or ""),
        "stream": bool(body.get("stream")),
        "message_count": len(body.get("messages") or []),
        "tool_count": len(body.get("tools") or []),
        "thinking": copy.deepcopy(thinking) if isinstance(thinking, dict) else None,
        "output_effort": (
            str(output_config.get("effort") or "")
            if isinstance(output_config, dict)
            else ""
        ),
        "cache_control": copy.deepcopy(body.get("cache_control")),
        "block_cache_control_count": _count_block_cache_controls(body),
    }


def _count_block_cache_controls(value: Any) -> int:
    if isinstance(value, dict):
        return int("cache_control" in value) + sum(
            _count_block_cache_controls(item)
            for key, item in value.items()
            if key != "cache_control"
        )
    if isinstance(value, list):
        return sum(_count_block_cache_controls(item) for item in value)
    return 0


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
    streaming = "text/event-stream" in content_type.lower()
    if streaming:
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
        usage = usage_from_provider_mapping(candidate, complete_snapshot=not streaming)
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
        if usage.reported_credit_usage is not None:
            result.reported_credit_usage = max(
                result.reported_credit_usage or 0.0,
                usage.reported_credit_usage,
            )
            result.reported_credit_unit = usage.reported_credit_unit
    return result


def _raw_usage_audit_fields(candidate: dict[str, Any]) -> dict[str, Any]:
    """Token-only provenance, not arbitrary response content or credentials.

    Keep zero and separate overlapping provider aliases. This is evidence for
    diagnosis only; it does not reinterpret usage or change budget admission.
    Unknown/detail keys and invalid counter values are deliberately excluded.
    """
    counters = (
        "input_tokens", "input", "prompt_tokens", "output_tokens", "output",
        "completion_tokens", "total_tokens", "cache_read_input_tokens",
        "cached_input_tokens", "cache_creation_input_tokens", "cache_write_input_tokens",
        "claude_cache_creation_1_h_tokens", "claude_cache_creation_5_m_tokens",
    )
    details = {
        "prompt_tokens_details": ("cached_tokens", "cached_creation_tokens"),
        "input_tokens_details": ("cached_tokens", "cached_creation_tokens"),
        "completion_tokens_details": ("reasoning_tokens", "thinking_tokens"),
        "output_tokens_details": ("reasoning_tokens", "thinking_tokens"),
        "cache_creation": ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"),
    }
    raw = {key: candidate[key] for key in counters
           if type(candidate.get(key)) is int and candidate[key] >= 0}
    for key, allowed in details.items():
        value = candidate.get(key)
        if isinstance(value, dict):
            raw[key] = {name: value[name] for name in allowed
                        if type(value.get(name)) is int and value[name] >= 0}
    for key in ("usage_semantic", "usage_source"):
        value = candidate.get(key)
        if (isinstance(value, str) and 0 < len(value) <= 96
                and re.fullmatch(r"[A-Za-z0-9_.:/-]+", value)
                and not value.lower().startswith(("sk-", "bearer", "secret", "token"))):
            raw[key] = value
    return raw


def response_usage_audit(payload: bytes, content_type: str) -> dict[str, Any]:
    """Record usage boundaries without changing the conservative budget ledger."""
    snapshots: list[dict[str, Any]] = []
    response_ids: list[str] = []
    complete = False
    values: list[Any] = []
    streaming = "text/event-stream" in content_type.lower()
    if streaming:
        for line in payload.decode("utf-8", "replace").splitlines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                complete = True
                continue
            try:
                values.append(json.loads(raw))
            except (ValueError, TypeError):
                continue
    else:
        try:
            values.append(json.loads(payload.decode("utf-8", "replace")))
        except (ValueError, TypeError):
            pass
    for value in values:
        if not isinstance(value, dict):
            continue
        if value.get("type") in {"message_stop", "response.completed"}:
            complete = True
        if not streaming and value.get("stop_reason"):
            complete = True
        for container in [value, value.get("message"), value.get("response")]:
            if isinstance(container, dict) and isinstance(container.get("id"), str):
                if container["id"] not in response_ids:
                    response_ids.append(container["id"])
        for candidate in _usage_candidates(value):
            snapshots.append({"event_type": value.get("type"),
                              "usage": asdict(usage_from_provider_mapping(
                                  candidate, complete_snapshot=not streaming)),
                              "present_fields": sorted(candidate),
                              "raw_usage_fields": _raw_usage_audit_fields(candidate)})
    aliases = {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
               "cache_read_tokens": "cache_read_input_tokens",
               "cache_write_tokens": "cache_creation_input_tokens"}
    decreases = [field for field, raw_name in aliases.items() if any(
        b["usage"][field] < a["usage"][field]
        and raw_name in b["present_fields"] and raw_name in a["present_fields"]
        for a, b in zip(snapshots, snapshots[1:])
    )]
    return {"schema": "tableflow.provider-usage-audit.v1",
            "response_ids": response_ids, "stream_complete": complete,
            "snapshots": snapshots, "fields_decreasing": decreases,
            "admission_aggregation": "fieldwise_maximum_unchanged",
            "billing_verified": False,
            "raw_usage_policy": "allowlisted nonnegative token counters and bounded semantic markers; diagnostic only; no response content or admission change"}


def extract_response_models(payload: bytes, content_type: str) -> list[str]:
    values: list[Any] = []
    if "text/event-stream" in content_type.lower():
        for line in payload.decode("utf-8", "replace").splitlines():
            if not line.startswith("data:"):
                continue
            text = line[5:].strip()
            if not text or text == "[DONE]":
                continue
            try:
                values.append(json.loads(text))
            except json.JSONDecodeError:
                continue
    else:
        try:
            values.append(json.loads(payload.decode("utf-8", "replace")))
        except (UnicodeError, json.JSONDecodeError):
            pass

    observed: set[str] = set()
    for value in values:
        if not isinstance(value, dict):
            continue
        candidates = [value]
        candidates.extend(
            nested
            for key in ("message", "response")
            if isinstance((nested := value.get(key)), dict)
        )
        for candidate in candidates:
            model = candidate.get("model")
            if isinstance(model, str) and model.strip():
                observed.add(model.strip())
    return sorted(observed)


def extract_response_thinking_tokens(payload: bytes, content_type: str) -> int:
    candidates: list[dict[str, Any]] = []
    if "text/event-stream" in content_type.lower():
        for line in payload.decode("utf-8", "replace").splitlines():
            if not line.startswith("data:"):
                continue
            text = line[5:].strip()
            if not text or text == "[DONE]":
                continue
            try:
                candidates.extend(_usage_candidates(json.loads(text)))
            except json.JSONDecodeError:
                continue
    else:
        try:
            candidates.extend(
                _usage_candidates(json.loads(payload.decode("utf-8", "replace")))
            )
        except (UnicodeError, json.JSONDecodeError):
            pass
    result = 0
    for candidate in candidates:
        details = candidate.get("output_tokens_details")
        if isinstance(details, dict):
            result = max(result, _int(details.get("thinking_tokens")))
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


def _explicit_openai_uncached_input(
    data: dict[str, Any], *, raw_input: int, cached: int, created: int,
) -> int | None:
    """Subtract creation only from a proved total-input representation.

    Native Anthropic input_tokens are already uncached. A model name, source
    label, incomplete details or conflicting aliases must not change that
    interpretation. Require the explicit gateway semantic marker and consistent
    integer counters; otherwise the existing conservative projection remains.
    """
    if data.get("usage_semantic") != "openai":
        return None
    total = data.get("prompt_tokens")
    if type(total) is not int or total < 0 or total != raw_input:
        return None
    detail_keys = ("prompt_tokens_details", "input_tokens_details")
    if any(key in data and not isinstance(data[key], dict) for key in detail_keys):
        return None
    details = [data[key] for key in detail_keys
               if isinstance(data.get(key), dict)]
    if not any("cached_tokens" in item and "cached_creation_tokens" in item
               for item in details):
        return None
    groups = [
        (data, ("input_tokens", "input"), total),
        (data, ("cache_read_input_tokens", "cached_input_tokens"), cached),
        (data, ("cache_creation_input_tokens", "cache_write_input_tokens"), created),
    ]
    for item in details:
        groups.extend(((item, ("cached_tokens",), cached),
                       (item, ("cached_creation_tokens",), created)))
    for container, keys, expected in groups:
        for key in keys:
            if key in container and (type(container[key]) is not int
                                     or container[key] < 0 or container[key] != expected):
                return None
    # The optional TTL split is corroboration, not an additional charge.
    ttl_keys = ("claude_cache_creation_1_h_tokens", "claude_cache_creation_5_m_tokens")
    if any(key in data for key in ttl_keys):
        ttl = [data.get(key) for key in ttl_keys]
        if any(type(value) is not int or value < 0 for value in ttl):
            return None
        if sum(ttl) != created:
            return None
    if "cache_creation" in data:
        split = data["cache_creation"]
        if not isinstance(split, dict):
            return None
        ttl = [split.get(key) for key in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")]
        if any(type(value) is not int or value < 0 for value in ttl) or sum(ttl) != created:
            return None
    if total < cached + created:
        return None
    return total - cached - created


def usage_from_provider_mapping(value: Any, *, complete_snapshot: bool = True) -> UsageMetrics:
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
    created = _int(
        data.get("cache_creation_input_tokens")
        or data.get("cache_write_input_tokens")
        or prompt_details.get("cached_creation_tokens")
        or input_details.get("cached_creation_tokens")
    )
    uncached = (_explicit_openai_uncached_input(
        data, raw_input=raw_input, cached=cached, created=created,
    ) if complete_snapshot else None)
    if uncached is not None:
        raw_input = uncached
    elif cached and cached <= raw_input and (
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
        cache_write_tokens=created,
        reported_cost_usd=_float_or_none(
            data.get("total_cost_usd") or data.get("cost_usd")
        ),
        reported_credit_usage=_float_or_none(data.get("credit_usage")),
        reported_credit_unit=(
            str(data.get("credit_unit"))
            if data.get("credit_unit") is not None
            else None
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
