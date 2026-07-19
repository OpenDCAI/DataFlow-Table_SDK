from __future__ import annotations

from processing_sdk_cc.internal.runtime.config import SDKProcessingConfig
from processing_sdk_cc.internal.runtime.model_router import (
    _chat_completions_url,
    _provider_rate_state_path,
    _reserve_shared_provider_slot,
    is_openai_compatible_model,
)
from processing_sdk_cc.internal.runtime.subagents import build_subagents


def test_node_model_routing_assigns_analysis_and_fast_roles() -> None:
    config = SDKProcessingConfig(
        model_name="claude-sonnet-4-6",
        analysis_model="claude-opus-4-8",
        fast_model="deepseek-v4-flash",
        node_model_routing=True,
    )

    assert config.model_for_node("tabular_optimizer") == "claude-opus-4-8"
    assert config.model_for_node("code_generator") == "deepseek-v4-flash"
    # Non-Claude models stay on the Claude orchestrator for in-agent Tasks;
    # the explicit prepass router owns their OpenAI-compatible transport.
    agents = build_subagents(config)
    assert agents["tabular_optimizer"].model == "claude-opus-4-8"
    assert agents["code_generator"].model == "inherit"


def test_node_model_routing_can_be_disabled_for_single_model_ablation() -> None:
    config = SDKProcessingConfig(
        model_name="claude-sonnet-4-6",
        analysis_model="claude-opus-4-8",
        fast_model="deepseek-v4-flash",
        node_model_routing=False,
    )

    assert config.model_for_node("tabular_optimizer") == "claude-sonnet-4-6"
    assert all(agent.model == "inherit" for agent in build_subagents(config).values())


def test_model_router_selects_transport_and_endpoint() -> None:
    assert is_openai_compatible_model("deepseek-v4-flash") is True
    assert is_openai_compatible_model("claude-sonnet-4-6") is False
    assert _chat_completions_url("http://example.test") == "http://example.test/v1/chat/completions"
    assert _chat_completions_url("http://example.test/v1/") == "http://example.test/v1/chat/completions"


def test_provider_rate_slots_are_shared_through_state_file(tmp_path, monkeypatch) -> None:
    state_path = tmp_path / "provider-rate.state"
    monkeypatch.setenv("DF_PROCESSING_SDK_PROVIDER_RATE_STATE", str(state_path))

    assert _provider_rate_state_path() == state_path
    assert _reserve_shared_provider_slot(interval_sec=0.4, now=100.0) == 100.0
    assert _reserve_shared_provider_slot(interval_sec=0.4, now=100.0) == 100.4
    assert float(state_path.read_text(encoding="ascii")) == 100.8


def test_provider_rate_state_defaults_to_provider_specific_file(monkeypatch) -> None:
    monkeypatch.delenv("DF_PROCESSING_SDK_PROVIDER_RATE_STATE", raising=False)
    monkeypatch.setenv("DF_LAB_API_URL", "http://provider-a.test:13000/")
    first = _provider_rate_state_path()
    monkeypatch.setenv("DF_LAB_API_URL", "http://provider-b.test:13000/")
    second = _provider_rate_state_path()

    assert first != second
    assert first.name.startswith("dataflow-provider-rate-")
