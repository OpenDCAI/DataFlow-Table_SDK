from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable

from .adapters import (
    build_claude_command,
    build_claude_env,
    is_infrastructure_error,
    is_synthetic_model_marker,
    parse_claude_response_models,
    provider_fatal_reason,
    resolve_cli,
)
from .provider_proxy import native_messages_policy_for_model
from .network_bootstrap import ensure_benchmark_network_route


MINIMUM_CLI_VERSIONS = {"claude": (2, 1, 220), "codex": (0, 147, 0)}


def run_preflight(
    *,
    base_url: str,
    api_key: str,
    model: str,
    output_path: str | Path,
    backends: Iterable[str] = ("our", "claude_code", "codex"),
    timeout_sec: int = 180,
) -> dict[str, Any]:
    selected_backends = tuple(dict.fromkeys(backends))
    if not selected_backends:
        raise ValueError("At least one preflight backend is required")
    unknown = sorted(set(selected_backends) - {"our", "claude_code", "codex"})
    if unknown:
        raise ValueError(f"Unknown preflight backends: {', '.join(unknown)}")
    network_route = ensure_benchmark_network_route(base_url)
    v1_base = _v1_base(base_url)
    available: list[str] = []
    model_list_error: str | None = None
    try:
        models = _request_json(
            f"{v1_base}/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout_sec=min(timeout_sec, 30),
        )
        available = [
            str(item.get("id"))
            for item in models.get("data", [])
            if isinstance(item, dict)
        ]
    except Exception as exc:
        model_list_error = f"{type(exc).__name__}: {exc}"

    protocol_probes: dict[str, Any] = {}
    if {"our", "claude_code"} & set(selected_backends):
        protocol_probes["anthropic_messages"] = lambda: _probe_messages(
            v1_base,
            api_key,
            model,
            timeout_sec,
        )
    if "codex" in selected_backends:
        protocol_probes["openai_chat_completions"] = lambda: _probe_chat(
            v1_base,
            api_key,
            model,
            timeout_sec,
        )
    with ThreadPoolExecutor(max_workers=len(protocol_probes)) as pool:
        futures = {name: pool.submit(probe) for name, probe in protocol_probes.items()}
        protocols = {name: future.result() for name, future in futures.items()}

    cli_versions: dict[str, Any] = {}
    agent_probes: dict[str, Any] = {}
    if "claude_code" in selected_backends:
        cli_versions["claude"] = _cli_version(
            "claude",
            MINIMUM_CLI_VERSIONS["claude"],
        )
        agent_probes["claude_code"] = _probe_claude_code(
            executable=cli_versions["claude"].get("executable"),
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_sec=timeout_sec,
        )
    if "codex" in selected_backends:
        cli_versions["codex"] = _cli_version(
            "codex",
            MINIMUM_CLI_VERSIONS["codex"],
        )
    requirements = {"model_listed_exactly": model in available}
    if {"our", "claude_code"} & set(selected_backends):
        requirements["anthropic_messages_ok"] = bool(
            protocols["anthropic_messages"].get("ok")
        )
        if "our" in selected_backends and "claude" in model.casefold():
            requirements["anthropic_prompt_cache_ok"] = bool(
                protocols["anthropic_messages"].get("cache_verified")
            )
        requirements["anthropic_response_model_exact"] = (
            _response_model_is_acceptable(
                protocols["anthropic_messages"].get("models"), model
            )
        )
    if "codex" in selected_backends:
        requirements["openai_chat_completions_ok"] = bool(
            protocols["openai_chat_completions"].get("ok")
        )
        requirements["openai_response_model_exact"] = (
            _response_model_is_acceptable(
                protocols["openai_chat_completions"].get("models"), model
            )
        )
    if "claude_code" in selected_backends:
        requirements["claude_cli_ok"] = bool(cli_versions["claude"].get("ok"))
        requirements["claude_code_response_model_exact"] = bool(
            agent_probes["claude_code"].get("ok")
        )
    if "codex" in selected_backends:
        requirements["codex_cli_ok"] = bool(cli_versions["codex"].get("ok"))
    report = {
        "schema_version": "tableflow.spreadsheetbench2.preflight.v4",
        "base_url": base_url.rstrip("/"),
        "network_route": network_route,
        "model": model,
        "backends": list(selected_backends),
        "model_list_ok": model in available,
        "model_list_error": model_list_error,
        "available_models": available,
        "protocols": protocols,
        "cli_versions": cli_versions,
        "agent_probes": agent_probes,
        "requirements": requirements,
        "ready": all(requirements.values()),
        "api_key_source": _key_source(),
    }
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def _probe_claude_code(
    *,
    executable: Any,
    base_url: str,
    api_key: str,
    model: str,
    timeout_sec: int,
) -> dict[str, Any]:
    started = time.perf_counter()
    if not isinstance(executable, str) or not executable:
        return {
            "ok": False,
            "latency_sec": 0.0,
            "error": "Claude Code executable is unavailable",
        }
    try:
        with tempfile.TemporaryDirectory(prefix="tableflow-claude-preflight-") as cwd:
            result = subprocess.run(
                build_claude_command(executable, model),
                cwd=cwd,
                env=build_claude_env(
                    api_key=api_key,
                    base_url=base_url,
                    model=model,
                ),
                input="Reply only READY",
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=timeout_sec,
                check=False,
            )
        observed = parse_claude_response_models(result.stdout)
        exact = observed == [model]
        unverifiable = not observed
        audit_ok = exact or unverifiable
        transcript = f"{result.stdout}\n{result.stderr}"
        fatal_reason = provider_fatal_reason(transcript)
        transport_error = is_infrastructure_error(transcript)
        if result.returncode != 0:
            error = f"Claude Code preflight exited with code {result.returncode}"
        elif fatal_reason:
            error = f"Claude Code preflight provider failure: {fatal_reason}"
        elif transport_error:
            error = "Claude Code preflight transport failure"
        elif not audit_ok:
            error = "Claude Code response model mismatch"
        else:
            error = None
        return {
            # A transcript containing only synthetic markers has no provider
            # model to compare.  Treat that as unverifiable, not as a paid
            # task failure; genuine observed mismatches remain blocking.
            "ok": (
                result.returncode == 0
                and audit_ok
                and fatal_reason is None
                and not transport_error
            ),
            "latency_sec": round(time.perf_counter() - started, 3),
            "requested_model": model,
            "response_models": observed,
            "model_audit": "verified" if exact else "unverifiable_no_provider_model",
            "exit_code": result.returncode,
            "error": error,
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_sec": round(time.perf_counter() - started, 3),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _probe_chat(base: str, key: str, model: str, timeout: int) -> dict[str, Any]:
    return _timed_sse_probe(
        f"{base}/chat/completions",
        {"Authorization": f"Bearer {key}"},
        {
            "model": model,
            "messages": [{"role": "user", "content": "Reply only READY"}],
            "max_tokens": 64,
            "stream": True,
            "stream_options": {"include_usage": True},
        },
        set(),
        timeout,
    )


def _probe_messages(base: str, key: str, model: str, timeout: int) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        # The stable prefix intentionally exceeds Sonnet 5's minimum cacheable
        # prompt size. Two tiny calls are cheaper than discovering a broken
        # cache after a long, multi-turn benchmark task.
        "system": "Native Messages cache preflight. " * 240,
        "messages": [{"role": "user", "content": "Reply only READY"}],
        "max_tokens": 128,
        "stream": True,
    }
    policy = native_messages_policy_for_model(model, effort="medium")
    if policy is not None:
        if policy.thinking is not None:
            body["thinking"] = policy.thinking
        if policy.output_config is not None:
            body["output_config"] = policy.output_config
        if policy.cache_control is not None:
            body["cache_control"] = policy.cache_control
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    first = _timed_sse_probe(
        f"{base}/messages",
        headers,
        body,
        {"message_start", "message_stop"},
        timeout,
    )
    if not first.get("ok"):
        first["cache_verified"] = False
        first["request_policy"] = policy.to_audit_dict() if policy else None
        return first
    second = _timed_sse_probe(
        f"{base}/messages",
        headers,
        body,
        {"message_start", "message_stop"},
        timeout,
    )
    second_usage = second.get("usage") if isinstance(second, dict) else None
    cache_read = (
        int(second_usage.get("cache_read_input_tokens") or 0)
        if isinstance(second_usage, dict)
        else 0
    )
    return {
        "ok": bool(first.get("ok") and second.get("ok") and cache_read > 0),
        "latency_sec": round(
            float(first.get("latency_sec") or 0.0)
            + float(second.get("latency_sec") or 0.0),
            3,
        ),
        "events": second.get("events"),
        "models": second.get("models") or first.get("models"),
        "usage": second_usage,
        "first_usage": first.get("usage"),
        "cache_verified": cache_read > 0,
        "request_policy": policy.to_audit_dict() if policy else None,
        "error": (
            second.get("error")
            if not second.get("ok")
            else "Second native Messages request did not report a cache read"
            if cache_read <= 0
            else None
        ),
    }


