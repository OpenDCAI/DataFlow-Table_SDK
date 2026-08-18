from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def run_preflight(
    *,
    base_url: str,
    api_key: str,
    model: str,
    output_path: str | Path,
    timeout_sec: int = 180,
) -> dict[str, Any]:
    base = base_url.rstrip("/")
    models = _request_json(
        f"{base}/v1/models",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout_sec=min(timeout_sec, 30),
    )
    available = [str(item.get("id")) for item in models.get("data", []) if isinstance(item, dict)]
    protocol_probes = {
        "openai_chat": lambda: _probe_chat(base, api_key, model, timeout_sec),
        "openai_responses": lambda: _probe_responses(base, api_key, model, timeout_sec),
        "anthropic_messages": lambda: _probe_messages(base, api_key, model, timeout_sec),
    }
    # [SPEEDUP-BENCH-2] Protocol probes are independent and share one bounded
    # wall-clock window instead of serially consuming three provider timeouts.
    with ThreadPoolExecutor(max_workers=len(protocol_probes)) as pool:
        futures = {name: pool.submit(probe) for name, probe in protocol_probes.items()}
        protocols = {name: future.result() for name, future in futures.items()}
    report = {
        "schema_version": "tableflow.spreadsheetbench2.preflight.v1",
        "base_url": base,
        "model": model,
        "model_list_ok": model in available,
        "available_models": available,
        "protocols": protocols,
        "cli_versions": {
            "claude": _version(_npm_shim("claude.cmd"), "--version"),
            "codex": _version(_npm_shim("codex.cmd"), "--version"),
        },
        "api_key_source": _key_source(),
    }
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def _probe_chat(base: str, key: str, model: str, timeout: int) -> dict[str, Any]:
    return _timed_probe(
        f"{base}/v1/chat/completions",
        {"Authorization": f"Bearer {key}"},
        {"model": model, "messages": [{"role": "user", "content": "Reply only READY"}], "max_tokens": 64},
        timeout,
    )


def _probe_responses(base: str, key: str, model: str, timeout: int) -> dict[str, Any]:
    return _timed_probe(
        f"{base}/v1/responses",
        {"Authorization": f"Bearer {key}"},
        {"model": model, "input": "Reply only READY", "max_output_tokens": 64},
        timeout,
    )


def _probe_messages(base: str, key: str, model: str, timeout: int) -> dict[str, Any]:
    return _timed_probe(
        f"{base}/v1/messages",
        {"x-api-key": key, "anthropic-version": "2023-06-01"},
        {"model": model, "messages": [{"role": "user", "content": "Reply only READY"}], "max_tokens": 64},
        timeout,
    )


def _timed_probe(url: str, headers: dict[str, str], body: dict[str, Any], timeout: int) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        response = _request_json(url, headers=headers, body=body, timeout_sec=timeout)
        return {
            "ok": True,
            "latency_sec": round(time.perf_counter() - started, 3),
            "response_model": response.get("model"),
            "usage": response.get("usage"),
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_sec": round(time.perf_counter() - started, 3),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _request_json(
    url: str,
    *,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    timeout_sec: int,
) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    for key, value in headers.items():
        request.add_header(key, value)
    if data:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout_sec) as response:
            value = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Provider returned a non-object JSON response")
    return value


def _version(executable: str, flag: str) -> str:
    result = subprocess.run([executable, flag], text=True, capture_output=True, timeout=30, check=False)
    return (result.stdout or result.stderr).strip()


def _npm_shim(name: str) -> str:
    candidate = Path(os.getenv("APPDATA", "")) / "npm" / name
    return str(candidate)


def _key_source() -> str:
    for name in ("TABLEFLOW_BENCH_API_KEY", "DF_LAB_API_KEY", "DF_API_KEY", "ANTHROPIC_API_KEY"):
        if os.getenv(name):
            return name
    return "explicit_cli_argument"
