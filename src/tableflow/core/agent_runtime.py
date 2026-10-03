"""Shared Claude Agent SDK message-stream helpers.

Each module orchestrator (system router, processing, analysis, extraction)
previously carried its own copy of the message-drain loop, assistant-text
collection, usage extraction, and error formatting. This module centralizes
those pieces so usage accounting and transcript shape stay consistent.

claude_agent_sdk is imported lazily inside the helpers so ``tableflow.core``
remains importable in environments without the SDK installed.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Tuple


def collect_text(message: Any) -> str:
    """Join the text blocks of an AssistantMessage into one string."""
    from claude_agent_sdk.types import TextBlock

    return "\n".join(
        block.text for block in message.content if isinstance(block, TextBlock)
    )


async def drain_response(
    client: Any,
    artifacts: Any,
    *,
    tool_input_transform: Optional[Callable[[Any], Any]] = None,
    on_message: Optional[Callable[[Any], None]] = None,
    on_assistant_text: Optional[Callable[[str, bool], None]] = None,
) -> Tuple[str, Optional[Any]]:
    """Consume ``client.receive_response()`` into an artifacts object.

    Fills ``artifacts.transcript`` ({"role": "assistant", "text": ...}) and
    ``artifacts.tool_calls`` ({"name", "id", "input"}), returns the last
    assistant text plus the final ResultMessage (or None when the stream ends
    without one).

    - ``tool_input_transform`` sanitizes each tool-use ``input`` before it is
      recorded (e.g. path anonymization); the raw input is kept when omitted.
    - ``on_message`` runs for every streamed message before dispatch.
    - ``on_assistant_text`` runs for each non-empty assistant text together
      with a has_tool_use flag, before the text is appended to the transcript.
    """
    from claude_agent_sdk.types import AssistantMessage, ResultMessage, ToolUseBlock

    last_text = ""
    result: Optional[Any] = None
    async for message in client.receive_response():
        if on_message is not None:
            on_message(message)
        if isinstance(message, AssistantMessage):
            text = collect_text(message)
            if text:
                last_text = text
                if on_assistant_text is not None:
                    has_tool_use = any(
                        isinstance(block, ToolUseBlock) for block in message.content
                    )
                    on_assistant_text(text, has_tool_use)
                artifacts.transcript.append({"role": "assistant", "text": text})
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    raw_input = getattr(block, "input", None)
                    artifacts.tool_calls.append(
                        {
                            "name": block.name,
                            "id": block.id,
                            "input": tool_input_transform(raw_input)
                            if tool_input_transform is not None
                            else raw_input,
                        }
                    )
        elif isinstance(message, ResultMessage):
            result = message
    return last_text, result


def merge_result_usage(artifacts: Any, result: Optional[Any]) -> None:
    """Accumulate a ResultMessage's usage/cost/turns into an artifacts object.

    The artifacts object needs ``duration_ms`` / ``num_turns`` /
    ``total_cost_usd`` counters and a ``usage`` dict — the shape used by the
    processing SDK artifacts.
    """
    if result is None:
        return
    artifacts.duration_ms += int(getattr(result, "duration_ms", 0) or 0)
    artifacts.num_turns += int(getattr(result, "num_turns", 0) or 0)
    artifacts.total_cost_usd += float(getattr(result, "total_cost_usd", 0.0) or 0.0)
    usage = getattr(result, "usage", None) or {}
    for key, value in usage.items():
        if isinstance(value, (int, float)):
            artifacts.usage[key] = artifacts.usage.get(key, 0) + value


def message_usage(message: Any) -> Dict[str, Any]:
    """Normalize a streamed SDK message's usage into a flat dict.

    Returns {} when the message carries no usage. Handles both Anthropic-style
    keys (input_tokens/output_tokens/cache_*) and OpenAI-style keys
    (prompt_tokens/completion_tokens), and folds total_cost_usd / duration_ms
    / num_turns attributes into the payload when present.
    """
    usage = getattr(message, "usage", None)
    if not isinstance(usage, dict) or not usage:
        return {}

    cache_tokens = int(usage.get("cache_creation_input_tokens") or 0) + int(
        usage.get("cache_read_input_tokens") or 0
    )
    input_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or cache_tokens or 0)
    output_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or input_tokens + output_tokens)
    payload: Dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "raw": usage,
    }
    for attr in ("total_cost_usd", "duration_ms", "num_turns"):
        value = getattr(message, attr, None)
        if value is not None:
            payload[attr] = value
    return payload


def sdk_result_error(message: Any) -> str:
    """Format the error detail carried by an is_error SDK message ('' if none)."""
    if not bool(getattr(message, "is_error", False)):
        return ""
    errors = [str(item) for item in (getattr(message, "errors", None) or []) if item]
    result_text = getattr(message, "result", None)
    message_error = getattr(message, "error", None)
    subtype = getattr(message, "subtype", None)
    api_status = getattr(message, "api_error_status", None)
    details = []
    if isinstance(result_text, str) and result_text.strip():
        details.append(result_text.strip())
    if message_error:
        details.append(f"error={message_error}")
    details.extend(errors)
    if api_status:
        details.append(f"api_error_status={api_status}")
    if subtype and subtype != "success":
        details.append(f"subtype={subtype}")
    if not details:
        details.append("is_error=true but Claude Code returned no error details")
        if subtype:
            details.append(f"subtype={subtype}")
    return f"Claude Code returned an error result: {'; '.join(details)}"