def _timed_sse_probe(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    required_events: set[str],
    timeout: int,
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        response = _request_sse(url, headers=headers, body=body, timeout_sec=timeout)
        missing = sorted(required_events - set(response["events"]))
        if missing:
            raise RuntimeError(f"SSE stream is missing events: {', '.join(missing)}")
        return {
            "ok": True,
            "latency_sec": round(time.perf_counter() - started, 3),
            "events": response["events"],
            "models": response["models"],
            "usage": response.get("usage"),
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_sec": round(time.perf_counter() - started, 3),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _request_sse(
    url: str,
    *,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout_sec: int,
) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    for key, value in headers.items():
        request.add_header(key, value)
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "text/event-stream")
    try:
        with urllib.request.urlopen(request, timeout=timeout_sec) as response:
            content_type = response.headers.get("Content-Type", "")
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    if "text/event-stream" not in content_type.lower():
        raise RuntimeError(f"Expected text/event-stream, got {content_type or 'unknown'}")

    return _parse_sse(raw)


def _parse_sse(raw: str) -> dict[str, Any]:
    """Parse an SSE transcript without depending on a live provider."""
    event_names: set[str] = set()
    models: set[str] = set()
    usage: dict[str, Any] = {}
    explicit_event: str | None = None
    data_lines: list[str] = []

    def consume_event() -> None:
        nonlocal explicit_event, data_lines
        if explicit_event:
            event_names.add(explicit_event)
        payload = "\n".join(data_lines).strip()
        explicit_event = None
        data_lines = []
        if not payload or payload == "[DONE]":
            return
        try:
            value = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(value, dict):
            return
        if value.get("type"):
            event_names.add(str(value["type"]))
        model_sources = [value.get("model")]
        usage_sources = [value.get("usage")]
        nested = value.get("response") or value.get("message")
        if isinstance(nested, dict):
            model_sources.append(nested.get("model"))
            usage_sources.append(nested.get("usage"))
        for candidate in model_sources:
            if (
                isinstance(candidate, str)
                and candidate
                and not is_synthetic_model_marker(candidate)
            ):
                models.add(candidate)
        for candidate in usage_sources:
            if isinstance(candidate, dict):
                usage.update(candidate)

    for line in raw.splitlines():
        if not line:
            consume_event()
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            explicit_event = line.partition(":")[2].strip()
        elif line.startswith("data:"):
            data_lines.append(line.partition(":")[2].lstrip())
    if explicit_event is not None or data_lines:
        consume_event()
    return {
        "events": sorted(event_names),
        "models": sorted(models),
        "usage": usage or None,
    }


