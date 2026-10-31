"""Offline accounting and fixed-selection guards for the small BIRD policy trial."""

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def trial(monkeypatch):
    root = Path(__file__).resolve().parents[4]
    directory = root / 'experiments/bird_sql'
    monkeypatch.syspath_prepend(str(directory))
    spec = importlib.util.spec_from_file_location('bird_upgrade_test', directory / 'upgrade_pair.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_selection_does_not_read_answers(trial):
    rows = [{'question_id': index * 10 + level, 'db_id': name, 'difficulty': difficulty}
            for index, name in enumerate('abcdefg')
            for level, difficulty in enumerate(('simple', 'moderate', 'challenging'))]
    first = trial.fixed_sample(rows)
    for row in rows:
        row['SQL'] = 'arbitrary answer changed'
    assert trial.fixed_sample(rows[::-1]) == first
    assert [row['question_id'] for row in first] == [0, 11, 22, 30, 41, 52]


def test_summary_uses_common_valid_only_and_keeps_failed_spend(trial):
    audit = dict.fromkeys(('starts', 'terminals', 'unknown_usage', 'http_errors',
                          'input_tokens', 'output_tokens', 'cached_tokens'), 0)
    audit.update(starts=1, terminals=1, input_tokens=100)
    rows = [dict(arm=arm, question_id=identity, valid=valid, correct=correct,
                 record={'seconds': 2, 'returned_table_match': int(correct)}, audit=audit)
            for arm, identity, valid, correct in (
                ('legacy', 1, True, True), ('adaptive_evidence', 1, True, False),
                ('legacy', 2, True, True), ('adaptive_evidence', 2, False, False))]
    report = trial.summarize(rows)
    assert report['common_valid_pairs'] == 1
    assert report['arms']['legacy']['common_accuracy'] == 1
    assert report['arms']['adaptive_evidence']['common_accuracy'] == 0
    assert report['arms']['adaptive_evidence']['all_attempts']['input_tokens'] == 200


@pytest.mark.parametrize('problem', ['missing_record', 'unmatched', 'unknown_usage', 'http_errors', 'over_budget'])
def test_bad_attempt_is_not_model_failure(trial, tmp_path, monkeypatch, problem):
    record = {'score': {'ex': 0}}
    if problem != 'missing_record':
        trial.write(tmp_path / 'record.json', record)
    audit = dict.fromkeys(('starts', 'terminals', 'missing_ids', 'unknown_usage', 'http_errors'), 0)
    audit.update(starts=1, terminals=1, unmatched_start_ids=[], unmatched_terminal_ids=[],
                 duplicate_ids=[], malformed=[])
    if problem == 'unmatched':
        audit['unmatched_start_ids'] = ['unreconciled']
    elif problem == 'over_budget':
        audit.update(starts=21, terminals=21)
    elif problem in ('unknown_usage', 'http_errors'):
        audit[problem] = 1
    monkeypatch.setattr(trial, 'audit_task', lambda _: audit)
    assert not trial.outcome({'arm': 'legacy', 'question_id': 1}, tmp_path, 0)['valid']
