from __future__ import annotations

import json
import copy
import hashlib
import os
import re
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


@dataclass
class RoutedChatResult:
    """One returned Chat Completions message, before any tool execution."""

    message: dict[str, Any]
    finish_reason: str
    duration_ms: int
    usage: dict[str, Any] = field(default_factory=dict)
    response_id: str = ""


class ChatProviderError(RuntimeError):
    """Transport/protocol failure, never a generated Python program error."""

    def __init__(self, code: str, *, status: int | None = None):
        self.code = code
        self.status = status
        # Do not interpolate request bodies, headers, credentials or provider
        # diagnostic text (which can echo them) into logs/model feedback.
        super().__init__(f"Chat provider failure: {code}" + (f" (HTTP {status})" if status else ""))


def chat_tool_definitions(tools: list[Any]) -> list[dict[str, Any]]:
    """Project existing tool definitions; schemas and handlers stay shared."""
    names = [item.name for item in tools]
    if len(names) != len(set(names)):
        raise ValueError("Duplicate tool names in processing registry")
    return [
        {"type": "function", "function": {
            "name": item.name, "description": item.description,
            "parameters": item.input_schema,
        }}
        for item in tools
    ]


def messages_options(value: Any) -> dict[str, Any]:
    """Explicit native wire options, never inferred from a model alias."""
    if value is None:
        value = {"cache_control": {"type": "ephemeral"}}
    if not isinstance(value, dict) or set(value) - {"cache_control", "thinking", "output_config"}:
        raise ValueError("Unsupported native Messages options")
    cache = value.get("cache_control")
    if cache is not None and (not isinstance(cache, dict) or set(cache) - {"type", "ttl"}
            or cache.get("type") != "ephemeral" or cache.get("ttl", "5m") not in {"5m", "1h"}):
        raise ValueError("Invalid native cache policy")
    thinking = value.get("thinking")
    if thinking is not None:
        if not isinstance(thinking, dict) or thinking.get("type") not in {"adaptive", "disabled", "enabled"}:
            raise ValueError("Invalid native thinking policy")
        if set(thinking) - {"type", "display", "budget_tokens"}:
            raise ValueError("Unsupported native thinking fields")
        if thinking.get("display", "omitted") not in {"omitted", "summarized"}:
            raise ValueError("Invalid native thinking display")
        if thinking["type"] == "enabled":
            budget = thinking.get("budget_tokens")
            if type(budget) is not int or budget < 1024:
                raise ValueError("Manual native thinking requires an explicit budget")
        elif "budget_tokens" in thinking:
            raise ValueError("Only manual native thinking accepts a budget")
    output = value.get("output_config")
    if output is not None and (not isinstance(output, dict) or set(output) != {"effort"}
            or output["effort"] not in {"low", "medium", "high", "max"}):
        raise ValueError("Invalid native output effort")
    return copy.deepcopy(value)


