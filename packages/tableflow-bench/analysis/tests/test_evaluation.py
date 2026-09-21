import pytest
from types import SimpleNamespace

from tableflow_bench.analysis.common import run_valid_trial, load_jsonl
from tableflow_bench.analysis.evaluation import (
    EVALUATION_PROTOCOL, exception_failure_type, report_text, require_matching_protocol, score_outcome, sdk_failure_type,
)
from tableflow_bench.analysis.scorer import SCORING_VERSION


def test_report_includes_generated_findings_but_not_questions_or_metadata():
    result = {
        "answer": "Revenue rose 4%.", "summary": "Revenue rose 4%.",
        "question_answers": [{"question": "SECRET PROMPT", "answer": "Costs fell 2%."}],
        "key_findings": [{"finding": "Margin improved.", "evidence": ["Revenue rose 4%."]}],
        "meta": {"goal": "SECRET PROMPT"}, "_meta": {"cost_usd": 10000},
        "detailed_appendix": {"analysis_plan": ["SECRET PLAN"], "per_source": {"SECRET FILE": {"findings": ["Units: 7"]}}},
    }
    text = report_text(result)
    assert text.count("Revenue rose 4%.") == 1
    assert "Costs fell 2%." in text and "Units: 7" in text and "Margin improved." in text
    assert "SECRET" not in text and "10000" not in text


def test_sdk_outcome_uses_transport_evidence_not_generated_words():
    assert sdk_failure_type({"status": "completed", "answer": "authentication statistics"}) is None
    assert sdk_failure_type({"status": "needs_input", "_meta": {"failure": {"http_status": 401}}}) == "api_auth"
    assert sdk_failure_type({"status": "needs_input", "_meta": {"failure": {"http_status": 429}}}) == "api_rate_limit"
    assert sdk_failure_type({"status": "completed", "answer": "draft", "_meta": {"artifacts": {"parse_error": "bad JSON"}}}) == "output_parse_error"


def test_parse_failure_counts_as_one_trial_and_scores_zero(tmp_path):
    row = score_outcome("t2rbench", "Revenue is 42 therefore improves", {"reference_key_points": "Revenue is 42"}, "output_parse_error")
    row["failure_type"] = "output_parse_error"
    result = run_valid_trial(lambda: row, metadata={"task_id": "a", "trial_index": 1},
                             attempts_path=tmp_path / "attempts.jsonl", results_path=tmp_path / "results.jsonl")
    assert result["avg"] == 0 and result["attempt_index"] == 1
    assert len(load_jsonl(tmp_path / "results.jsonl")) == 1


def test_old_results_cannot_be_resumed_into_new_protocol():
    with pytest.raises(ValueError, match="different evaluation protocol"):
        require_matching_protocol([{"task_id": "a", "trial_index": 1}])
    require_matching_protocol([{"scoring_version": SCORING_VERSION, "evaluation_protocol": EVALUATION_PROTOCOL}])


def test_sdk_result_message_status_survives_serialization():
    from tableflow.analysis.agents.orchestrator import RunArtifacts, _merge_result
    from tableflow.analysis.insight_entry import _serialize_artifacts

    artifacts = RunArtifacts()
    _merge_result(artifacts, SimpleNamespace(subtype="error_during_execution", is_error=True, api_error_status=401))
    result = {"status": "needs_input", "_meta": {"artifacts": _serialize_artifacts(artifacts)}}
    assert sdk_failure_type(result) == "api_auth"


def test_local_exception_wording_does_not_trigger_api_retry():
    assert exception_failure_type(KeyError("api credential")) == "execution_error"
    assert exception_failure_type(ValueError("column 503")) == "execution_error"


def test_protocol_guard_runs_before_sample_overwrite_or_api_start(tmp_path, monkeypatch):
    from tableflow_bench.analysis import runner

    root = tmp_path / "dabench" / "our" / "model"
    root.mkdir(parents=True)
    (root / "results.jsonl").write_text('{"task_id":"0","trial_index":1}\n')
    sample = root / "sample.jsonl"
    sample.write_text("original\n")
    monkeypatch.setattr(runner, "api_config_from_env", lambda: SimpleNamespace(model="model"))
    args = SimpleNamespace(model="model", output_root=tmp_path, benchmark="dabench", agent="our", data_root=tmp_path, resume=True)
    with pytest.raises(ValueError, match="different evaluation protocol"):
        runner.run(args)
    assert sample.read_text() == "original\n"
