import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments/bird_interact'))
SPEC = importlib.util.spec_from_file_location('bird_public_restore', ROOT / 'experiments/bird_interact/restore_public_scoring.py')
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_ascii_escape_reconstruction_preserves_semantics(monkeypatch):
    data = [{'instance_id': 'sample_1', 'description': '\u4e2d\u6587', 'sol_sql': ['SELECT 1']}]
    original = (json.dumps(data[0], ensure_ascii=True) + '\n').encode()
    mirror = (json.dumps(data[0], ensure_ascii=False) + '\n').encode()
    monkeypatch.setattr(MODULE, 'HISTORICAL_GT_SHA256', hashlib.sha256(original).hexdigest())
    restored, method = MODULE.historical_bytes(mirror)
    assert restored == original
    assert json.loads(restored) == json.loads(mirror)
    assert method.startswith('lossless_json')


def test_hash_mismatch_is_rejected(monkeypatch):
    monkeypatch.setattr(MODULE, 'HISTORICAL_GT_SHA256', '0' * 64)
    with pytest.raises(ValueError, match='historical GT hash'):
        MODULE.historical_bytes(b'{"instance_id": "changed"}\n')


def test_merge_never_replaces_public_objective():
    original = [{'instance_id': 'a', 'amb_user_query': 'Public question', 'follow_up': {'query': 'Public follow-up'}}]
    gt = [{'instance_id': 'a', 'amb_user_query': 'Untrusted override', 'sol_sql': ['SELECT 1'],
           'test_cases': [], 'external_knowledge': [],
           'follow_up': {'query': 'Untrusted override', 'sol_sql': ['SELECT 2'], 'test_cases': []}}]
    merged = MODULE.merge(original, gt)
    assert merged[0]['amb_user_query'] == 'Public question'
    assert merged[0]['follow_up']['query'] == 'Public follow-up'
    assert original[0].get('sol_sql') is None


def test_merge_duplicate_gt_rejected():
    with pytest.raises(ValueError, match='without duplicates'):
        MODULE.merge([{'instance_id': 'a'}], [{'instance_id': 'a'}, {'instance_id': 'a'}])
