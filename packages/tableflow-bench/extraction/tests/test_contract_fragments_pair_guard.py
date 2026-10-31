"""No-provider proof that a diagnostic cannot overlap the live recovery."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
import run_contract_fragments_pair as diagnostic


def prepared(monkeypatch, tmp_path):
    output = tmp_path / 'diagnostic'
    monkeypatch.setattr(diagnostic, 'OUTPUT', output)
    manifest = {'task_id': 'airbnb001', 'maximum_requests_total': 40,
        'max_requests_per_arm': 20, 'grace': 0, 'automatic_retries': False,
        'automatic_expansion': False, 'comparison_axis': 'compatible_public_metadata_fragments_only',
        'runtime_lock_sha256': 'hash', 'proof_sha256': {'off': 'hash', 'on': 'hash'},
        'arm_receipt_sha256': {'off': 'hash', 'on': 'hash'},
        'paid_commands_without_credentials': {'off': ['off'], 'on': ['on']}}
    reads = []

    def read(path):
        reads.append(path)
        return manifest if path.name == 'manifest.json' else {}

    monkeypatch.setattr(diagnostic.prep, 'read', read)
    monkeypatch.setattr(diagnostic.prep, 'digest', lambda path: 'hash')
    monkeypatch.setattr(diagnostic.pair, 'command', lambda path, arm: [arm])
    monkeypatch.setattr(diagnostic.pair, 'check_proofs', lambda *args: None)
    monkeypatch.setattr(diagnostic.pair, 'load_queue', lambda: SimpleNamespace(runtime_lock_errors=lambda *args: []))
    return output, manifest, reads


def test_existing_process_blocks_diagnostic_before_financial_or_model_work(monkeypatch, tmp_path):
    output, _, reads = prepared(monkeypatch, tmp_path)
    monkeypatch.setattr(diagnostic, 'active_original_processes', lambda stage: [123] if stage == diagnostic.RECOVERY else [])
    with pytest.raises(ValueError, match='evaluation is live'):
        diagnostic.validate(output, arms=('off', 'on'), spend_stop_usd=2)
    assert not any(path.name == 'pilot_accounting.json' for path in reads)
    assert not output.exists()


@pytest.mark.parametrize('field,value', [('maximum_requests_total', 41), ('max_requests_per_arm', 21),
                                       ('grace', 1), ('automatic_retries', True), ('automatic_expansion', True)])
def test_loosened_limits_are_rejected(monkeypatch, tmp_path, field, value):
    output, manifest, _ = prepared(monkeypatch, tmp_path)
    manifest[field] = value
    with pytest.raises(ValueError, match='unused frozen diagnostic'):
        diagnostic.validate(output, arms=('off', 'on'), spend_stop_usd=2)
