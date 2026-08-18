from __future__ import annotations

import json

from tableflow_bench.processing.adapters import (
    _parse_claude_usage,
    _parse_codex_usage,
    is_infrastructure_error,
)


def test_claude_usage_uses_final_stream_record() -> None:
    text = "\n".join(
        [
            json.dumps({"type": "assistant", "usage": {"input_tokens": 2}}),
            json.dumps(
                {
                    "type": "result",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 60,
                        "cache_creation_input_tokens": 5,
                    },
                }
            ),
        ]
    )
    usage = _parse_claude_usage(text)
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (
        100,
        20,
        60,
        5,
    )


def test_codex_usage_reads_responses_token_shape() -> None:
    text = json.dumps(
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 80,
                "output_tokens": 12,
                "input_tokens_details": {"cached_tokens": 48},
            },
        }
    )
    usage = _parse_codex_usage(text)
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (80, 12, 48)


def test_only_transient_provider_errors_are_retryable() -> None:
    assert is_infrastructure_error("503 service unavailable")
    assert is_infrastructure_error("provider query timed out")
    assert not is_infrastructure_error("Workbook was produced but the formula is wrong")
