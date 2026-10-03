from __future__ import annotations

import threading
import time
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from tableflow_bench.processing.codex_bridge import CodexResponsesBridge
from tableflow_bench.processing.contracts import UsageMetrics
from tableflow_bench.processing.provider_proxy import ProviderCallProxy


class _DelayedFakeUpstream(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self):  # noqa: N802
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        time.sleep(0.02)
        body = json.dumps(
            {
                "model": "claude-sonnet-5",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def test_provider_proxy_waits_for_late_usage_before_snapshot():
    proxy = ProviderCallProxy("http://127.0.0.1:9", model_call_limit=2)
    call_index = proxy._state.reserve()
    proxy._state.begin_upstream(call_index, time.perf_counter())

    def finish():
        time.sleep(0.03)
        proxy._state.complete(
            successful=True,
            call_index=call_index,
            usage=UsageMetrics(input_tokens=11, output_tokens=7),
        )

    thread = threading.Thread(target=finish)
    thread.start()
    assert proxy.wait_for_drain(1.0) is True
    thread.join()
    assert proxy.usage.input_tokens == 11
    assert proxy.usage.output_tokens == 7
    assert proxy.in_flight_count == 0


def test_reservation_is_pending_before_upstream_and_closes_admission():
    proxy = ProviderCallProxy("http://127.0.0.1:9", model_call_limit=2)
    call_index = proxy._state.reserve()
    assert call_index == 1
    assert proxy.pending_call_indices == [1]
    assert proxy.wait_for_drain(0.0) is False
    assert proxy.pending_call_indices == [1]
    assert proxy._state.reserve() is None
    assert proxy._state.closing_rejection_count == 1
    proxy._state.complete(successful=False, call_index=call_index, error="cancelled")
    assert proxy.wait_for_drain(0.01) is True


def test_fake_upstream_usage_and_accounting_snapshot_share_one_barrier():
    _DelayedFakeUpstream.calls = 0
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _DelayedFakeUpstream)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    host, port = upstream.server_address[:2]
    try:
        with ProviderCallProxy(
            f"http://{host}:{port}",
            model_call_limit=2,
        ) as proxy:
            started = time.perf_counter()
            response = requests.post(
                proxy.base_url + "/v1/chat/completions",
                json={"model": "claude-sonnet-5", "messages": []},
                timeout=5,
            )
            duration = time.perf_counter() - started
            assert response.status_code == 200
            window = (started, started + duration)
            assert proxy.wait_for_drain(1.0) is True
            snapshot = proxy.accounting_snapshot(window)
            assert snapshot["model_call_count"] == 1
            assert snapshot["usage"]["input_tokens"] == 5
            assert snapshot["usage"]["output_tokens"] == 2
            assert snapshot["pending_calls"] == []
            assert snapshot["closing"] is True
            assert snapshot["timing"]["provider_timing_complete"] is True
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)


def test_accounting_barrier_is_bounded_and_does_not_invent_usage():
    bridge = CodexResponsesBridge("http://127.0.0.1:9", model_call_limit=2)
    call_index = bridge._call_state.reserve()
    bridge._call_state.begin_upstream(call_index, time.perf_counter())

    assert bridge.wait_for_drain(0.01) is False
    assert bridge.usage.input_tokens == 0
    assert bridge.in_flight_count == 1

    bridge._call_state.complete(successful=False, call_index=call_index, error="late")
    assert bridge.wait_for_drain(0.01) is True
    assert bridge.in_flight_count == 0
