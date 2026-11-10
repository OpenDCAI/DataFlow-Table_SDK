from types import SimpleNamespace
from uuid import UUID

from tableflow.processing.agents.swe_responses import provider_request_hints
from tableflow.processing.agents.swe_responses import ResponsesCompletion


def test_deepseek_responses_matches_codex_cache_and_verbosity_hints():
    hints = provider_request_hints('cb/deepseek-v4-flash', 'session-key')
    assert hints == {
        'prompt_cache_key': 'session-key',
        'text': {'verbosity': 'low'},
    }


def test_gpt_responses_request_is_unchanged():
    assert provider_request_hints('gpt-5.6-terra', 'session-key') == {}


def test_claude_model_name_is_unchanged():
    assert provider_request_hints('claude-sonnet-5', 'session-key') == {}


def test_cache_key_is_stable_per_completion_and_isolated_across_sessions(tmp_path):
    config = SimpleNamespace()
    first = ResponsesCompletion(config, tmp_path / 'first', client=object())
    second = ResponsesCompletion(config, tmp_path / 'second', client=object())
    first_key = first.prompt_cache_key
    assert str(UUID(first_key)) == first_key
    assert first.prompt_cache_key == first_key
    assert first.prompt_cache_key != second.prompt_cache_key
