from __future__ import annotations

import os
from unittest.mock import patch

from tableflow_bench.processing.network_bootstrap import (
    ensure_benchmark_network_route,
)


def test_loopback_gateway_is_never_routed_through_external_proxy(monkeypatch):
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    result = ensure_benchmark_network_route("http://127.0.0.1:3000")
    assert result["source"] == "loopback_or_missing_host"
    assert result["changed_process_environment"] is False


def test_explicit_process_proxy_wins_without_overwrite(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8443")
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    result = ensure_benchmark_network_route("https://api.example.test/v1")
    assert result["source"] == "explicit_process_proxy"
    assert result["proxy_url"] == "http://proxy.example:8443"


def test_reachable_local_proxy_is_selected_for_external_gateway(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("TABLEFLOW_BENCH_PROXY", "http://127.0.0.1:7897")
    with patch(
        "tableflow_bench.processing.network_bootstrap.socket.create_connection"
    ) as connect:
        connect.return_value.__enter__.return_value = object()
        result = ensure_benchmark_network_route("https://api.example.test/v1")
    assert result["source"] == "auto_detected_local_proxy"
    assert result["proxy_url"] == "http://127.0.0.1:7897"
    assert result["changed_process_environment"] is True
    assert "localhost" in str(os.environ["NO_PROXY"])


def test_unconfigured_proxy_does_not_probe_developer_ports(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                 "TABLEFLOW_BENCH_PROXY", "TABLEFLOW_LOCAL_HTTP_PROXY"):
        monkeypatch.delenv(name, raising=False)
    with patch("tableflow_bench.processing.network_bootstrap.socket.create_connection") as connect:
        result = ensure_benchmark_network_route("https://api.example.test/v1")
    connect.assert_not_called()
    assert result["changed_process_environment"] is False


def test_disabled_auto_proxy_leaves_environment_unchanged(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TABLEFLOW_BENCH_AUTO_PROXY", "0")
    with patch(
        "tableflow_bench.processing.network_bootstrap.socket.create_connection"
    ) as connect:
        result = ensure_benchmark_network_route("https://api.example.test/v1")
    connect.assert_not_called()
    assert result["source"] == "disabled"
