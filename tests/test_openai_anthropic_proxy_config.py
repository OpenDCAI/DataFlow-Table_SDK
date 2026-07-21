from __future__ import annotations

from tableflow.core.openai_anthropic_proxy import (
    _target_api_key,
    _target_base_url,
    _target_max_tokens,
    _target_model,
)


_PROXY_VARS = (
    "TABLEFLOW_PROXY_OPENAI_API_BASE",
    "OPENAI_API_BASE",
    "EVAL_API_BASE",
    "TABLEFLOW_PROXY_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "EVAL_API_KEY",
    "TABLEFLOW_PROXY_OPENAI_MODEL",
    "OPENAI_TARGET_MODEL",
    "EXTRACTION_OPENAI_TARGET_MODEL",
)


def test_proxy_uses_existing_df_openai_configuration(monkeypatch) -> None:
    for name in _PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DF_API_URL", "http://example.test:3000/v1")
    monkeypatch.setenv("DF_API_KEY", "df-key")
    monkeypatch.setenv("INSIGHT_SDK_MODEL", "gpt-4o")

    assert _target_base_url() == "http://example.test:3000/v1"
    assert _target_api_key() == "df-key"
    assert _target_model() == "gpt-4o"


def test_explicit_proxy_configuration_has_priority(monkeypatch) -> None:
    monkeypatch.setenv("DF_API_URL", "http://df.example/v1")
    monkeypatch.setenv("DF_API_KEY", "df-key")
    monkeypatch.setenv("INSIGHT_SDK_MODEL", "gpt-4o")
    monkeypatch.setenv("OPENAI_API_BASE", "http://explicit.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "explicit-key")
    monkeypatch.setenv("OPENAI_TARGET_MODEL", "gpt-4.1")

    assert _target_base_url() == "http://explicit.example/v1"
    assert _target_api_key() == "explicit-key"
    assert _target_model() == "gpt-4.1"


def test_proxy_clamps_claude_code_output_budget(monkeypatch) -> None:
    monkeypatch.delenv("TABLEFLOW_PROXY_MAX_OUTPUT_TOKENS", raising=False)

    assert _target_max_tokens(32000) == 4096
    assert _target_max_tokens(1024) == 1024

    monkeypatch.setenv("TABLEFLOW_PROXY_MAX_OUTPUT_TOKENS", "8192")
    assert _target_max_tokens(32000) == 8192
