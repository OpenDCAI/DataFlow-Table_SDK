"""Custom-provider model discovery must explicitly preserve native workspace tools."""

import hashlib
import json
from pathlib import Path

import pytest

from tableflow_bench.extraction.spider2_dbt import runner


@pytest.mark.parametrize('model', ['generic-model', 'claude-sonnet-5', 'deepseek-v4-flash', 'gpt-5.6-terra'])
def test_catalog_is_model_neutral_and_native_not_javascript_only(tmp_path, monkeypatch, model):
    path = runner.write_codex_workspace_catalog(tmp_path / 'catalog.json', model=model)
    entry = json.loads(path.read_text())['models'][0]
    assert entry['slug'] == model and entry['shell_type'] == 'shell_command'
    assert entry['tool_mode'] == 'default_tools' and entry['apply_patch_tool_type'] == 'freeform'
    assert runner.write_codex_workspace_catalog(path, model=model) == path
    monkeypatch.setattr(runner.shutil, 'which', lambda value: value)
    generator = runner.codex_generator(model=model, api_base='http://offline.invalid/v1', api_key='dummy',
                                       workspace_catalog_path=path)
    expected = 'model_catalog_json=' + json.dumps(str(path.resolve()))
    assert expected in generator.command_args and 'web_search="disabled"' in generator.command_args
    assert '--approve-for-me' in generator.command_args
    assert generator.runtime_metadata['workspace_model_catalog_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_different_frozen_catalog_is_not_replaced(tmp_path):
    path = runner.write_codex_workspace_catalog(tmp_path / 'catalog.json', model='one')
    before = path.read_bytes()
    with pytest.raises(ValueError, match='different frozen model catalog'):
        runner.write_codex_workspace_catalog(path, model='two')
    assert path.read_bytes() == before


def test_missing_shell_cannot_be_misreported_as_a_workspace_ready_catalog(tmp_path):
    path = tmp_path / 'catalog.json'
    path.write_text(json.dumps({'models': [{'slug': 'custom', 'shell_type': 'disabled', 'tool_mode': 'code_mode_only'}]}))
    with pytest.raises(ValueError, match='native shell'):
        runner.codex_generator(model='custom', api_base='http://offline.invalid/v1', api_key='dummy',
                               workspace_catalog_path=path)


def test_legacy_default_is_not_silently_reconfigured(monkeypatch):
    monkeypatch.setattr(runner.shutil, 'which', lambda value: value)
    generator = runner.codex_generator(model='custom', api_base='http://offline.invalid/v1', api_key='dummy')
    assert not any('model_catalog_json=' in argument for argument in generator.command_args)
    assert '--approve-for-me' in generator.command_args
