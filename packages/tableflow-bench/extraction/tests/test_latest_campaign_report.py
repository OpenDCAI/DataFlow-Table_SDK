"""Report generation never invents missing rounds or merges superseded DS data."""

import copy
import hashlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import report_latest_our_campaign as report


def bird():
    return {'status': 'closed_with_disclosed_unscored_tasks',
            'model': 'gpt-5.6-terra', 'agent': 'our', 'replicate': 1,
            'fixed_tasks': 300, 'original_model_step_limit': 20,
            'valid_outcomes': 299, 'p1': 74, 'p2': 52, 'reward_sum': 67.4,
            'valid_only_mean_latency_seconds': 85.5,
            'valid_only_tokens': {'input_tokens': 100, 'output_tokens': 10,
                                 'cached_input_tokens': 50}}


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def test_fixed_denominator_and_exact_source_sha(tmp_path):
    path = save(tmp_path / 'bird.json', bird())
    row = report.read_closed(path, 'bird-interact', 'gpt-5.6-terra', 1)
    assert row['unscored'] == 1
    assert row['avg_reward'] == 67.4 / 300
    assert len(row['source_sha256']) == 64


@pytest.mark.parametrize('change', [
    {'status': 'running'}, {'original_model_step_limit': 21},
    {'replicate': 2}, {'p2': 75}, {'valid_outcomes': 301},
])
def test_rejects_invalid_closed_artifact(tmp_path, change):
    data = bird() | change
    path = save(tmp_path / 'bad.json', data)
    with pytest.raises(AssertionError):
        report.read_closed(path, 'bird-interact', 'gpt-5.6-terra', 1)


def test_repaired_ds_has_explicit_profile_and_no_old_answers(tmp_path):
    data = bird() | {'model': 'deepseek-v4-flash',
                     'explicit_product_profile': {'source_commit': report.DS_COMMIT,
                                                  'old_valid_results_used': 0}}
    path = save(tmp_path / 'ds.json', data)
    assert report.read_closed(path, 'bird-interact', 'deepseek-v4-flash', 1)['p1'] == 74
    data['explicit_product_profile']['old_valid_results_used'] = 1
    save(path, data)
    with pytest.raises(AssertionError):
        report.read_closed(path, 'bird-interact', 'deepseek-v4-flash', 1)


def test_missing_runs_do_not_enter_mean_as_zero(tmp_path):
    save(report.source_path(tmp_path, 'bird-interact', 'gpt-5.6-terra', 1), bird())
    result = report.build(tmp_path)
    assert result['closed_units'] == 1 and len(result['groups']) == 6
    group = next(g for g in result['groups'] if g['model'] == 'gpt-5.6-terra'
                 and g['benchmark'] == 'bird-interact')
    assert group['missing_rounds'] == [2, 3]
    assert group['statistics_over_closed_rounds']['p1_rate']['mean'] == 74 / 300
    with pytest.raises(ValueError, match='1/18'):
        report.build(tmp_path, require_complete=True)


def test_superseded_ds_filename_never_selected(tmp_path):
    assert report.source_path(tmp_path, 'spider2-dbt', 'deepseek-v4-flash', 3).name == (
        'deepseek_repaired_spider_r3_closed_20261107.json')


def test_unknown_historical_quality_and_coverage_stay_nr(tmp_path):
    data = report.build(tmp_path)
    baselines = []
    for benchmark, fixed in report.BENCHMARKS.items():
        for model in report.MODELS:
            for agent in ('claude-code', 'codex'):
                for run in (1, 2, 3):
                    baselines.append({'benchmark': benchmark, 'model': model, 'agent': agent,
                                      'run': run, 'fixed_tasks': fixed, 'valid_tasks': None,
                                      'quality_available': False, 'correct': None})
    rendered = report.markdown(data, {'runs': baselines})
    assert rendered.count('## ') == 7
    assert 'NR (official score unavailable)' in rendered
    assert 'NR / NR' in rendered
    assert 'over 3 closed rounds' not in rendered


def test_spider_reuse_must_reconcile(tmp_path):
    data = {'status': 'closed_with_disclosed_unscored_tasks',
            'model': 'gpt-5.6-terra', 'agent': 'our', 'replicate': 1,
            'fixed_tasks': 67, 'actual_agent_request_limit': 20,
            'valid_outcomes': 55, 'submitted': 52, 'correct': 20,
            'latency_valid_only': {'mean': 174.6},
            'valid_record_tokens': {},
            'correct_mechanisms': {'modeled_sql': 12, 'provided_input_only': 6,
                                   'provided_relations_only': 2}}
    path = save(tmp_path / 'spider.json', data)
    assert report.read_closed(path, 'spider2-dbt', 'gpt-5.6-terra', 1)['accuracy'] == 20/67
    bad = copy.deepcopy(data)
    bad['correct_mechanisms']['modeled_sql'] = 13
    save(path, bad)
    with pytest.raises(AssertionError):
        report.read_closed(path, 'spider2-dbt', 'gpt-5.6-terra', 1)


def test_nested_summary_references_are_hash_checked(tmp_path):
    source = save(tmp_path / 'source.json', {'test': True})
    summary = save(tmp_path / 'summary.json', {'benchmarks': {'bird': {'sources': [
        {'file': source.name, 'sha256': hashlib.sha256(source.read_bytes()).hexdigest()}]}}})
    assert report.verified_summary(summary)['file'] == 'summary.json'
    save(source, {'test': False})
    with pytest.raises(AssertionError):
        report.verified_summary(summary)


def test_git_line_ending_conversion_is_not_an_evidence_change():
    original = b'{\r\n  "valid": 300\r\n}\r\n'
    expected = hashlib.sha256(original).hexdigest()
    assert report.evidence_digest_matches(original.replace(b'\r\n', b'\n'), expected)
    assert not report.evidence_digest_matches(b'{\n  "valid": 299\n}\n', expected)


def test_closing_summary_verifies_linux_blob_against_creation_bytes(tmp_path):
    original = b'{\r\n  "correct": 17\r\n}\r\n'
    source = tmp_path / 'source.json'
    source.write_bytes(original.replace(b'\r\n', b'\n'))
    summary = save(tmp_path / 'summary.json', {'sources': [
        {'file': source.name, 'sha256': hashlib.sha256(original).hexdigest()}]})
    assert report.verified_summary(summary)['data']['sources'][0]['file'] == 'source.json'
