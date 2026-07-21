from __future__ import annotations

from tableflow.core.config import (
    DEFAULT_LOCAL_CLAUDE_PROXY_URL,
    claude_sdk_env,
    get_claude_base_url,
    get_openai_proxy_target_url,
)


_CREDENTIAL_VARS = (
    "DF_API_KEY",
    "DF_API_URL",
    "DF_API_PROTOCOL",
    "DF_API_COMPAT",
    "DF_API_URL_MODE",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "TABLEFLOW_CLAUDE_AUTH_TOKEN",
    "TABLEFLOW_CLAUDE_ANTHROPIC_BASE_URL",
    "IKUN_CLAUDE_KEY",
    "IKUN_BASE_URL",
    "ikun",
    "IKUN",
)


def _clear_credentials(monkeypatch) -> None:
    for name in _CREDENTIAL_VARS:
        monkeypatch.delenv(name, raising=False)


def test_ikuncode_df_url_is_forwarded_to_claude_sdk(monkeypatch) -> None:
    _clear_credentials(monkeypatch)
    monkeypatch.setenv("DF_API_URL", "https://api.ikuncode.cc")

    assert get_claude_base_url() == "https://api.ikuncode.cc"


def test_df_key_is_not_overridden_by_stale_anthropic_key(monkeypatch) -> None:
    _clear_credentials(monkeypatch)
    monkeypatch.setenv("DF_API_KEY", "current-df-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stale-anthropic-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "stale-auth-token")

    env = claude_sdk_env()

    assert env["ANTHROPIC_API_KEY"] == "current-df-key"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "current-df-key"


def test_ikun_aliases_supply_key_and_default_base_url(monkeypatch) -> None:
    _clear_credentials(monkeypatch)
    monkeypatch.setenv("IKUN_CLAUDE_KEY", "ikun-key")

    env = claude_sdk_env()

    assert env["ANTHROPIC_API_KEY"] == "ikun-key"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "ikun-key"
    assert env["ANTHROPIC_BASE_URL"] == "https://api.ikuncode.cc"


def test_openai_df_url_is_automatically_routed_through_local_proxy(monkeypatch) -> None:
    _clear_credentials(monkeypatch)
    monkeypatch.setenv("DF_API_KEY", "openai-key")
    monkeypatch.setenv("DF_API_URL", "http://example.test:3000/v1")

    env = claude_sdk_env()

    assert get_openai_proxy_target_url() == "http://example.test:3000/v1"
    assert get_claude_base_url() == DEFAULT_LOCAL_CLAUDE_PROXY_URL
    assert env["ANTHROPIC_BASE_URL"] == DEFAULT_LOCAL_CLAUDE_PROXY_URL
    assert env["ANTHROPIC_API_KEY"] == "openai-key"
