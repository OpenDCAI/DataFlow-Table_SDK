from __future__ import annotations

import asyncio
import json
from pathlib import Path

from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig
from processing_sdk_cc.internal.entry import ProcessingTask
from processing_sdk_cc.internal.runtime.incremental_execution import IncrementalPipelineResult
from processing_sdk_cc.internal.runtime.models import SDKProcessingPayload
from processing_sdk_cc.internal.runtime.orchestrator import SDKProcessingArtifacts
from processing_sdk_cc.internal.runtime.config import SDKProcessingConfig
from processing_sdk_cc.internal.runtime import standalone_runner as runner


def _script(value: int) -> str:
    return f"""
from pathlib import Path
import argparse

parser = argparse.ArgumentParser()
parser.add_argument('--input')
parser.add_argument('--output_path_dir')
args = parser.parse_args()
output = Path(args.output_path_dir)
output.mkdir(parents=True, exist_ok=True)
(output / 'gt.csv').write_text('value\\n{value}\\n', encoding='utf-8')
"""


class _Hygiene:
    def to_dict(self) -> dict[str, object]:
        return {"issues": []}


def _patch_public_checks(monkeypatch) -> None:
    monkeypatch.setattr(runner, "review_generated_script", lambda *args, **kwargs: _Hygiene())
    monkeypatch.setattr(runner, "review_pre_final_lesson_guard", lambda *args, **kwargs: {"valid": True, "issues": []})
    monkeypatch.setattr(runner, "review_plan_conformance", lambda *args, **kwargs: {"valid": True, "issues": []})
    monkeypatch.setattr(runner, "review_workbook_output_evidence", lambda *args, **kwargs: {"public_semantic_checks": []})
    monkeypatch.setattr(runner, "_build_public_finalizer_reports", lambda **kwargs: [])
    monkeypatch.setattr(
        runner,
        "review_semantic_risk",
        lambda **kwargs: type("Report", (), {"to_dict": lambda self: {"valid": True, "blocking_issues": []}})(),
    )
    monkeypatch.setattr(
        runner,
        "build_reflection_context",
        lambda **kwargs: {"stop_reasons": [], "selected_skills": {}, "selected_lessons": [], "failure_families": []},
    )


def _incremental_result(value: int) -> IncrementalPipelineResult:
    return IncrementalPipelineResult(
        success=True,
        payload=SDKProcessingPayload(final_script=_script(value), operation_plan=[{"operation": "join"}]),
        report={
            "success": True,
            "steps": [{"success": True, "attempts": [{"attempt": 1}]}],
        },
    )


def _task(tmp_path: Path) -> ProcessingTask:
    source = tmp_path / "source.csv"
    source.write_text("id,value\\n1,10\\n", encoding="utf-8")
    return ProcessingTask(
        task_id="private-task-value-is-not-selector-input",
        task_objective="Join the input tables and retain all rows.",
        input_paths=[source],
        output_dir=tmp_path / "run",
        score_rule="private-rule-is-not-selector-input",
    )


def _config(tmp_path: Path) -> ProcessingClaudeSDKConfig:
    return ProcessingClaudeSDKConfig(
        model_name="test-model",
        output_root=tmp_path,
        repair_rounds=0,
        incremental_execution="auto",
        semantic_acceptance_gate=True,
    )


def _run(monkeypatch, tmp_path: Path, *, mode: str, monolithic_value: int = 1):
    _patch_public_checks(monkeypatch)
    monkeypatch.setenv("DF_PROCESSING_SDK_DUAL_CANDIDATE", mode)
    monkeypatch.setattr(runner, "run_incremental_pipeline", lambda **kwargs: _async_value(_incremental_result(1)))
    calls: list[dict[str, object]] = []

    async def fake_orchestrator(**kwargs):
        calls.append(kwargs)
        return SDKProcessingPayload(final_script=_script(monolithic_value), operation_plan=[{"operation": "join"}]), SDKProcessingArtifacts()

    monkeypatch.setattr(runner, "_run_processing_orchestrator_with_task_timeout", fake_orchestrator)
    result = asyncio.run(runner.run_processing_task(task=_task(tmp_path), config=_config(tmp_path)))
    return result, calls


async def _async_value(value):
    return value


def test_runtime_dual_candidate_configuration_defaults_to_off(monkeypatch) -> None:
    monkeypatch.delenv("DF_PROCESSING_SDK_DUAL_CANDIDATE", raising=False)
    assert SDKProcessingConfig(model_name="test-model").dual_candidate_mode == "off"
    monkeypatch.setenv("DF_PROCESSING_SDK_DUAL_CANDIDATE", "auto")
    assert SDKProcessingConfig.from_state({"request": {"model": "test-model"}}).dual_candidate_mode == "auto"


def test_dual_candidate_mode_off_keeps_single_incremental_path(monkeypatch, tmp_path: Path) -> None:
    result, calls = _run(monkeypatch, tmp_path, mode="off")

    assert result.success
    assert result.selected_attempt == 1
    assert not calls
    assert len(result.attempts) == 1
    assert result.dual_candidate_selection == {"enabled": False, "trigger_reasons": []}
    assert (tmp_path / "run" / "attempts" / "attempt_1" / "output" / "gt.csv").is_file()


def test_auto_mode_only_enables_documented_high_risk_signals() -> None:
    enabled, reasons = runner._dual_candidate_trigger(
        mode="auto",
        tabular_ir={"nodes": [{"primary_operation": "derive", "dependencies": [], "cardinality_expectation": "preserves"}]},
        optimizer_plan={"logical_plan": [{"status": "planned", "risk": {"level": "low"}}]},
        incremental_report={"success": True, "steps": [{"success": True, "attempts": [{"attempt": 1}]}]},
    )
    assert not enabled
    assert reasons == []

    enabled, reasons = runner._dual_candidate_trigger(
        mode="auto",
        tabular_ir={"nodes": [{"primary_operation": "join", "dependencies": [], "cardinality_expectation": "unknown"}]},
        optimizer_plan={"logical_plan": []},
        incremental_report={"success": True, "steps": []},
    )
    assert enabled
    assert reasons == ["join_cardinality"]


def test_always_runs_isolated_monolithic_candidate_without_repair_context(monkeypatch, tmp_path: Path) -> None:
    result, calls = _run(monkeypatch, tmp_path, mode="always")

    assert result.success
    assert result.selected_attempt == 1
    assert len(result.attempts) == 2
    assert result.dual_candidate_selection["status"] == "selected"
    assert result.dual_candidate_selection["selected_candidate_id"] == "incremental"
    assert len(calls) == 1
    assert calls[0]["repair_context"] is None
    assert (tmp_path / "run" / "candidates" / "incremental" / "output" / "gt.csv").is_file()
    assert (tmp_path / "run" / "candidates" / "monolithic" / "output" / "gt.csv").is_file()

    selection = json.loads((tmp_path / "run" / "dual_candidate_selection.json").read_text(encoding="utf-8"))
    serialized = json.dumps(selection).casefold()
    for forbidden in ("task_id", "gold", "evaluator", "expected", "score_rule", "accepted_for_runtime"):
        assert forbidden not in serialized


def test_selector_abstain_does_not_choose_either_candidate(monkeypatch, tmp_path: Path) -> None:
    result, calls = _run(monkeypatch, tmp_path, mode="always", monolithic_value=2)

    assert len(calls) == 1
    assert not result.success
    assert result.selected_attempt is None
    assert result.dual_candidate_selection["status"] == "abstain"
    assert result.dual_candidate_selection["selected_candidate_id"] is None