def _messages_history(history: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Encode the shared loop without losing native thinking/signatures.

    Native assistant content is replayed verbatim. Tool results are grouped
    into their native user message, with the original call IDs and order.
    No observation, code or earlier turn is summarized or discarded here.
    """
    system = []
    result: list[dict[str, Any]] = []
    pending: set[str] = set()
    for message in history:
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            if result or not isinstance(content, str):
                raise ValueError("Native system instructions must precede conversation")
            system.append(content)
        elif role == "assistant":
            if pending or not result or result[-1]["role"] != "user":
                raise ValueError("Invalid native assistant/tool result sequence")
            blocks = message.get("_native_content")
            if not isinstance(blocks, list) or not blocks:
                raise ValueError("Native assistant content must be preserved intact")
            pending = {block["id"] for block in blocks if block.get("type") == "tool_use"}
            result.append({"role": "assistant", "content": copy.deepcopy(blocks)})
        elif role == "tool":
            identity = message.get("tool_call_id")
            if identity not in pending or not isinstance(content, str):
                raise ValueError("Native tool result does not match a pending call")
            pending.remove(identity)
            block = {"type": "tool_result", "tool_use_id": identity, "content": content}
            if result[-1]["role"] == "user":
                result[-1]["content"].append(block)
            else:
                result.append({"role": "user", "content": [block]})
        elif role == "user":
            if pending or not isinstance(content, str) or not content:
                raise ValueError("Invalid native user turn")
            block = {"type": "text", "text": content}
            if result and result[-1]["role"] == "user":
                result[-1]["content"].append(block)
            else:
                result.append({"role": "user", "content": [block]})
        else:
            raise ValueError("Unsupported native conversation role")
    if pending or not result or result[-1]["role"] != "user":
        raise ValueError("Native request requires all tool results and a user turn")
    return "\n\n".join(system), result


def _native_assistant(data: Any) -> tuple[dict[str, Any], str]:
    if not isinstance(data, dict) or data.get("role") != "assistant":
        raise ChatProviderError("missing_assistant_message")
    blocks = data.get("content")
    if not isinstance(blocks, list) or not blocks:
        raise ChatProviderError("empty_assistant_message")
    text, calls, ids = [], [], set()
    for block in blocks:
        if not isinstance(block, dict):
            raise ChatProviderError("invalid_native_content")
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            text.append(block["text"])
        elif kind == "tool_use":
            identity, name, arguments = block.get("id"), block.get("name"), block.get("input")
            if (not isinstance(identity, str) or not identity or identity in ids
                    or not isinstance(name, str) or not name or not isinstance(arguments, dict)):
                raise ChatProviderError("malformed_tool_call")
            ids.add(identity)
            try:
                raw = json.dumps(arguments, ensure_ascii=False, allow_nan=False)
            except (ValueError, TypeError):
                raise ChatProviderError("malformed_tool_call") from None
            calls.append({"id": identity, "type": "function", "function": {"name": name, "arguments": raw}})
        elif kind == "thinking" and isinstance(block.get("thinking"), str) and isinstance(block.get("signature"), str):
            pass
        elif kind == "redacted_thinking" and isinstance(block.get("data"), str):
            pass
        else:
            raise ChatProviderError("unsupported_native_content")
    stop = {"tool_use": "tool_calls", "end_turn": "stop", "stop_sequence": "stop",
            "max_tokens": "length", "refusal": "content_filter"}.get(data.get("stop_reason"))
    if stop is None:
        raise ChatProviderError("unsupported_native_stop_reason")
    if bool(calls) != (stop == "tool_calls") and stop not in {"length", "content_filter"}:
        raise ChatProviderError("inconsistent_native_stop_reason")
    return {"role": "assistant", "content": "\n".join(text), "tool_calls": calls,
            "_native_content": copy.deepcopy(blocks)}, stop


def call_anthropic_compatible_messages(
    *, base_url: str, api_key: str, model: str, messages: list[dict[str, Any]],
    tools: list[dict[str, Any]], timeout_sec: float, max_tokens: int = 16000,
    options: dict[str, Any] | None = None,
) -> RoutedChatResult:
    """Native wire transport for the SAME processing loop and tool handlers."""
    if not base_url or not api_key or not 1 <= max_tokens <= 65536:
        raise ValueError("Native Messages requires explicit URL/auth and output limit")
    native_options = messages_options(options)
    if native_options.get("thinking", {}).get("budget_tokens", 0) >= max_tokens:
        raise ValueError("Native thinking budget must be below max_tokens")
    system, history = _messages_history(messages)
    native_tools = [{"name": item["function"]["name"],
                     "description": item["function"]["description"],
                     "input_schema": item["function"]["parameters"]} for item in tools]
    payload = {"model": model, "system": system, "messages": history, "tools": native_tools,
               "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
               "max_tokens": max_tokens, "stream": False, **native_options}
    # Temperature and Chat reasoning_effort are intentionally NOT mapped to
    # native thinking. The exact explicit native options are recorded by caller.
    url = base_url.rstrip("/")
    url += "/messages" if url.endswith("/v1") else "/v1/messages"
    data, duration_ms = _request_provider_json(url, api_key, payload, timeout_sec, native=True)
    message, finish = _native_assistant(data)
    usage = data.get("usage")
    return RoutedChatResult(message=message, finish_reason=finish, duration_ms=duration_ms,
                            usage=dict(usage) if isinstance(usage, dict) else {},
                            response_id=str(data.get("id") or ""))


def call_openai_compatible_chat(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout_sec: float,
    max_tokens: int = 16000,
    temperature: float = 0.0,
    reasoning_effort: str | None = None,
) -> RoutedChatResult:
    """One provider request, no implicit retry and no tool side effects.

    Uses the same configured URL/auth/pacing as the existing text router. A
    host proxy can enforce campaign admission and record timing/actual usage
    on /chat/completions just as on /messages. Unknown usage is kept unknown.
    """
    if not base_url or not api_key:
        raise ValueError("Chat provider requires an explicit base URL and API key")
    if not 1 <= max_tokens <= 65536 or not 0 <= temperature <= 2:
        raise ValueError("Invalid Chat output limit or temperature")
    payload = {
        "model": model, "messages": messages, "tools": tools,
        "tool_choice": "auto", "parallel_tool_calls": False,
        "max_tokens": max_tokens, "temperature": temperature, "stream": False,
    }
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    data, duration_ms = _request_provider_json(_chat_completions_url(base_url), api_key, payload, timeout_sec)
    choices = data.get("choices") if isinstance(data, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
        raise ChatProviderError("missing_assistant_message")
    source = choice["message"]
    if source.get("role", "assistant") != "assistant":
        raise ChatProviderError("invalid_assistant_role")
    # Keep wire-visible reasoning_content for gateways/models which require
    # it on subsequent tool turns. Do not synthesize thinking or drop content.
    message = {key: value for key, value in source.items()
               if key in {"role", "content", "tool_calls", "reasoning_content", "refusal"}}
    message["role"] = "assistant"
    calls = message.get("tool_calls")
    if calls is not None and not isinstance(calls, list):
        raise ChatProviderError("invalid_tool_calls")
    if not calls and not message.get("content") and not message.get("refusal"):
        raise ChatProviderError("empty_assistant_message")
    usage = data.get("usage")
    return RoutedChatResult(
        message=message, finish_reason=str(choice.get("finish_reason") or ""),
        duration_ms=duration_ms,
        usage=dict(usage) if isinstance(usage, dict) else {},
        response_id=str(data.get("id") or ""),
    )


def _request_provider_json(url: str, api_key: str, payload: dict[str, Any],
                           timeout_sec: float, *, native: bool = False) -> tuple[Any, int]:
    """Shared timing, admission and sanitized errors for both wire protocols."""
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    wait_for_provider_rate_slot()
    started = time.perf_counter()
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "Accept": "application/json"}
    if native:
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=max(0.001, float(timeout_sec))) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            failed = json.loads(exc.read(8192).decode("utf-8"))
            limited = failed.get("error") if isinstance(failed, dict) else None
            limited = limited if isinstance(limited, dict) else {}
            message = limited.get("message") or ""
            if (limited.get("type") == "tableflow_protocol_policy_error"
                    and limited.get("code") == "native_messages_required"):
                raise ChatProviderError("local_provider_protocol_mismatch", status=exc.code) from None
            cost_match = re.fullmatch(
                r"(token_cost_reservation_insufficient|token_cost_limit_reached|"
                r"token_cost_accounting_incomplete|token_cost_reservation_assumption_exceeded)"
                r"; task budget stopped; do not retry", message)
            call_match = re.fullmatch(r"Benchmark per-instance model call limit reached \(\d+\)", message)
            if limited.get("type") == "tableflow_cost_budget_stop" and cost_match:
                raise ChatProviderError(cost_match.group(1), status=exc.code) from None
            if limited.get("type") == "invalid_request_error" and call_match:
                raise ChatProviderError("model_call_limit_reached", status=exc.code) from None
        except (ValueError, UnicodeError, TypeError, OSError):
            pass
        raise ChatProviderError("http_error", status=exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ChatProviderError("transport_interrupted") from None
    except (ValueError, UnicodeError):
        raise ChatProviderError("invalid_response_json") from None
    return data, int((time.perf_counter() - started) * 1000)


def chat_usage_token_total(usage: dict[str, Any]) -> int | None:
    """Usage is a measured quantity: missing/invalid fields are not zero."""
    if "prompt_tokens" in usage or "completion_tokens" in usage:
        keys = ("prompt_tokens", "completion_tokens")
    else:
        keys = ("input_tokens", "output_tokens")
    if any(type(usage.get(key)) is not int or usage[key] < 0 for key in keys):
        return None
    total = sum(usage[key] for key in keys)
    if keys[0] == "input_tokens":
        for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            if key in usage:
                if type(usage[key]) is not int or usage[key] < 0:
                    return None
                total += usage[key]
    return total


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
    # DF_PROCESSING_PROVIDER_BASE_URL carries the raw provider endpoint set by
    # ProcessingClaudeSDKConfig.sdk_env(); ANTHROPIC_BASE_URL may instead point
    # at the local Anthropic-to-OpenAI bridge, which chat protocols must bypass.
    return (
        values.get("DF_PROCESSING_PROVIDER_BASE_URL")
        or values.get("ANTHROPIC_BASE_URL")
        or values.get("DF_LAB_API_URL")
        or os.getenv("DF_LAB_API_URL", "")
        or os.getenv("OPENAI_BASE_URL", "")
    )
