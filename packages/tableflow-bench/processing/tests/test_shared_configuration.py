"""Processing inherits shared credentials; explicit caller overrides remain optional."""
import json
from pathlib import Path
import runpy

import pytest

from tableflow.core import config as shared
from tableflow.processing import config as processing


@pytest.fixture(autouse=True)
def isolated_provider_environment(monkeypatch):
    names = {
        *processing.API_KEY_ENV_ORDER, *processing.BASE_URL_ENV_ORDER,
        'DF_API_KEY_FILE', 'DF_PROCESSING_SDK_USE_CODEX_AUTH',
        'TABLEFLOW_CLAUDE_AUTH_TOKEN', 'TABLEFLOW_CLAUDE_ANTHROPIC_BASE_URL',
        'IKUN_CLAUDE_KEY', 'IKUN_BASE_URL', 'ikun', 'IKUN',
        'DF_MODEL', 'DF_PROCESSING_SDK_MODEL', 'EXTRACTION_SDK_MODEL',
        'INSIGHT_SDK_MODEL', 'DF_ROUTER_MODEL',
    }
    for name in names:
        monkeypatch.setenv(name, '')


def test_default_processing_config_uses_shared_settings(monkeypatch):
    monkeypatch.setenv('DF_API_KEY', 'offline-shared-key')
    monkeypatch.setenv('DF_API_URL', 'https://shared.example/v1')
    monkeypatch.setenv('DF_MODEL', 'shared-model')
    config = processing.ProcessingClaudeSDKConfig(swe_provider_protocol='openai_chat')
    assert config.api_key == shared.get_api_key() == 'offline-shared-key'
    assert config.base_url == shared.get_base_url() == 'https://shared.example/v1'
    assert config.model_name == shared.get_model() == 'shared-model'
    assert processing.resolve_api_key_source() == 'DF_API_KEY'
    assert processing.resolve_base_url_source() == 'DF_API_URL'


def test_shared_settings_override_stale_lab_environment(monkeypatch):
    monkeypatch.setenv('DF_API_KEY', 'offline-shared-key')
    monkeypatch.setenv('DF_API_URL', 'https://shared.example/v1')
    monkeypatch.setenv('DF_LAB_API_KEY', 'offline-legacy-key')
    monkeypatch.setenv('DF_LAB_API_URL', 'https://legacy.example/v1')
    config = processing.ProcessingClaudeSDKConfig()
    assert config.api_key == 'offline-shared-key'
    assert config.base_url == 'https://shared.example/v1'
    assert processing.resolve_api_key_source() == 'DF_API_KEY'
    assert processing.resolve_base_url_source() == 'DF_API_URL'


def test_explicit_constructor_overrides_do_not_change_shared_settings(monkeypatch):
    monkeypatch.setenv('DF_API_KEY', 'offline-shared-key')
    monkeypatch.setenv('DF_API_URL', 'https://shared.example/v1')
    monkeypatch.setenv('DF_MODEL', 'shared-model')
    config = processing.ProcessingClaudeSDKConfig(
        api_key='offline-direct-key', base_url='https://direct.example/v1', model_name='direct-model')
    assert (config.api_key, config.base_url, config.model_name) == (
        'offline-direct-key', 'https://direct.example/v1', 'direct-model')
    assert shared.get_api_key() == 'offline-shared-key'
    assert shared.get_base_url() == 'https://shared.example/v1'
    assert shared.get_model() == 'shared-model'


@pytest.mark.parametrize('key_name,url_name', [
    ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL'),
    ('OPENAI_API_KEY', 'OPENAI_BASE_URL'),
    ('DF_LAB_API_KEY', 'DF_LAB_API_URL'),
])
def test_provider_alias_fallbacks_remain_available(monkeypatch, key_name, url_name):
    monkeypatch.setenv(key_name, 'offline-fallback-key')
    monkeypatch.setenv(url_name, 'https://fallback.example/v1')
    config = processing.ProcessingClaudeSDKConfig()
    assert config.api_key == 'offline-fallback-key'
    assert config.base_url == 'https://fallback.example/v1'


def test_unconfigured_processing_has_no_private_endpoint():
    config = processing.ProcessingClaudeSDKConfig()
    assert config.api_key == ''
    assert config.base_url == ''


def test_tracked_global_template_has_empty_key_and_url():
    path = Path(__file__).resolve().parents[4] / 'config.py'
    template = runpy.run_path(str(path))
    assert template['_KEY'] == template['_BASE_URL'] == ''
    assert processing.resolve_api_key() == ''
    assert processing.resolve_base_url() == ''


def test_key_file_does_not_override_shared_environment(monkeypatch, tmp_path):
    path = tmp_path / 'key.json'
    path.write_text(json.dumps({'DF_LAB_API_KEY': 'offline-file-key'}))
    monkeypatch.setenv('DF_API_KEY_FILE', str(path))
    assert processing.resolve_api_key() == 'offline-file-key'
    monkeypatch.setenv('DF_API_KEY', 'offline-shared-key')
    assert processing.resolve_api_key() == 'offline-shared-key'
    diagnostics = json.dumps(processing.api_key_source_diagnostics())
    assert 'offline-shared-key' not in diagnostics and 'offline-file-key' not in diagnostics


def test_global_field_wins_in_explicit_json_key_file(monkeypatch, tmp_path):
    path = tmp_path / 'key.json'
    path.write_text(json.dumps({'DF_LAB_API_KEY': 'offline-legacy-key', 'DF_API_KEY': 'offline-shared-key'}))
    monkeypatch.setenv('DF_API_KEY_FILE', str(path))
    assert processing.resolve_api_key() == 'offline-shared-key'
