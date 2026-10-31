"""A reused first response must match the exact native-generation context."""

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def worker(monkeypatch):
    directory = Path(__file__).resolve().parents[4] / 'experiments'
    monkeypatch.syspath_prepend(str(directory))
    spec = importlib.util.spec_from_file_location('shared_initial_test', directory / 'shared_initial_light_worker.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_exact_native_context_is_required(worker):
    messages = [{'role': 'user', 'content': 'Public inputs only'}]
    worker.validate_initial_context(messages, 'model', 1200, {'messages': messages, 'model': 'model', 'max_tokens': 1200})


@pytest.mark.parametrize('field,value', [('model', 'other'), ('max_tokens', 8192), ('messages', [])])
def test_context_change_cannot_silently_reuse_answer(worker, field, value):
    request = {'model': 'model', 'messages': [{'role': 'user', 'content': 'Original'}], 'max_tokens': 1200}
    other = {**request, field: value}
    with pytest.raises(AssertionError, match='context mismatch'):
        worker.validate_initial_context(other['messages'], other['model'], other['max_tokens'], request)


def test_malformed_journal_is_not_silently_skipped(worker, tmp_path):
    (tmp_path / 'record.jsonl').write_text('{bad JSON', encoding='utf-8')
    with pytest.raises(ValueError):
        worker.events(tmp_path)
