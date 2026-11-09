"""Acceptance export must not carry raw installation logs into public evidence."""

import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('freeze_export', ROOT / 'scripts/export_extraction_freeze_acceptance.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_existing_evidence_never_overwritten(tmp_path):
    with pytest.raises(ValueError, match='Fresh evidence'):
        module.export(None, None, None, tmp_path)


def test_public_evidence_is_allowlisted():
    path = ROOT / 'packages/tableflow-bench/extraction/evaluation_artifacts/freeze_review_20261109/acceptance_summary.json'
    row = json.loads(path.read_text(encoding='utf-8'))
    assert row['model_calls'] == 0 and len(row['checks']) == 8
    assert all(set(item) == {'name', 'returncode'} and item['returncode'] == 0 for item in row['checks'])
    assert row['frozen_package_tests']['passed'] == 2347
    assert row['frozen_package_tests']['skipped'] == 4
    assert row['smoke_passed'] == 9
    assert not any(key in json.dumps(row) for key in ('stdout', 'stderr', 'api_key', 'response_body'))