def _response_model_is_acceptable(observed: Any, requested: str) -> bool:
    """Accept an omitted model field; reject only a genuine mismatch."""

    if not isinstance(observed, list):
        return True
    return not observed or observed == [requested]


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


def _cli_version(name: str, minimum: tuple[int, int, int]) -> dict[str, Any]:
    try:
        executable = resolve_cli(name)
        result = subprocess.run(
            [executable, "--version"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=30,
            check=False,
        )
        raw = (result.stdout or result.stderr).strip()
        parsed = _parse_version(raw)
        return {
            "executable": executable,
            "raw": raw,
            "version": ".".join(str(part) for part in parsed) if parsed else None,
            "minimum": ".".join(str(part) for part in minimum),
            "ok": result.returncode == 0 and parsed is not None and parsed >= minimum,
            "exit_code": result.returncode,
        }
    except Exception as exc:
        return {
            "executable": None,
            "raw": None,
            "version": None,
            "minimum": ".".join(str(part) for part in minimum),
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _parse_version(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?!\d)", text)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _v1_base(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base if base.endswith("/v1") else base + "/v1"


def _key_source() -> str:
    for name in (
        "TABLEFLOW_BENCH_API_KEY",
        "DF_LAB_API_KEY",
        "DF_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        if os.getenv(name):
            return name
    return "explicit_cli_argument"
