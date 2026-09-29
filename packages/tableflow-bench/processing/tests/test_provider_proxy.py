from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
import pytest

from tableflow_bench.processing.provider_proxy import (
    _CallState,
    ProviderCallProxy,
    extract_response_models,
    extract_response_usage,
    native_messages_policy_for_model,
)


@pytest.mark.parametrize('observations,hits,misses,expected', [
    (8,8,0,1.0), (2,1,1,0.0), (2,1,0,1.0), (1,1,0,0.0), (0,0,0,0.0)])
def test_cache_health_after_first_uses_matching_cohort(observations, hits, misses, expected):
    proxy = ProviderCallProxy('http://offline.invalid', model_call_limit=50)
    proxy._state.cache_observation_count = observations
    proxy._state.cache_hit_call_count = hits
    proxy._state.cache_miss_after_warmup_count = misses
    assert proxy.cache_health['cache_hit_call_rate_after_first'] == expected


class _UpstreamHandler(BaseHTTPRequestHandler):
    calls = 0
    last_body: dict[str, object] | None = None

    def do_POST(self) -> None:  # noqa: N802
        type(self).calls += 1
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        type(self).last_body = json.loads(raw)
        payload = json.dumps(
            {
                "model": "claude-sonnet-5",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 3,
                    "prompt_tokens_details": {"cached_tokens": 4},
                },
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class _FailingUpstreamHandler(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self) -> None:  # noqa: N802
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        payload = json.dumps(
            {"error": {"message": "diagnostic gateway failure"}}
        ).encode("utf-8")
        self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class _UnavailableRouteHandler(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self) -> None:  # noqa: N802
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        payload = json.dumps(
            {"error": {"message": "分组 kiro 下模型的可用渠道不存在（retry）"}},
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class _StickySessionHandler(BaseHTTPRequestHandler):
    cookies: list[str] = []

    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        type(self).cookies.append(str(self.headers.get("Cookie") or ""))
        payload = json.dumps(
            {
                "model": "claude-sonnet-5",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 3, "output_tokens": 1},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        if len(type(self).cookies) == 1:
            self.send_header("Set-Cookie", "route=stable; Path=/")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class ProviderCallProxyTests(unittest.TestCase):
    def test_timing_snapshot_uses_interval_union_not_cumulative_sum(self) -> None:
        state = _CallState(limit=10, trace_path=None)
        state.request_intervals = [(0.0, 10.0), (2.0, 12.0)]
        state.upstream_wait_seconds = 20.0

        snapshot = state.timing_snapshot((0.0, 12.0))

        self.assertEqual(snapshot["provider_wait_seconds"], 20.0)
        self.assertEqual(snapshot["provider_wait_wall_seconds"], 12.0)
        self.assertTrue(snapshot["provider_timing_complete"])
        self.assertTrue(snapshot["provider_window_known"])
        self.assertEqual(snapshot["provider_request_interval_clipped_count"], 0)

    def test_timing_snapshot_clips_intervals_crossing_adapter_window(self) -> None:
        state = _CallState(limit=10, trace_path=None)
        state.request_intervals = [(0.0, 20.0)]
        state.upstream_wait_seconds = 20.0

        snapshot = state.timing_snapshot((4.0, 16.0))

        self.assertEqual(snapshot["provider_wait_seconds"], 20.0)
        self.assertEqual(snapshot["provider_wait_wall_seconds"], 12.0)
        self.assertEqual(snapshot["provider_request_interval_clipped_count"], 1)
        self.assertFalse(snapshot["provider_timing_complete"])
        self.assertEqual(
            snapshot["provider_timing_unknown_reason"],
            "request_interval_crossed_adapter_window",
        )

    def test_timing_snapshot_marks_an_in_flight_request_incomplete(self) -> None:
        state = _CallState(limit=10, trace_path=None)
        state.in_flight_started[1] = 10.0

        snapshot = state.timing_snapshot((0.0, 20.0))

        self.assertFalse(snapshot["provider_timing_complete"])
        self.assertEqual(snapshot["provider_in_flight_count"], 1)

    def test_sonnet_5_native_policy_uses_adaptive_thinking_and_cache(self) -> None:
        policy = native_messages_policy_for_model(
            "claude-sonnet-5",
            effort="medium",
        )
        self.assertIsNotNone(policy)
        assert policy is not None
        self.assertEqual(
            policy.thinking,
            {"type": "adaptive", "display": "omitted"},
        )
        self.assertEqual(policy.output_config, {"effort": "medium"})
        self.assertEqual(policy.cache_control, {"type": "ephemeral"})

    def test_native_messages_policy_rewrites_transport_fields_only(self) -> None:
        _UpstreamHandler.calls = 0
        _UpstreamHandler.last_body = None
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        messages = [{"role": "user", "content": "work"}]
        tools = [{"name": "inspect", "description": "read", "input_schema": {}}]
        try:
            with ProviderCallProxy(
                f"http://{host}:{port}",
                model_call_limit=1,
                native_messages_policy=native_messages_policy_for_model(
                    "claude-sonnet-5"
                ),
            ) as proxy:
                response = requests.post(
                    proxy.base_url + "/v1/messages",
                    json={
                        "model": "claude-sonnet-5",
                        "messages": messages,
                        "tools": tools,
                        "thinking": {"type": "enabled", "budget_tokens": 4096},
                        "output_config": {"format": "json"},
                    },
                    timeout=5,
                )
                self.assertEqual(response.status_code, 200)
                self.assertGreater(proxy.upstream_wait_seconds, 0)
                self.assertEqual(
                    (proxy.request_policy or {})["transport"],
                    "anthropic_messages_native",
                )
            body = _UpstreamHandler.last_body or {}
            self.assertEqual(body["messages"], messages)
            self.assertEqual(body["tools"], tools)
            self.assertEqual(
                body["thinking"],
                {"type": "adaptive", "display": "omitted"},
            )
            self.assertEqual(
                body["output_config"],
                {"format": "json", "effort": "medium"},
            )
            self.assertEqual(body["cache_control"], {"type": "ephemeral"})
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_native_messages_policy_rejects_chat_conversion_locally(self) -> None:
        _UpstreamHandler.calls = 0
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with ProviderCallProxy(
                f"http://{host}:{port}",
                model_call_limit=1,
                native_messages_policy=native_messages_policy_for_model(
                    "claude-sonnet-5"
                ),
            ) as proxy:
                response = requests.post(
                    proxy.base_url + "/v1/chat/completions",
                    json={"model": "claude-sonnet-5", "messages": []},
                    timeout=5,
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(proxy.forwarded_attempt_count, 0)
            self.assertEqual(_UpstreamHandler.calls, 0)
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_one_proxy_keeps_provider_session_cookie_across_turns(self) -> None:
        _StickySessionHandler.cookies = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _StickySessionHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with ProviderCallProxy(
                f"http://{host}:{port}",
                model_call_limit=2,
                native_messages_policy=native_messages_policy_for_model(
                    "claude-sonnet-5"
                ),
            ) as proxy:
                for _ in range(2):
                    response = requests.post(
                        proxy.base_url + "/v1/messages",
                        json={"model": "claude-sonnet-5", "messages": []},
                        timeout=5,
                    )
                    self.assertEqual(response.status_code, 200)
            self.assertEqual(_StickySessionHandler.cookies[0], "")
            self.assertIn("route=stable", _StickySessionHandler.cookies[1])
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_provider_extra_body_is_merged_without_replacing_messages(self) -> None:
        _UpstreamHandler.last_body = None
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with ProviderCallProxy(
                f"http://{host}:{port}",
                model_call_limit=1,
                upstream_extra_body={
                    "chat_template_kwargs": {"thinking": True}
                },
            ) as proxy:
                response = requests.post(
                    proxy.base_url + "/v1/chat/completions",
                    json={"model": "deepseek-v4-flash", "messages": [{"role": "user", "content": "work"}]},
                    timeout=5,
                )
                self.assertEqual(response.status_code, 200)
            self.assertEqual(
                (_UpstreamHandler.last_body or {})["model"],
                "deepseek-v4-flash",
            )
            self.assertEqual(
                (_UpstreamHandler.last_body or {})["messages"],
                [{"role": "user", "content": "work"}],
            )
            self.assertEqual(
                (_UpstreamHandler.last_body or {})["chat_template_kwargs"],
                {"thinking": True},
            )
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_anthropic_sse_usage_is_recorded_once_per_response(self) -> None:
        payload = (
            'event: message_start\n'
            'data: {"type":"message_start","message":{"usage":'
            '{"input_tokens":12,"cache_read_input_tokens":30,'
            '"credit_usage":0.125,"credit_unit":"credit"}}}\n\n'
            'event: message_delta\n'
            'data: {"type":"message_delta","usage":{"output_tokens":9}}\n\n'
        ).encode("utf-8")
        usage = extract_response_usage(payload, "text/event-stream")
        self.assertEqual(
            (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens),
            (12, 9, 30),
        )
        self.assertEqual(usage.reported_credit_usage, 0.125)
        self.assertEqual(usage.reported_credit_unit, "credit")

    def test_anthropic_sse_model_is_audited(self) -> None:
        payload = (
            'event: message_start\n'
            'data: {"type":"message_start","message":'
            '{"model":"claude-sonnet-5","usage":{"input_tokens":1}}}\n\n'
        ).encode("utf-8")
        self.assertEqual(
            extract_response_models(payload, "text/event-stream"),
            ["claude-sonnet-5"],
        )

    def test_hard_limit_and_transport_usage(self) -> None:
        _UpstreamHandler.calls = 0
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with tempfile.TemporaryDirectory() as temporary:
                trace = Path(temporary) / "calls.jsonl"
                with ProviderCallProxy(
                    f"http://{host}:{port}",
                    model_call_limit=2,
                    trace_path=trace,
                ) as proxy:
                    url = proxy.base_url + "/v1/chat/completions"
                    first = requests.post(url, json={"model": "test"}, timeout=5)
                    second = requests.post(url, json={"model": "test"}, timeout=5)
                    rejected = requests.post(url, json={"model": "test"}, timeout=5)
                    self.assertEqual((first.status_code, second.status_code), (200, 200))
                    self.assertEqual(rejected.status_code, 400)
                    self.assertEqual(proxy.model_call_count, 2)
                    self.assertEqual(proxy.observed_models, ["claude-sonnet-5"])
                    self.assertTrue(proxy.call_limit_reached)
                    usage = proxy.usage
                    self.assertEqual(
                        (
                            usage.input_tokens,
                            usage.output_tokens,
                            usage.cache_read_tokens,
                        ),
                        (12, 6, 8),
                    )
                events = [
                    json.loads(line)
                    for line in trace.read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual(
                    [event["event"] for event in events],
                    ["model_call", "model_call", "model_call_rejected"],
                )
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)
        self.assertEqual(_UpstreamHandler.calls, 2)

    def test_repeated_500s_capture_reason_and_trip_operational_halt(self) -> None:
        _FailingUpstreamHandler.calls = 0
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FailingUpstreamHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with tempfile.TemporaryDirectory() as temporary:
                trace = Path(temporary) / "calls.jsonl"
                with ProviderCallProxy(
                    f"http://{host}:{port}",
                    model_call_limit=50,
                    trace_path=trace,
                ) as proxy:
                    url = proxy.base_url + "/v1/messages"
                    responses = [
                        requests.post(url, json={"model": "test"}, timeout=5)
                        for _ in range(3)
                    ]
                    rejected = requests.post(
                        url, json={"model": "test"}, timeout=5
                    )
                    self.assertEqual(
                        [response.status_code for response in responses],
                        [500, 500, 500],
                    )
                    self.assertEqual(rejected.status_code, 502)
                    self.assertEqual(proxy.model_call_count, 0)
                    self.assertEqual(proxy.forwarded_attempt_count, 3)
                    self.assertIn(
                        "diagnostic gateway failure",
                        proxy.operational_halt_reason or "",
                    )
                events = [
                    json.loads(line)
                    for line in trace.read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual(_FailingUpstreamHandler.calls, 3)
                self.assertEqual(
                    [event["response_error"] for event in events[:3]],
                    ["diagnostic gateway failure"] * 3,
                )
                self.assertEqual(events[-1]["event"], "operational_halt_rejected")
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_unavailable_route_trips_halt_after_first_response(self) -> None:
        _UnavailableRouteHandler.calls = 0
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UnavailableRouteHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with ProviderCallProxy(
                f"http://{host}:{port}", model_call_limit=50
            ) as proxy:
                response = requests.post(
                    proxy.base_url + "/v1/messages",
                    json={"model": "test"},
                    timeout=5,
                )
                self.assertEqual(response.status_code, 500)
                self.assertEqual(_UnavailableRouteHandler.calls, 1)
                self.assertIn(
                    "可用渠道不存在", proxy.operational_halt_reason or ""
                )
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
