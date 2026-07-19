from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RoutedTextResult:
    text: str
    model: str
    transport: str
    duration_ms: int
    usage: dict[str, Any] = field(default_factory=dict)
    reasoning_chars: int = 0


_PROVIDER_RATE_LOCK = threading.Lock()
_PROVIDER_NEXT_REQUEST_AT = 0.0


def _provider_rate_state_path() -> Path:
    configured = os.getenv("DF_PROCESSING_SDK_PROVIDER_RATE_STATE", "").strip()
    if configured:
        return Path(configured).expanduser()
    provider_identity = (
        os.getenv("DF_LAB_API_URL")
        or os.getenv("ANTHROPIC_BASE_URL")
        or os.getenv("OPENAI_BASE_URL")
        or "default-provider"
    ).rstrip("/").lower()
    digest = hashlib.sha256(provider_identity.encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"dataflow-provider-rate-{digest}.state"


@contextmanager
def _exclusive_rate_state(handle: Any):
    """Lock one byte so independent benchmark processes share one clock."""

    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _reserve_shared_provider_slot(*, interval_sec: float, now: float) -> float:
    state_path = _provider_rate_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if not state_path.exists():
        state_path.write_text("0\n", encoding="ascii")
    with state_path.open("r+b") as handle:
        with _exclusive_rate_state(handle):
            raw = handle.read().decode("ascii", "ignore").strip()
            try:
                next_request_at = float(raw)
            except ValueError:
                next_request_at = 0.0
            reserved_at = max(float(now), next_request_at)
            handle.seek(0)
            handle.truncate()
            handle.write(f"{reserved_at + interval_sec:.9f}\n".encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
    return reserved_at


def wait_for_provider_rate_slot() -> None:
    """Reserve a uniformly paced slot shared by local benchmark processes."""

    global _PROVIDER_NEXT_REQUEST_AT
    try:
        rpm_limit = int(os.getenv("DF_PROCESSING_SDK_PROVIDER_RPM_LIMIT", "0"))
    except ValueError:
        rpm_limit = 0
    if rpm_limit <= 0:
        return
    interval_sec = 60.0 / float(rpm_limit)
    now = time.time()
    try:
        reserved_at = _reserve_shared_provider_slot(interval_sec=interval_sec, now=now)
    except OSError:
        # Keep the provider usable on unusual filesystems while retaining the
        # original process-wide pacing guarantee.
        with _PROVIDER_RATE_LOCK:
            monotonic_now = time.monotonic()
            reserved_at = max(monotonic_now, _PROVIDER_NEXT_REQUEST_AT)
            _PROVIDER_NEXT_REQUEST_AT = reserved_at + interval_sec
        delay = reserved_at - monotonic_now
        if delay > 0:
            time.sleep(delay)
        return
    delay = reserved_at - now
    if delay > 0:
        time.sleep(delay)


def _extract_chat_completion(data: Any) -> tuple[str, str, dict[str, Any]]:
    choices = data.get("choices") if isinstance(data, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else {}
    message = choice.get("message") if isinstance(choice, dict) else {}
    message = message if isinstance(message, dict) else {}
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("type") in {"text", "output_text"}
        )
    text = str(content or "").strip()
    reasoning = str(message.get("reasoning_content") or message.get("reasoning") or "")
    usage = data.get("usage") if isinstance(data, dict) else {}
    return text, reasoning, usage if isinstance(usage, dict) else {}


def call_openai_compatible_response(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout_sec: float,
    max_tokens: int = 3000,
    retries: int = 2,
    retry_delay_sec: float = 1.5,
    temperature: float = 0.0,
) -> RoutedTextResult:
    """Call an OpenAI-compatible chat endpoint with a caller-owned contract.

    Unlike ``call_openai_compatible_text``, this adapter does not append the
    compact specialist-report contract. It is used by bounded code-generation
    nodes whose output shape is defined by their compiler stage.
    """
    if not base_url:
        raise RuntimeError("missing provider base URL for OpenAI-compatible model")
    endpoint = _chat_completions_url(base_url)
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": max(128, int(max_tokens)),
        "temperature": float(temperature),
        "stream": False,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    last_error: BaseException | None = None
    for attempt_index in range(max(0, int(retries)) + 1):
        wait_for_provider_rate_slot()
        started = time.perf_counter()
        request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=max(1.0, float(timeout_sec))) as response:
                raw = response.read().decode("utf-8", "replace")
                data = json.loads(raw)
            text, reasoning, usage = _extract_chat_completion(data)
            if not text:
                raise RuntimeError("OpenAI-compatible provider returned an empty response")
            return RoutedTextResult(
                text=text,
                model=model,
                transport="openai_compatible_chat_completions",
                duration_ms=int((time.perf_counter() - started) * 1000),
                usage=usage,
                reasoning_chars=len(reasoning),
            )
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            last_error = exc
            if attempt_index >= max(0, int(retries)):
                break
            delay = max(0.0, float(retry_delay_sec)) * (2**attempt_index)
            if delay:
                time.sleep(delay)
    raise RuntimeError(f"OpenAI-compatible response call failed for {model}: {last_error}") from last_error


def is_openai_compatible_model(model: str) -> bool:
    """Return whether the gateway model must use /v1/chat/completions."""
    return not str(model or "").strip().lower().startswith("claude")


def _chat_completions_url(base_url: str) -> str:
    base = str(base_url or "").rstrip("/")
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def call_openai_compatible_text(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout_sec: float,
    max_tokens: int = 1400,
    retries: int = 2,
    retry_delay_sec: float = 1.5,
) -> RoutedTextResult:
    """Call a non-Claude model without exposing provider-specific SDK details.

    This adapter is deliberately limited to text specialist reports. The main
    Claude Agent SDK remains responsible for tools, code generation, repairs,
    and final acceptance.
    """
    if not base_url:
        raise RuntimeError("missing provider base URL for OpenAI-compatible model")
    endpoint = _chat_completions_url(base_url)
    fast_output_contract = (
        "\n\nFast specialist output contract: use the public evidence already supplied; "
        "return only a compact JSON report with risks, checks, and recommendation. "
        "Keep the final answer under 300 words. Do not emit hidden reasoning or markdown."
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt + fast_output_contract},
            {"role": "user", "content": user_prompt + fast_output_contract},
        ],
        "max_tokens": max(128, int(max_tokens)),
        "temperature": 0.1,
        "stream": False,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    last_error: BaseException | None = None
    for attempt_index in range(max(0, int(retries)) + 1):
        wait_for_provider_rate_slot()
        started = time.perf_counter()
        request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=max(1.0, float(timeout_sec))) as response:
                raw = response.read().decode("utf-8", "replace")
                data = json.loads(raw)
            text, reasoning, usage = _extract_chat_completion(data)
            if not text:
                raise RuntimeError("OpenAI-compatible provider returned an empty specialist report")
            return RoutedTextResult(
                text=text,
                model=model,
                transport="openai_compatible_chat_completions",
                duration_ms=int((time.perf_counter() - started) * 1000),
                usage=usage,
                reasoning_chars=len(reasoning),
            )
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            last_error = exc
            if attempt_index >= max(0, int(retries)):
                break
            delay = max(0.0, float(retry_delay_sec)) * (2**attempt_index)
            if delay:
                time.sleep(delay)
    raise RuntimeError(f"OpenAI-compatible specialist call failed for {model}: {last_error}") from last_error


def provider_key_from_env(env: dict[str, str] | None = None) -> str:
    values = env or {}
    return (
        values.get("ANTHROPIC_API_KEY")
        or values.get("DF_LAB_API_KEY")
        or os.getenv("DF_LAB_API_KEY", "")
        or os.getenv("OPENAI_API_KEY", "")
    )


def provider_base_url_from_env(env: dict[str, str] | None = None) -> str:
    values = env or {}
    return (
        values.get("ANTHROPIC_BASE_URL")
        or values.get("DF_LAB_API_URL")
        or os.getenv("DF_LAB_API_URL", "")
        or os.getenv("OPENAI_BASE_URL", "")
    )
