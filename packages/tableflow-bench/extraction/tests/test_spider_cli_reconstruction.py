"""Independent baseline recovery never resets budget or retries a wrong answer."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import run_spider_cli_reconstruction as reconstruction


def test_native_delivery_gate_requires_real_calls_file_edits_and_candidate_not_correctness():
    row = {'state': 'closed', 'quality_valid': True, 'model_calls': 12,
           'accounting': {'unknown_usage': 0, 'unclosed': 0},
           'record': {'changed_files': ['models/result.sql']},
           'score': {'submitted': 1, 'correct': 0}}
    assert reconstruction.gate_ok(row)
    for key, value in [('model_calls', 0), ('model_calls', 21), ('quality_valid', False), ('state', 'running')]:
        assert not reconstruction.gate_ok({**row, key: value})
    assert not reconstruction.gate_ok({**row, 'record': {'changed_files': []}})
    assert not reconstruction.gate_ok({**row, 'score': {'submitted': 0, 'correct': 0}})
    assert not reconstruction.gate_ok({**row, 'accounting': {'unknown_usage': 1, 'unclosed': 0}})


@pytest.mark.parametrize('case', ['cap', 'reserve', 'stale', 'unverified'])
def test_budget_admission_honors_original_cumulative_authorization(monkeypatch, case):
    plan = {'observed_stop_usd': 350, 'reserve_usd': 20}
    snapshot = {'verified': True, 'checked_utc': datetime.now(timezone.utc).isoformat(),
                'quota': {'total_used': 1000000, 'total_available': 100000000}}
    monkeypatch.setattr(reconstruction, 'observed_plan_spend', lambda p, q: 313.576914)
    reconstruction.admitted(plan, snapshot)
    if case == 'cap':
        monkeypatch.setattr(reconstruction, 'observed_plan_spend', lambda p, q: 350)
    elif case == 'reserve':
        snapshot['quota']['total_available'] = 10000000
    elif case == 'stale':
        snapshot['checked_utc'] = (datetime.now(timezone.utc) - timedelta(seconds=301)).isoformat()
    else:
        snapshot['verified'] = False
    with pytest.raises(RuntimeError, match='Original GPT cumulative budget'):
        reconstruction.admitted(plan, snapshot)


def test_evidence_for_other_model_or_new_authorization_is_not_accepted(tmp_path):
    path = tmp_path / 'evidence.json'
    for model, cap, reserve in [('other', 350, 20), ('gpt-5.6-terra', 351, 20), ('gpt-5.6-terra', 350, 0)]:
        path.write_text(json.dumps({'model': model, 'authorized_stop_account_units': cap,
                                   'physical_reserve_account_units': reserve}), encoding='utf-8')
        with pytest.raises(ValueError, match='existing GPT model-cycle authorization'):
            reconstruction.original_plan(path)


def test_missing_reference_is_an_offline_block_not_a_model_retry(tmp_path):
    gold = tmp_path / 'evaluation_suite/gold'
    gold.mkdir(parents=True)
    metadata = {'instance_id': 'task', 'evaluation': {'parameters': {'gold': 'missing.duckdb'}}}
    (gold / 'spider2_eval.jsonl').write_text(json.dumps(metadata) + '\n', encoding='utf-8')
    result = reconstruction.reference_check({'dataset_root': str(tmp_path)}, tmp_path / 'private', 'task')
    assert result == {'ready': False, 'reason': 'official_gold_database_missing'}
    assert not (tmp_path / 'private').exists()


def test_bad_gold_self_match_is_not_sent_to_the_agent(tmp_path, monkeypatch):
    from extraction.spider2_dbt import score
    gold = tmp_path / 'evaluation_suite/gold'
    (gold / 'task').mkdir(parents=True)
    (gold / 'task/data.duckdb').write_bytes(b'offline-fixture')
    (gold / 'spider2_eval.jsonl').write_text(json.dumps({'instance_id': 'task', 'evaluation': {
        'parameters': {'gold': 'data.duckdb'}}}) + '\n', encoding='utf-8')
    calls = []
    def check(**kwargs):
        calls.append(kwargs)
        return {'correct': 0, 'rows': [{'error': 'matcher_error:MissingTable'}]}
    monkeypatch.setattr(score, 'score_submission_isolated', check)
    private = tmp_path / 'private'
    private.mkdir()
    result = reconstruction.reference_check({'dataset_root': str(tmp_path), 'scorer_timeout_seconds': 360},
                                          private, 'task')
    assert result['ready'] is False and result['reason'] == 'official_gold_self_match_failed'
    assert len(calls) == 1 and (private / 'reference-check/score.json').is_file()
    assert not (tmp_path / 'examples').exists()


def test_stale_quota_waits_on_local_broker_without_new_provider_calls(tmp_path, monkeypatch):
    import asyncio
    plan = {'observed_stop_usd': 350, 'reserve_usd': 20}
    snapshot = {'verified': False, 'checked_utc': datetime.now(timezone.utc).isoformat(),
                'quota': {'total_used': 1000000, 'total_available': 100000000}}
    monkeypatch.setattr(reconstruction, 'read', lambda path: snapshot)
    monkeypatch.setattr(reconstruction, 'observed_plan_spend', lambda p, q: 316)
    slept = []
    async def refresh(seconds):
        slept.append(seconds)
        snapshot['verified'] = True
    monkeypatch.setattr(reconstruction.asyncio, 'sleep', refresh)
    asyncio.run(reconstruction.wait_for_admission(plan, tmp_path))
    assert slept == [2]
    assert reconstruction.QUOTA_POLL_SECONDS == 120


def test_known_budget_stop_never_becomes_an_indefinite_quota_wait(tmp_path, monkeypatch):
    import asyncio
    import httpx
    plan = {'observed_stop_usd': 350, 'reserve_usd': 20}
    snapshot = {'verified': True, 'checked_utc': datetime.now(timezone.utc).isoformat(),
                'quota': {'total_used': 1000000, 'total_available': 100000000}}
    monkeypatch.setattr(reconstruction, 'read', lambda path: snapshot)
    monkeypatch.setattr(reconstruction, 'observed_plan_spend', lambda p, q: 350)
    with pytest.raises(httpx.HTTPError, match='cumulative budget'):
        asyncio.run(reconstruction.wait_for_admission(plan, tmp_path))


def test_local_guard_interruption_has_explicit_trace_evidence_not_an_incorrect_score(tmp_path):
    assert not reconstruction.quota_guard_interrupted(tmp_path)
    (tmp_path / 'worker.log').write_text('SQL produced a wrong result.', encoding='utf-8')
    assert not reconstruction.quota_guard_interrupted(tmp_path)
    (tmp_path / 'worker.log').write_text(
        'RuntimeError: Original GPT cumulative budget, reserve or fresh quota verification blocks dispatch.', encoding='utf-8')
    assert reconstruction.quota_guard_interrupted(tmp_path)
