"""Publishing evidence must not publish raw model or benchmark contents."""

import importlib.util
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
import export_extraction_release as exporter
from stable_development_cohort import task_ids


def test_public_development_cohort_is_fixed_and_unique():
    tasks = task_ids()
    assert len(tasks) == len(set(tasks)) == 60
    assert tasks[0] == 'spider__apartment_rentals__01238/l0'
    assert tasks[-1] == 'spider__workshop_paper__05833/l3'


def test_explicit_sdk_profile_is_not_the_experimental_policy(monkeypatch):
    spec = importlib.util.spec_from_file_location('stable_example', ROOT / 'examples/extraction_stable_profile.py')
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    monkeypatch.setattr(example, 'ExtractionEntry', lambda **kwargs: kwargs)
    options = example.create_entry(model='same-model', api_base='http://offline.invalid', api_key='unused')
    assert options['model_name'] == options['fast_model_name'] == 'same-model'
    assert options['repair_mode'] == 'evidence_v2'
    assert options['repair_policy_mode'] == 'legacy'
    assert options['repair_max_evidence_calls'] == 1
    assert not options['fast_semantic_review'] and not options['fast_semantic_planning']


def test_export_uses_an_allowlist_and_keeps_errors_and_zero_scores(tmp_path, monkeypatch):
    root, output = tmp_path / 'run', tmp_path / 'public'
    write = exporter.formal.write
    write(root / 'manifest.json', {'model': 'same-model', 'offline_exclusions': {}})
    write(root / 'runtime_lock.json', {})
    write(root / 'shared_quota.json', {'checked_utc': '2026-10-31T00:00:00+00:00'})
    write(root / 'canonical_readout.json', {'spider': {'fixed_tasks': 67, 'valid': 1, 'submitted': 1,
        'correct': 0, 'jobs': [{'task_id': 'sample', 'score': 0, 'submitted': 1, 'quality_valid': True,
                              'delivery_mechanism': 'modeled_sql'}]}, 'bird': {'valid': 0},
        'accounting': {'duplicates': [], 'malformed': [], 'unknown_usage': 1}})
    path = root / 'trial/usage-ledger/example.jsonl'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'attempt_id': 'request-1', 'http_status': 500, 'usage_known': False,
        'requested_model': 'same-model', 'usage': {}, 'request_snapshot': 'PRIVATE_PATH',
        'prompt': 'PRIVATE_BENCHMARK_TEXT', 'api_key': 'PRIVATE_CREDENTIAL',
        'response_body': 'PRIVATE_RESPONSE'}) + '\n', encoding='utf-8')
    monkeypatch.setattr(exporter.auditor, 'audit', lambda _: None)
    monkeypatch.setattr(exporter.auditor, 'linked_roots', lambda _: [root])
    exporter.export(root, output)
    text = (output / 'request_ledger.jsonl').read_text(encoding='utf-8')
    assert 'PRIVATE_' not in text
    row = json.loads(text)
    assert row['http_status'] == 500 and row['usage_known'] is False
    outcomes = json.loads((output / 'task_outcomes.json').read_text(encoding='utf-8'))
    assert outcomes[0]['score'] == 0
