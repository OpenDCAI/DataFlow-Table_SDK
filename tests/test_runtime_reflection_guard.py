from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig
from processing_sdk_cc.internal.runtime.standalone_runner import (
    AttemptResult,
    _blocked_execution_result,
    _output_artifact_contract_report,
    _pre_execution_script_guard,
    _provider_runtime_error_attempt,
    _public_feedback_from_reports,
    _reflection_acceptance_guard,
    _reflection_broadness_report,
    _repair_context_from_attempt,
    _sdk_config,
    _workbook_failure_feedback,
    run_processing_task,
)
from processing_sdk_cc.internal.runtime.models import SDKProcessingPayload
from processing_sdk_cc.internal.runtime.orchestrator import SDKProcessingArtifacts, _compact_repair_context_for_prompt
from processing_sdk_cc.internal.sandbox.python_runner import PythonExecutionResult
from processing_sdk_cc.internal.runtime.reflection_router import build_reflection_context


def test_sdk_config_forwards_short_context_and_runtime_flags(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DF_PROCESSING_SDK_SHORT_CONTEXT", "1")
    monkeypatch.setenv("DF_PROCESSING_SDK_BARE_MODE", "0")
    monkeypatch.setenv("DF_PROCESSING_SDK_ISOLATE_CONFIG", "1")

    runtime = _sdk_config(ProcessingClaudeSDKConfig(model_name="test", output_root=tmp_path))

    assert runtime.short_context_mode is True
    assert runtime.bare_mode is False
    assert runtime.isolate_claude_config is True


def test_workbook_semantic_failures_enter_repair_failure_codes() -> None:
    feedback = _workbook_failure_feedback(
        {
            "blocking_issues": [],
            "public_semantic_checks": [
                {
                    "blocking_issues": [
                        {
                            "code": "workbook_existing_target_value_overwritten_in_continuation",
                            "message": "Existing value changed.",
                        }
                    ]
                }
            ],
        }
    )

    assert feedback["failure_codes"][0]["source"] == "workbook_evidence"
    assert feedback["failure_codes"][0]["code"] == "workbook_existing_target_value_overwritten_in_continuation"


def _repair_context(attempt: AttemptResult, *, task_objective: str = "Write gt.csv from public CSV inputs.") -> dict:
    return _repair_context_from_attempt(
        attempt,
        task_objective=task_objective,
        workspace_manifest=[],
        workbook_task_contract={},
        data_profiling={},
    )


def test_provider_runtime_error_attempt_is_detected_without_semantic_retry_spend() -> None:
    attempt = AttemptResult(
        attempt_index=1,
        payload_summary="Provider/runtime error before final script: RuntimeError: provider query timed out after 60 seconds",
        script_path="",
        hygiene_report={},
        execution_result={"stderr": "[pre_execution_script_guard] blocked execution: empty_solution_script"},
        reflection_report={
            "failure_families": ["provider_error"],
            "stop_reasons": ["provider_runtime_error_retry_later", "provider_timeout"],
        },
    )

    assert _provider_runtime_error_attempt(attempt) is True


def test_execution_timeout_is_retryable_infrastructure_failure() -> None:
    attempt = AttemptResult(
        attempt_index=1,
        payload_summary="Generated script was executed.",
        script_path="solution.py",
        hygiene_report={},
        execution_result={
            "returncode": 124,
            "stderr": "Solution subprocess timed out after 600 seconds.",
        },
        reflection_report={},
    )

    assert _provider_runtime_error_attempt(attempt) is True


def test_reflection_broadness_report_accepts_compact_reflection() -> None:
    report = _reflection_broadness_report(
        {
            "failure_families": ["join", "schema_projection"],
            "selected_skills": {
                "selected_skills": [
                    {"skill_id": "join_key_auditor"},
                    {"skill_id": "csv_lifecycle_ledger"},
                ]
            },
            "selected_lessons": [
                {"lesson_id": "csv_normalized_key_join_cardinality"},
            ],
            "bounded_repair_plan": {"repair_scopes": ["join_key_binding", "final_projection"]},
        }
    )

    assert report["valid"] is True
    assert report["violations"] == []


def test_compact_repair_context_keeps_blocker_and_previous_code_without_full_replay(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text("df = left.merge(right, on=['country_code', 'processing_type'], how='left')\n", encoding="utf-8")
    attempt = AttemptResult(
        attempt_index=1,
        payload_summary="generated pandas script",
        script_path=str(script),
        hygiene_report={"issues": [], "pre_execution_script_guard": {"valid": True, "issues": []}},
        execution_result={"stderr": "", "returncode": 0, "output_files": ["gt.csv"]},
        finalizer_reports=[],
        semantic_risk_report={
            "valid": False,
            "blocking_issues": [
                {
                    "code": "public_single_key_merge_uses_extra_keys",
                    "message": "Task binds one public join key but generated code added another key.",
                    "repair_scope": "join_key_binding",
                }
            ],
        },
        reflection_report={
            "failure_families": ["join"],
            "bounded_repair_plan": {
                "repair_allowed": True,
                "repair_scopes": ["join_key_binding"],
                "strategy": "localized_semantic_repair",
                "preserve_passing_checks": True,
            },
        },
    )

    context = _repair_context(
        attempt,
        task_objective="Left join the transformed rows with aggregate stats on country_code.",
    )
    compact = _compact_repair_context_for_prompt(context)
    serialized = json.dumps(compact, ensure_ascii=False)

    assert compact["semantic_gate"]["valid"] is False
    assert compact["semantic_gate"]["blocking_issues"][0]["code"] == "public_single_key_merge_uses_extra_keys"
    assert compact["failure_codes"][0]["code"] == "public_single_key_merge_uses_extra_keys"
    assert "processing_type" in compact["previous_code_excerpt"]
    assert "experience_replay_summary" not in serialized


def test_reflection_promotes_pivot_blocker_to_pivot_scope() -> None:
    report = build_reflection_context(
        task_objective=(
            "Group by type name, calculate count, average price difference, average era span and "
            "total appearances. Transform type name from row dimension to column dimension."
        ),
        modality="csv",
        generated_code="r12 = pd.DataFrame([output_data])",
        execution_result={
            "returncode": 2,
            "stderr": "[pre_execution_script_guard] blocked execution: multi_metric_groupby_pivot_drops_non_pivot_metrics",
            "output_files": [],
        },
        hygiene_report={
            "pre_final_lesson_guard": {
                "valid": False,
                "issues": [
                    {
                        "code": "multi_metric_groupby_pivot_drops_non_pivot_metrics",
                        "repair_scope": "pivot_block",
                    }
                ],
            }
        },
        finalizer_reports=[],
        public_validation_report={},
    )

    assert report["failure_families"][0] == "pivot"
    assert "pivot_block" in report["bounded_repair_plan"]["repair_scopes"]


def test_reflection_promotes_public_single_key_blocker_to_join_scope() -> None:
    report = build_reflection_context(
        task_objective="Rule 9: join the summary table on country_code.",
        modality="csv",
        generated_code="out = left.merge(right, on=['country_code', 'processing_type'])",
        execution_result={
            "returncode": 2,
            "stderr": "[pre_execution_script_guard] blocked execution: public_single_key_merge_uses_extra_keys",
            "output_files": [],
        },
        hygiene_report={
            "pre_final_lesson_guard": {
                "valid": False,
                "issues": [
                    {
                        "code": "public_single_key_merge_uses_extra_keys",
                        "repair_scope": "join_key_binding",
                    }
                ],
            }
        },
        finalizer_reports=[],
        public_validation_report={},
    )

    assert report["failure_families"][0] == "join"
    assert "join_key_binding" in report["bounded_repair_plan"]["repair_scopes"]


def test_reflection_broadness_report_blocks_overbroad_reflection() -> None:
    report = _reflection_broadness_report(
        {
            "failure_families": ["join", "groupby", "sort", "numeric", "schema"],
            "selected_skills": {
                "selected_skills": [
                    {"skill_id": "join_key_auditor"},
                    {"skill_id": "groupby_pivot_grain"},
                    {"skill_id": "sort_topk_order"},
                    {"skill_id": "numeric_formula_scale"},
                    {"skill_id": "artifact_finalizer_hygiene"},
                ]
            },
            "selected_lessons": [
                {"lesson_id": "a"},
                {"lesson_id": "b"},
                {"lesson_id": "c"},
                {"lesson_id": "d"},
                {"lesson_id": "e"},
            ],
            "bounded_repair_plan": {
                "repair_scopes": [
                    "s1",
                    "s2",
                    "s3",
                    "s4",
                    "s5",
                    "s6",
                    "s7",
                    "s8",
                    "s9",
                ]
            },
        }
    )

    assert report["valid"] is False
    assert set(report["violations"]) == {
        "too_many_failure_families",
        "too_many_selected_skills",
        "too_many_selected_lessons",
        "too_many_repair_scopes",
    }


def test_reflection_acceptance_guard_blocks_stop_reasons() -> None:
    broadness = _reflection_broadness_report(
        {
            "failure_families": [],
            "selected_skills": {"selected_skills": []},
            "selected_lessons": [],
            "bounded_repair_plan": {"repair_scopes": []},
        }
    )

    guard = _reflection_acceptance_guard(
        accepted_before_reflection_guard=True,
        reflection_report={"stop_reasons": ["forbidden_oracle_signal_detected"]},
        reflection_broadness_report=broadness,
    )

    assert guard["accepted_after_reflection_guard"] is False
    assert guard["blocking_stop_reasons"] == ["forbidden_oracle_signal_detected"]


def test_pre_execution_script_guard_blocks_blank_script(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(" \n\t", encoding="utf-8")

    guard = _pre_execution_script_guard(script)
    assert guard["valid"] is False
    assert guard["issues"][0]["code"] == "empty_solution_script"

    execution = _blocked_execution_result(
        script_path=script,
        input_dir=tmp_path,
        output_dir=tmp_path / "output",
        guard_report=guard,
    )
    assert execution.returncode != 0
    assert "empty_solution_script" in execution.stderr

    feedback = _public_feedback_from_reports(
        hygiene_report={"issues": [], "pre_execution_script_guard": guard},
        finalizer_reports=[],
    )
    assert feedback["failure_codes"][0]["source"] == "pre_execution_script_guard"
    assert feedback["failure_codes"][0]["code"] == "empty_solution_script"


def test_empty_script_routes_to_code_writer_regenerate_scope(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text("", encoding="utf-8")
    guard = _pre_execution_script_guard(script)
    execution = _blocked_execution_result(
        script_path=script,
        input_dir=tmp_path,
        output_dir=tmp_path / "output",
        guard_report=guard,
    )

    reflection = build_reflection_context(
        task_objective="Write gt.csv with transformed rows.",
        modality="csv",
        generated_code="",
        execution_result=execution.to_dict(),
        hygiene_report={"issues": [], "pre_execution_script_guard": guard},
        finalizer_reports=[],
        public_validation_report={"runtime_accepted": False},
        public_evidence={"public profile", "output schema"},
    )

    assert reflection["failure_families"] == ("code_writer_output",)
    repair_plan = reflection["bounded_repair_plan"]
    assert repair_plan["repair_allowed"] is True
    assert "code_writer_regenerate_script" in repair_plan["repair_scopes"]


def test_future_intent_script_routes_to_code_writer_regenerate_scope(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text("I'll work through this systematically, profiling the inputs before writing the script.", encoding="utf-8")
    guard = _pre_execution_script_guard(script)
    assert guard["valid"] is False
    assert guard["issues"][0]["code"] == "future_intent_solution_script"

    execution = _blocked_execution_result(
        script_path=script,
        input_dir=tmp_path,
        output_dir=tmp_path / "output",
        guard_report=guard,
    )
    reflection = build_reflection_context(
        task_objective="Write gt.csv with transformed rows.",
        modality="csv",
        generated_code=script.read_text(encoding="utf-8"),
        execution_result=execution.to_dict(),
        hygiene_report={"issues": [], "pre_execution_script_guard": guard},
        finalizer_reports=[],
        public_validation_report={"runtime_accepted": False},
        public_evidence={"public profile", "output schema"},
    )

    assert reflection["failure_families"] == ("code_writer_output",)
    repair_plan = reflection["bounded_repair_plan"]
    assert repair_plan["repair_allowed"] is True
    assert "code_writer_regenerate_script" in repair_plan["repair_scopes"]


def test_future_intent_guard_does_not_block_real_script_comment(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "import argparse\n"
        "# I will inspect only public inputs through code below.\n"
        "def main():\n"
        "    pass\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    guard = _pre_execution_script_guard(script)
    assert guard["valid"] is True


def test_pre_execution_guard_blocks_saving_data_only_workbook(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "from openpyxl import load_workbook\n"
        "wb = load_workbook('input.xlsx', data_only=True)\n"
        "wb.create_sheet('Summary')\n"
        "wb.save('output.xlsx')\n",
        encoding="utf-8",
    )

    guard = _pre_execution_script_guard(script)

    assert guard["valid"] is False
    assert guard["issues"][0]["code"] == "data_only_workbook_saved"
    assert guard["issues"][0]["repair_scope"] == "workbook_formula_preservation"


def test_pre_execution_guard_allows_separate_data_only_reader(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "import openpyxl\n"
        "cached = openpyxl.load_workbook('input.xlsx', data_only=True)\n"
        "editable = openpyxl.load_workbook('input.xlsx', data_only=False)\n"
        "editable['Summary']['A1'] = cached.active['A1'].value\n"
        "editable.save('output.xlsx')\n",
        encoding="utf-8",
    )

    guard = _pre_execution_script_guard(script)

    assert guard["valid"] is True


def test_pivot_length_mismatch_is_classified_as_pivot_shape_issue() -> None:
    reflection = build_reflection_context(
        task_objective="Group records and pivot type_name into columns.",
        modality="csv",
        generated_code="r12 = grouped.pivot_table(index='metric', columns='type_name', values='count')\nr12.index = [0]\n",
        execution_result={
            "returncode": 1,
            "stderr": "ValueError: Length mismatch: Expected axis has 4 elements, new values have 1 elements",
        },
        hygiene_report={"issues": []},
        finalizer_reports=[],
        public_validation_report={"runtime_accepted": False},
        public_evidence={"public profile", "output schema"},
    )

    assert reflection["failure_families"][0] == "pivot"
    assert "pivot_block" in reflection["bounded_repair_plan"]["repair_scopes"]


def test_repair_context_exposes_empty_script_repair_target(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text("", encoding="utf-8")
    guard = _pre_execution_script_guard(script)
    execution = _blocked_execution_result(
        script_path=script,
        input_dir=tmp_path,
        output_dir=tmp_path / "output",
        guard_report=guard,
    )
    reflection = {
        "bounded_repair_plan": {
            "repair_allowed": True,
            "repair_scopes": ["code_writer_regenerate_script"],
            "strategy": "deterministic_or_small_code_hygiene_repair",
        },
        "stop_reasons": [],
    }
    attempt = AttemptResult(
        attempt_index=1,
        payload_summary="Script replay only mode: no match.",
        script_path=str(script),
        hygiene_report={"issues": [], "pre_execution_script_guard": guard},
        execution_result=execution.to_dict(),
        finalizer_reports=[],
        reflection_report=reflection,
        accepted_for_runtime=False,
    )

    repair_context = _repair_context(attempt)

    target = repair_context["repair_target"]
    assert target["kind"] == "code_writer_output_failure"
    assert target["repair_allowed"] is True
    assert target["failure_codes"] == ["empty_solution_script"]
    assert "code_writer_regenerate_script" in target["repair_scopes"]
    assert "complete runnable Python argparse script" in target["instruction"]
    assert target["forbidden_runtime_inputs"] == [
        "gold answers",
        "expected values",
        "evaluator diffs",
        "oracle feedback",
        "task-id fallback",
    ]
    preview = repair_context["repair_memory_preview"]
    assert preview["schema_version"] == "dataflow.sdk_repair_memory_preview.v1"
    assert preview["lesson_recall_decision"]["runtime_phase"] == "repair"
    assert any("gold/evaluator" in item for item in preview["policy"])
    assert repair_context["previous_payload"]["repair_memory_preview"] == preview


def test_output_artifact_contract_reports_successful_script_without_output(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    execution = PythonExecutionResult(
        returncode=0,
        stdout="done",
        stderr="",
        command=["python", "solution.py"],
        output_files=[],
    )

    report = _output_artifact_contract_report(
        execution=execution,
        output_dir=output_dir,
        modality="csv",
    )

    assert report["status"] == "fail"
    assert report["code"] == "missing_output_artifact"
    assert report["severity"] == "blocking"
    assert report["repair_scope"] == "output_path"
    assert report["observed_artifacts"] == []
    assert "gt.csv" in report["accepted_patterns"]

    feedback = _public_feedback_from_reports(
        hygiene_report={"issues": []},
        finalizer_reports=[report],
    )
    assert feedback["failure_codes"][0]["source"] == "public_finalizer"
    assert feedback["failure_codes"][0]["code"] == "missing_output_artifact"


def test_missing_output_artifact_routes_to_output_write_repair(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text("print('done')\n", encoding="utf-8")
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    execution = PythonExecutionResult(
        returncode=0,
        stdout="done",
        stderr="",
        command=["python", str(script)],
        output_files=[],
    )
    finalizer_report = _output_artifact_contract_report(
        execution=execution,
        output_dir=output_dir,
        modality="csv",
    )
    reflection = build_reflection_context(
        task_objective="Write gt.csv with the transformed rows.",
        modality="csv",
        generated_code=script.read_text(encoding="utf-8"),
        execution_result=execution.to_dict(),
        hygiene_report={"issues": []},
        finalizer_reports=[finalizer_report],
        public_validation_report={"runtime_accepted": False},
        public_evidence={"public profile", "output schema"},
    )

    assert "output_path" in reflection["failure_families"]
    assert reflection["bounded_repair_plan"]["repair_allowed"] is True
    assert "output_path" in reflection["bounded_repair_plan"]["repair_scopes"]

    attempt = AttemptResult(
        attempt_index=1,
        payload_summary="Script exited without writing gt.csv.",
        script_path=str(script),
        hygiene_report={"issues": []},
        execution_result=execution.to_dict(),
        finalizer_reports=[finalizer_report],
        reflection_report=reflection,
        accepted_for_runtime=False,
    )
    repair_context = _repair_context(attempt, task_objective="Write gt.csv with the transformed rows.")

    target = repair_context["repair_target"]
    assert target["kind"] == "code_writer_output_failure"
    assert target["repair_allowed"] is True
    assert target["failure_codes"] == ["missing_output_artifact"]
    assert "final_output_write" in target["repair_scopes"]
    assert "gold answers" in target["forbidden_runtime_inputs"]


def test_output_artifact_contract_passes_when_gt_csv_exists(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "gt.csv").write_text("id,value\n1,2\n", encoding="utf-8")
    execution = PythonExecutionResult(
        returncode=0,
        stdout="done",
        stderr="",
        command=["python", "solution.py"],
        output_files=[str(output_dir / "gt.csv")],
    )

    report = _output_artifact_contract_report(
        execution=execution,
        output_dir=output_dir,
        modality="csv",
    )

    assert report["status"] == "passed"
    assert "gt.csv" in report["observed_artifacts"]


def test_processing_task_script_replay_only_no_match_uses_empty_script_guard(tmp_path: Path) -> None:
    raw = tmp_path / "input.csv"
    raw.write_text("id,value\n1,2\n", encoding="utf-8")
    task = SimpleNamespace(
        task_id="T999",
        task_objective="Write gt.csv with the input rows.",
        input_paths=[raw],
        output_dir=tmp_path / "run",
        score_rule="",
        data_profiling={},
        workbook_task_contract={},
    )
    config = ProcessingClaudeSDKConfig(
        model_name="claude-opus-4-6",
        base_url="",
        api_key="",
        repair_rounds=0,
        max_turns=1,
        script_replay_only=True,
    )

    result = asyncio.run(run_processing_task(task=task, config=config))

    assert result.success is False
    assert len(result.attempts) == 1
    attempt = result.attempts[0]
    assert attempt.execution_result["returncode"] == 2
    assert "empty_solution_script" in attempt.execution_result["stderr"]
    assert attempt.hygiene_report["pre_execution_script_guard"]["valid"] is False
    assert attempt.hygiene_report["pre_execution_script_guard"]["issues"][0]["code"] == "empty_solution_script"


def test_processing_task_provider_exception_transcript_includes_runtime_budget(
    tmp_path: Path,
    monkeypatch,
) -> None:
    raw = tmp_path / "input.csv"
    raw.write_text("id,value\n1,2\n", encoding="utf-8")
    task = SimpleNamespace(
        task_id="T997",
        task_objective="Write gt.csv with the input rows.",
        input_paths=[raw],
        output_dir=tmp_path / "run",
        score_rule="",
        data_profiling={},
        workbook_task_contract={},
    )

    async def fake_orchestrator(**kwargs):
        raise RuntimeError("provider query timed out after 180 seconds")

    monkeypatch.setattr(
        "processing_sdk_cc.internal.runtime.standalone_runner.run_processing_orchestrator",
        fake_orchestrator,
    )
    monkeypatch.setenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "180")
    monkeypatch.setenv("DF_PROCESSING_SDK_PROVIDER_RETRIES", "0")
    monkeypatch.setenv("DF_PROCESSING_SDK_MAX_TURNS", "4")
    monkeypatch.setenv("DF_API_KEY", "should-not-appear")
    config = ProcessingClaudeSDKConfig(
        model_name="claude-opus-4-6",
        base_url="http://123.129.219.111:3000",
        api_key="should-not-appear",
        repair_rounds=0,
        max_turns=1,
        script_replay_enabled=False,
        script_replay_only=False,
    )

    result = asyncio.run(run_processing_task(task=task, config=config))

    transcript = json.loads(Path(result.transcript_path).read_text(encoding="utf-8"))
    event = next(item for item in transcript["transcript"] if item.get("runtime_budget"))
    budget = event["runtime_budget"]
    assert budget["schema_version"] == "dataflow.sdk_provider_runtime_budget.v1"
    assert budget["provider_timeout_sec"] == 180.0
    assert budget["tracked_env"]["DF_PROCESSING_SDK_MAX_TURNS"] == "4"
    assert "DF_API_KEY" not in budget["tracked_env"]
    assert "should-not-appear" not in json.dumps(transcript, ensure_ascii=False)


def test_processing_task_repairs_successful_script_that_writes_no_output(
    tmp_path: Path,
    monkeypatch,
) -> None:
    raw = tmp_path / "input.csv"
    raw.write_text("id,value\n1,2\n", encoding="utf-8")
    task = SimpleNamespace(
        task_id="T998",
        task_objective="Write gt.csv with the input rows.",
        input_paths=[raw],
        output_dir=tmp_path / "run",
        score_rule="",
        data_profiling={},
        workbook_task_contract={},
    )
    calls: list[dict] = []

    async def fake_orchestrator(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return (
                SDKProcessingPayload(
                    summary="First script runs but forgets to write gt.csv.",
                    final_script=(
                        "import argparse\n"
                        "def main():\n"
                        "    parser = argparse.ArgumentParser()\n"
                        "    parser.add_argument('--input', required=True)\n"
                        "    parser.add_argument('--output_path_dir', required=True)\n"
                        "    parser.parse_args()\n"
                        "    print('done')\n"
                        "if __name__ == '__main__':\n"
                        "    main()\n"
                    ),
                    self_checks=["script intentionally omits output for test"],
                ),
                SDKProcessingArtifacts(transcript=[{"role": "fake", "text": "missing output"}]),
            )
        repair_context = kwargs.get("repair_context") or {}
        assert repair_context["repair_target"]["failure_codes"] == ["missing_output_artifact"]
        assert repair_context["repair_target"]["kind"] == "code_writer_output_failure"
        assert "final_output_write" in repair_context["repair_target"]["repair_scopes"]
        assert repair_context["repair_memory_preview"]["schema_version"] == "dataflow.sdk_repair_memory_preview.v1"
        assert repair_context["previous_payload"]["repair_memory_preview"]["lesson_recall_decision"]["runtime_phase"] == "repair"
        return (
            SDKProcessingPayload(
                summary="Repair only final output write/path.",
                final_script=(
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "import pandas as pd\n"
                    "def main():\n"
                    "    parser = argparse.ArgumentParser()\n"
                    "    parser.add_argument('--input', required=True)\n"
                    "    parser.add_argument('--output_path_dir', required=True)\n"
                    "    args = parser.parse_args()\n"
                    "    out = Path(args.output_path_dir)\n"
                    "    out.mkdir(parents=True, exist_ok=True)\n"
                    "    df = pd.read_csv(Path(args.input) / 'input.csv')\n"
                    "    df.to_csv(out / 'gt.csv', index=False)\n"
                    "if __name__ == '__main__':\n"
                    "    main()\n"
                ),
                self_checks=["writes gt.csv under output_path_dir"],
            ),
            SDKProcessingArtifacts(transcript=[{"role": "fake", "text": "repaired output path"}]),
        )

    monkeypatch.setattr(
        "processing_sdk_cc.internal.runtime.standalone_runner.run_processing_orchestrator",
        fake_orchestrator,
    )
    config = ProcessingClaudeSDKConfig(
        model_name="claude-opus-4-6",
        base_url="",
        api_key="",
        repair_rounds=1,
        max_turns=1,
        script_replay_enabled=False,
        script_replay_only=False,
    )

    result = asyncio.run(run_processing_task(task=task, config=config))

    assert result.success is True
    assert result.selected_attempt == 2
    assert len(calls) == 2
    assert result.attempts[0].finalizer_reports[0]["code"] == "missing_output_artifact"
    preview = result.attempts[0].next_repair_context_preview
    assert preview["schema_version"] == "dataflow.sdk_next_repair_context_preview.v1"
    assert preview["repair_target"]["kind"] == "code_writer_output_failure"
    assert preview["lesson_recall"]["runtime_phase"] == "repair"
    assert "GOLD_SECRET_VALUE" not in json.dumps(preview, ensure_ascii=False)
    assert result.attempts[1].finalizer_reports[0]["status"] == "passed"
