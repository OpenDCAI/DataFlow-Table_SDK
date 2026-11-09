"""A reader-facing summary must preserve source identity, denominators and missing values."""

import copy
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import present_extraction_results as presenter


@pytest.fixture(scope='module')
def current():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Report must be offline')):
        return presenter.build()


def test_all_six_groups_have_three_records_per_agent_without_paid_calls(current):
    assert current['model_calls'] == 0 and len(current['groups']) == 6
    for group in current['groups']:
        assert len(group['records']) == 9
        assert {(row['agent'], row['run']) for row in group['records']} == {
            (agent, run) for agent in presenter.AGENTS for run in (1, 2, 3)}


def test_reconstruction_never_claims_the_missing_original_was_restored(current):
    assert not current['original_r1_restored']
    assert len(current['displaced_but_not_restored_original_r1']) == 2
    assert all(not row['quality_available'] for row in current['displaced_but_not_restored_original_r1'])
    group = next(g for g in current['groups'] if g['benchmark'] == 'spider2-dbt' and g['model'] == 'gpt-5.6-terra')
    for agent, correct in [('claude-code', 14), ('codex', 7)]:
        row = next(r for r in group['records'] if (r['agent'], r['run']) == (agent, 1))
        assert row['origin'] == 'independent_reconstruction_not_original_r1'
        assert row['correct'] == correct and row['valid'] == 63 and row['unscored'] == 4


def test_missing_latency_and_protocol_failures_remain_visible(current):
    group = next(g for g in current['groups'] if g['benchmark'] == 'spider2-dbt' and g['model'] == 'deepseek-v4-flash')
    rows = [row for row in group['records'] if row['agent'] == 'claude-code']
    assert next(row for row in rows if row['run'] == 1)['mean_latency_seconds'] is None
    assert '2' in presenter.mean_cell(rows, group['benchmark'])
    text = presenter.markdown(current)
    assert '21/21/66' in text and 'NR' in text and '†' in text
    assert '344.288986' in text


def test_unclosed_measurement_is_not_accepted_as_a_reconstructed_round():
    data = json.loads((presenter.EVIDENCE / 'gpt_spider_cli_reconstruction_closed_v2.json').read_text())
    data = copy.deepcopy(data)
    data['controller_state_snapshot']['state'] = 'running'
    with pytest.raises(ValueError):
        presenter.reconstruct_rows(data)


def test_cc_audit_keeps_summary_only_r1_distinct_from_task_level_scores(current):
    audit = current['deepseek_spider_claude_code_verification']
    assert [row['task_level_score_verified'] for row in audit['runs']] == [False, True, True]
    assert audit['reported_three_record_mean'] == 47 / 201
    assert audit['task_level_verified_r2_r3_mean'] == 31 / 134
    assert [row['correct'] for row in audit['runs']] == [16, 16, 15]
    assert not audit['scorer_reexecuted'] and audit['model_calls'] == 0


def test_source_explanation_stays_in_appendix_not_hidden_or_repeated_in_header(current):
    text = presenter.markdown(current)
    body, appendix = text.split('## 附注：来源与可比性', 1)
    assert '原始 R1 文件未恢复' not in body
    assert '原始 R1 文件未恢复' in appendix
    assert '修正后的桥接/工具配置' in appendix
    assert '23.1%' in appendix
