import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "experiments/bird_interact"))
from report_comparison import latency, read_jsonl_snapshot, summarize


def row(arm="current", task="a", *, error=None, p1=False, p2=False, reward=0.0, elapsed=10, attempt=1):
    return {"arm": arm, "task_id": task, "attempt": attempt, "record": {
        "task_id": task, "error_class": error, "phase1_passed": p1, "phase2_passed": p2,
        "total_reward": reward, "elapsed_seconds": elapsed}}


def test_first_valid_wrong_is_not_replaced_by_later_success():
    report = summarize([row(error="infra_failure"), row(error="agent_failure", attempt=2),
                        row(p1=True, p2=True, reward=1, attempt=3)], ["a"])
    assert report["arms"]["current"]["valid_outcomes"] == 1
    assert report["arms"]["current"]["p1_count"] == 0
    assert report["arms"]["current"]["attempts"] == 3
    assert len(report["additional_valid_attempts_ignored"]) == 1


def test_infra_is_not_zero_quality_and_missing_denominators_are_explicit():
    report = summarize([row(task="a", p1=True, reward=0.7), row(task="b", error="infra_failure")], ["a", "b", "c"])
    arm = report["arms"]["current"]
    assert arm["valid_outcomes"] == arm["infra_unscored"] == arm["not_yet_scanned"] == 1
    assert arm["p1_rate_valid"] == 1
    assert arm["p1_confirmed_fixed_set_lower_bound"] == pytest.approx(1 / 3)
    assert report["common_valid_pairs"]["tasks"] == 0
    assert report["arms"]["control52"]["p1_rate_valid"] is None
    assert report["not_a_final_quality_claim"]


def test_matched_pairs_exclude_asymmetrically_unscored_tasks():
    report = summarize([row("control52", p1=True), row("current", p1=True, p2=True),
                        row("control52", "b", p1=True), row("current", "b", error="infra_failure")], ["a", "b"])
    paired = report["common_valid_pairs"]
    assert paired["task_ids"] == ["a"]
    assert paired["phase1_passed"]["both_correct"] == 1
    assert paired["phase2_passed"]["current_only"] == 1
    assert paired["phase2_passed"]["control_only"] == 0


def test_latency_does_not_turn_missing_measurements_into_zero():
    report = latency([{"elapsed_seconds": 10}, {"elapsed_seconds": 30}, {}, {"elapsed_seconds": float("nan")}])
    assert report["mean_seconds"] == report["p50_seconds"] == 20
    assert report["p90_seconds"] == 28
    assert report["unknown"] == 2
    assert latency([])["mean_seconds"] is None


def test_complete_journal_corruption_is_not_silently_dropped():
    valid = json.dumps(row()).encode() + b"\n"
    rows, partial = read_jsonl_snapshot(valid + b'{"incomplete":')
    assert len(rows) == 1 and partial
    with pytest.raises(ValueError, match="Malformed complete"):
        read_jsonl_snapshot(valid + b"bad\n")
    with pytest.raises(ValueError):
        read_jsonl_snapshot(b"[]\n")


@pytest.mark.parametrize("change", [{"arm": "codex"}, {"task_id": "outside_manifest"}])
def test_rejects_unexpected_manifest_records(change):
    entry = row()
    entry.update(change)
    with pytest.raises(ValueError, match="manifest"):
        summarize([entry], ["a"])


def test_unknown_errors_and_implicit_scores_require_manual_classification():
    with pytest.raises(ValueError, match="Unclassified"):
        summarize([row(error="unexpected_runtime_fault")], ["a"])
    entry = row()
    entry["record"]["phase1_passed"] = None
    with pytest.raises(ValueError, match="boolean"):
        summarize([entry], ["a"])


def test_partial_official_pass_is_visible_but_not_a_valid_paired_outcome():
    report = summarize([row("control52", p1=True), row("current", error="infra_failure", p1=True, reward=0.7)], ["a"])
    current = report["arms"]["current"]
    assert current["valid_outcomes"] == current["p1_count"] == 0
    assert current["accepted_p1_in_infra_partial_records"] == 1
    assert report["common_valid_pairs"]["tasks"] == 0
