from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

from tableflow_bench.processing.provider_proxy import (
    ProviderCallProxy,
    extract_response_usage,
)


class _UpstreamHandler(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self) -> None:  # noqa: N802
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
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


class ProviderCallProxyTests(unittest.TestCase):
    def test_anthropic_sse_usage_is_recorded_once_per_response(self) -> None:
        payload = (
            'event: message_start\n'
            'data: {"type":"message_start","message":{"usage":'
            '{"input_tokens":12,"cache_read_input_tokens":30}}}\n\n'
            'event: message_delta\n'
            'data: {"type":"message_delta","usage":{"output_tokens":9}}\n\n'
        ).encode("utf-8")
        usage = extract_response_usage(payload, "text/event-stream")
        self.assertEqual(
            (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens),
            (12, 9, 30),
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
