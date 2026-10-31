import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

path = Path(__file__).with_name('probe_projection_entry.py')
spec = importlib.util.spec_from_file_location('projection_probe_test', path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_used_probe_rejects_before_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, 'OUTPUT', tmp_path)
    (tmp_path / 'paid_launch.json').write_text('{}')
    with patch.object(probe.runpy, 'run_path', side_effect=AssertionError('No credentials')), \
         pytest.raises(ValueError, match='used'):
        probe.run()


def test_description_recovery_keeps_duplicate_keys_as_reference_not_merged_contract(tmp_path):
    path = tmp_path / 'models.yml'
    original = 'models:\n  - name: lookup\n    description: One row per category.\nmodels:\n  - name: other\n'
    path.write_text(original)
    assert probe.public_model_description(path, 'lookup') == 'One row per category.'
    assert path.read_text() == original
    path.write_text(original + '  - name: lookup\n    description: A conflicting purpose.\n')
    with pytest.raises(ValueError, match='One bounded'):
        probe.public_model_description(path, 'lookup')


@pytest.mark.parametrize('transport_error', [False, True])
@pytest.mark.parametrize('one_call', [False, True])
def test_real_transport_budget_is_four_total_two_each_and_stops_on_error(tmp_path, monkeypatch, transport_error, one_call):
    monkeypatch.setattr(probe, 'OUTPUT', tmp_path)
    if one_call:
        monkeypatch.setattr(probe, 'ARMS', ('contract_first',))
        monkeypatch.setattr(probe, 'TOTAL_LIMIT', 1)
        monkeypatch.setattr(probe, 'PER_ARM_LIMIT', 1)
    monkeypatch.setattr(probe, 'check', lambda: {})
    monkeypatch.setattr(probe.runpy, 'run_path', lambda *_: None)
    monkeypatch.setenv('BIRD_API_BASE', 'http://39.96.222.203:3000/v1')
    monkeypatch.setenv('BIRD_API_KEY', 'offline-dummy')
    probe.save(tmp_path / 'plan.json', {'objective': 'fixture', 'arguments': {},
                                      'preparations': {arm: {} for arm in probe.ARMS}})
    actual, cancellations = [], []
    def raw(session, method, url, *args, **kwargs):
        actual.append(kwargs['json'])
        if transport_error:
            raise requests.ReadTimeout('fixture')
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"usage":{"prompt_tokens":10,"completion_tokens":2}}'
        return response
    monkeypatch.setattr(requests.sessions.Session, 'request', raw)
    journal = SimpleNamespace(initialize=lambda *_: None,
        append_json=lambda file, row: cancellations.append(row) if 'local-cancellations' in str(file) else None)
    quota = SimpleNamespace(quota_snapshot=lambda *_: {'total_available': 100000000 - len(actual) * 25000,
                                                      'total_granted': 100000000})
    real_loader = probe.load
    trial = real_loader('projection_budget_real', probe.ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_trial.py')
    monkeypatch.setattr(probe, 'load', lambda name, file: journal if 'journal' in name else quota if 'quota' in name else trial)
    monkeypatch.setattr(probe.time, 'sleep', lambda *_: None)
    class FakeModule:
        def __init__(self):
            self.runtime_metadata, self.module_calls = {}, []
        def _write(self, *args):
            for _ in range(3):
                response = requests.post('http://39.96.222.203:3000/v1/chat/completions', json={'max_tokens': 1200})
                if response.status_code != 200:
                    return {'success': False}
            return {'success': True}
    monkeypatch.setattr(probe, 'generator', lambda *_: FakeModule())
    probe.run()
    report = json.loads((tmp_path / 'report.json').read_text())
    assert len(actual) == (1 if transport_error or one_call else 4)
    assert report['shared_request_state']['used'] == len(actual)
    assert all(row['max_tokens'] == 8192 for row in actual)
    if transport_error:
        assert report['stop_reason'] == 'transport_or_account_error' and len(report['rows']) == 1
    elif one_call:
        assert len(report['rows']) == 1 and report['rows'][0]['actual_requests'] == 1
        assert len(cancellations) == 1
    else:
        assert [row['actual_requests'] for row in report['rows']] == [2, 2]
        assert len(cancellations) == 2
    assert (tmp_path / 'closed.json').exists()
