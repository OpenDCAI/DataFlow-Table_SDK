import csv
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
import eval_model_windows as windows
from eval_runtime_amendment import transitioned_lock


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')
    return windows.evidence_reference(path)


def example(tmp_path):
    opening = dict(total_used=100, total_available=1000, total_granted=1100)
    a = dict(total_used=150, total_available=950, total_granted=1100)
    b = dict(total_used=200, total_available=900, total_granted=1100)
    sa = save(tmp_path / 'a.json', {'quota': a})
    sb = save(tmp_path / 'b.json', {'quota': b})
    inventory = tmp_path / 'calls.csv'
    inventory.write_text('started_utc,estimated_finished_utc,model\n'
                         '2026-11-06T00:01:00+00:00,2026-11-06T00:02:00+00:00,foreign\n')
    value = dict(model='target', original_opening_quota=opening,
                 authorized_stop_account_units=350, physical_reserve_account_units=20,
                 evidence_workspace=str(tmp_path), foreign_windows=[dict(
                     model='foreign', opening_quota=a, closing_quota=b,
                     opening_source={**sa, 'field': 'quota'}, closing_source={**sb, 'field': 'quota'},
                     request_inventory=windows.evidence_reference(inventory), local_request_count=1,
                     start_utc='2026-11-06T00:00:00+00:00', end_utc='2026-11-06T00:03:00+00:00')])
    evidence = tmp_path / 'evidence.json'
    save(evidence, value)
    plan = dict(model='target', opening_quota=opening, observed_stop_usd=350, reserve_usd=20)
    return evidence, plan, value


def test_model_projection_keeps_origin_and_counts_failures(tmp_path):
    evidence, plan, _ = example(tmp_path)
    plan = windows.attach_evidence(plan, evidence)
    assert windows.observed_plan_spend(plan, dict(total_used=300, total_available=800)) == 150 / 500000
    assert plan['opening_quota']['total_used'] == 100


@pytest.mark.parametrize('change', ['origin', 'cap', 'reserve', 'source', 'inventory', 'model'])
def test_evidence_is_fail_closed(tmp_path, change):
    evidence, plan, value = example(tmp_path)
    if change == 'origin':
        plan['opening_quota']['total_used'] = 110
    elif change == 'cap':
        plan['observed_stop_usd'] = 351
    elif change == 'reserve':
        plan['reserve_usd'] = 19
    elif change == 'source':
        (tmp_path / 'a.json').write_text('{}')
    elif change == 'inventory':
        (tmp_path / 'calls.csv').write_text('')
    else:
        value['foreign_windows'][0]['model'] = 'other'
        save(evidence, value)
    with pytest.raises(ValueError):
        windows.attach_evidence(plan, evidence)


def test_old_lock_never_rewritten(tmp_path):
    runtime, previous = tmp_path / 'runtime', tmp_path / 'previous'
    name = 'experiments/spider33/run_calculation_context_trial.py'
    path = runtime / name
    path.parent.mkdir(parents=True)
    path.write_text('new')
    save(previous / 'runtime_lock.json', {name: 'old'})
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    old_bytes = (previous / 'runtime_lock.json').read_bytes()
    amendment = tmp_path / 'amendment.json'
    save(amendment, dict(runtime=str(runtime), prior_runtime_lock_sha256=digest(previous / 'runtime_lock.json'),
                        product_unchanged=True, model_policy_unchanged=True,
                        changes={name: {'before': 'old', 'after': digest(path)}}))
    assert transitioned_lock(previous, runtime, amendment, digest)[name] == digest(path)
    assert (previous / 'runtime_lock.json').read_bytes() == old_bytes
    path.write_text('unapproved')
    with pytest.raises(ValueError):
        transitioned_lock(previous, runtime, amendment, digest)


def test_legacy_startup_errors_use_preflight_log_and_require_no_calls(tmp_path):
    import resume_spider_formal as resume
    job = dict(id='example__enhanced', task_id='example', state='preflight_blocked')
    save(tmp_path / 'spider/progress.json', {'jobs': [job]})
    directory = tmp_path / 'spider' / job['id']
    directory.mkdir()
    (directory / 'preflight.stdout.log').write_text('ValueError: Owned trial directory required.')
    assert resume.startup_error_tasks(tmp_path) == {'example'}
    (directory / 'usage.jsonl').write_text('{"event":"start"}\n')
    with pytest.raises(ValueError, match='zero paid'):
        resume.startup_error_tasks(tmp_path)
