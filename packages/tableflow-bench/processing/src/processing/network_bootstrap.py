"""Small, opt-in-safe network bootstrap for benchmark provider calls.

The benchmark is often launched from a shell that does not inherit Clash's
process environment.  On this host the local listener is normally
``127.0.0.1:7897``.  When no proxy is configured, we use that listener only if
it is actually reachable; otherwise we leave the environment unchanged so a
direct route can still work.  Loopback traffic remains outside the proxy.

This module never reads or writes credentials and never changes the user's
global proxy settings.  It only prepares the current process and its children.
"""

from __future__ import annotations

import os
import socket
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit


_FALSE_VALUES = {"0", "false", "no", "off", "disabled"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


@dataclass(frozen=True)
class NetworkRoute:
    """Auditable route selection without secrets or request payloads."""

    base_host: str
    proxy_url: str | None
    source: str
    changed_process_environment: bool
    loopback_bypass: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def ensure_benchmark_network_route(
    base_url: str,
    *,
    enabled: bool | None = None,
    proxy_candidates: tuple[str, ...] = (
        "http://127.0.0.1:7897",
    ),
) -> dict[str, object]:
    """Ensure a usable process-local route for an external benchmark gateway.

    An explicitly configured ``HTTP(S)_PROXY`` wins.  Otherwise a reachable
    local proxy is selected automatically.  This is intentionally a route
    bootstrap, not a connectivity claim: the caller still performs its normal
    provider preflight and records its actual result.
    """

    parsed = urlsplit(str(base_url).strip())
    host = (parsed.hostname or "").casefold()
    loopback_bypass = "127.0.0.1,localhost,::1"
    if not host or host in _LOOPBACK_HOSTS:
        return NetworkRoute(
            base_host=host,
            proxy_url=None,
            source="loopback_or_missing_host",
            changed_process_environment=False,
            loopback_bypass=loopback_bypass,
        ).to_dict()

    if enabled is None:
        enabled = str(os.getenv("TABLEFLOW_BENCH_AUTO_PROXY", "1")).casefold() not in _FALSE_VALUES
    if not enabled:
        return NetworkRoute(
            base_host=host,
            proxy_url=None,
            source="disabled",
            changed_process_environment=False,
            loopback_bypass=loopback_bypass,
        ).to_dict()

    explicit = _first_process_proxy()
    if explicit:
        # Do not overwrite an operator's proxy.  Normalize NO_PROXY only when
        # it is absent; an existing explicit value remains authoritative.
        changed = False
        if not _process_env("NO_PROXY") and not _process_env("no_proxy"):
            os.environ["NO_PROXY"] = loopback_bypass
            os.environ["no_proxy"] = loopback_bypass
            changed = True
        return NetworkRoute(
            base_host=host,
            proxy_url=explicit,
            source="explicit_process_proxy",
            changed_process_environment=changed,
            loopback_bypass=loopback_bypass,
        ).to_dict()

    configured = tuple(
        item.strip().rstrip("/")
        for item in (
            os.getenv("TABLEFLOW_BENCH_PROXY", ""),
            os.getenv("TABLEFLOW_LOCAL_HTTP_PROXY", ""),
            *proxy_candidates,
        )
        if item and item.strip()
    )
    for candidate in configured:
        if not _proxy_is_listening(candidate):
            continue
        os.environ["HTTP_PROXY"] = candidate
        os.environ["HTTPS_PROXY"] = candidate
        # Keep local adapter/bridge hops direct while external HTTPS traffic
        # uses the detected Clash listener.
        os.environ["NO_PROXY"] = loopback_bypass
        os.environ["no_proxy"] = loopback_bypass
        return NetworkRoute(
            base_host=host,
            proxy_url=candidate,
            source="auto_detected_local_proxy",
            changed_process_environment=True,
            loopback_bypass=loopback_bypass,
        ).to_dict()

    return NetworkRoute(
        base_host=host,
        proxy_url=None,
        source="no_proxy_detected_direct_route_unchanged",
        changed_process_environment=False,
        loopback_bypass=loopback_bypass,
    ).to_dict()


def _process_env(name: str) -> str:
    return str(os.getenv(name, "")).strip()


def _first_process_proxy() -> str | None:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = _process_env(name)
        if value:
            return value.rstrip("/")
    return None


def _proxy_is_listening(proxy_url: str) -> bool:
    parsed = urlsplit(proxy_url)
    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except (OSError, ValueError):
        return False

