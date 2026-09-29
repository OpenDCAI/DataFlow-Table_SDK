from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import yaml
from openpyxl import Workbook, load_workbook

from tableflow_bench.processing.contracts import (
    AdapterOutcome,
    AdapterRequest,
    UsageMetrics,
    sdk_variant_contract,
)
from tableflow_bench.processing.sheetcopilot_dataset import (
    adapter_task_case,
    inspect_sheetcopilot_dataset,
    load_sheetcopilot_cases,
    render_sheetcopilot_cli_prompt,
    render_sheetcopilot_objective,
    select_sheetcopilot_cases,
    stage_sheetcopilot_workspace,
)
from tableflow_bench.processing.sheetcopilot_compat import (
    SHEETCOPILOT_OBJECT_GUIDANCE,
    augment_sheetcopilot_objective,
)
from tableflow_bench.processing.sheetcopilot_runner import (
    SheetCopilotRunError,
    initialize_sheetcopilot_condition,
    plan_sheetcopilot_condition,
    read_sheetcopilot_records,
    run_sheetcopilot_condition,
    sheetcopilot_condition_root,
)
from tableflow_bench.processing.sheetcopilot_reuse import (
    import_frozen_sheetcopilot_attempts,
)
from tableflow_bench.processing.sheetcopilot_scoring import (
    SheetCopilotCoverageError,
    build_sheetcopilot_comparison,
    render_sheetcopilot_comparison,
    score_sheetcopilot_condition,
)


def _make_dataset(root: Path) -> Path:
    dataset = root / "dataset"
    source_dir = dataset / "task_sheets"
    source_dir.mkdir(parents=True)
    source = Workbook()
    source.active["A1"] = "source"
    source.save(source_dir / "Book.xlsx")

    tasks = Workbook()
    sheet = tasks.active
    sheet.append(
        [
            "Sheet Name",
            "No.",
            "Context",
            "Instructions",
            "Categories",
            "Atomic actions",
            "Order",
        ]
    )
    sheet.append(
        ["Book", 1, "Alpha context", "Alpha task", "Entry and manipulation", "SECRET_ACTION", 1]
    )
    sheet.append(
        [
            "Book",
            2,
            "Beta context",
            "Beta task",
            "Formatting, Pivot Table",
            "SECRET_ACTION",
            2,
        ]
    )
    sheet.append(["Book", 3, "Chart context", "Chart task", "Charts", "SECRET_ACTION", 3])
    tasks.save(dataset / "dataset.xlsx")

    for version in ("task_sheet_answers", "task_sheet_answers_v2"):
        for number in (1, 2, 3):
            folder = dataset / version / "Book" / f"{number}_Book"
            folder.mkdir(parents=True)
            gt = Workbook()
            gt.active["A1"] = f"gt-{number}"
            gt.save(folder / f"{number}_Book_gt1.xlsx")
            (folder / f"{number}_Book_gt1_check.yaml").write_text(
                yaml.safe_dump({"check_board": {}}),
                encoding="utf-8",
            )
    return dataset


def test_partial_scoring_reuses_checkpoints_and_keeps_strict_default(tmp_path):
    dataset = _make_dataset(tmp_path)
    cases = select_sheetcopilot_cases(load_sheetcopilot_cases(dataset), scope="processing")
    run_root = tmp_path / "pilot"
    adapter = _PatternAdapter()
    kwargs = dict(backend="our", model="deepseek-v4-flash", base_url="https://gateway.example/v1",
                  api_key="secret", run_root=run_root, scope="processing", repeats=1,
                  workers=1, timeout_sec=60, model_call_limit=50,
                  max_api_failures_per_repeat=2, sdk_variant="original", adapter=adapter)
    run_sheetcopilot_condition(cases, max_new_valid_repeats=1, **kwargs)
    condition = sheetcopilot_condition_root(run_root, 'our', 'deepseek-v4-flash')
    timings = [json.loads(p.read_text()) for p in condition.glob('work/*/repeat_*/infra_*/delivery.json')]
    assert timings and all(t['wall_seconds'] >= 0 for t in timings)
    assert all(t['includes_official_scoring'] is False for t in timings)
    assert any(t['delivered'] for t in timings)
    before = {str(p): p.read_bytes() for p in condition.glob('work/*/repeat_*/infra_*/delivery.json')}
    comparator = _AlwaysPassComparator()
    score_kwargs = dict(data_root=dataset, official_repo=tmp_path, run_root=run_root,
                        backend="our", model="deepseek-v4-flash", comparator=comparator)
    with unittest.TestCase().assertRaises(SheetCopilotCoverageError):
        score_sheetcopilot_condition(**score_kwargs)
    first = score_sheetcopilot_condition(allow_partial=True, **score_kwargs)
    assert first["interim"] and first["scored_task_count"] == 1
    assert first["planned_task_count"] == 2
    call_count = comparator.calls
    score_sheetcopilot_condition(allow_partial=True, **score_kwargs)
    assert comparator.calls == call_count
    run_sheetcopilot_condition(cases, **kwargs)
    assert all(Path(p).read_bytes() == content for p, content in before.items())
    final = score_sheetcopilot_condition(**score_kwargs)
    assert not final["interim"] and final["scored_task_count"] == 2


def _repeat_from_request(request: AdapterRequest) -> int:
    for part in request.log_dir.parts:
        if part.startswith("repeat_"):
            return int(part.split("_", 1)[1])
    raise AssertionError(f"No repeat component in {request.log_dir}")


class _PatternAdapter:
    name = "our"

    def __init__(self) -> None:
        self.calls: list[AdapterRequest] = []
        self.counts: Counter[tuple[str, int]] = Counter()

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        self.calls.append(request)
        repeat = _repeat_from_request(request)
        key = (request.case.instruction, repeat)
        self.counts[key] += 1
        usage = UsageMetrics(
            input_tokens=10,
            output_tokens=2,
            reported_cost_usd=0.01,
        )
        if key == ("Alpha task", 1) and self.counts[key] == 1:
            return AdapterOutcome(
                status="infra_failure",
                duration_sec=0.1,
                usage=usage,
                retryable=True,
                error="429 rate limit",
            )
        should_complete = repeat == 2 or key == ("Alpha task", 1)
        if not should_complete:
            return AdapterOutcome(
                status="agent_failure",
                duration_sec=0.2,
                usage=usage,
                retryable=False,
                error="Agent produced no readable workbook",
                metadata={"model_call_count": 1},
            )
        workbook = load_workbook(request.workspace.input_path)
        workbook.active["A1"] = f"done-{request.case.instruction}-r{repeat}"
        workbook.save(request.workspace.output_path)
        workbook.close()
        return AdapterOutcome(
            status="completed",
            duration_sec=0.3,
            output_path=str(request.workspace.output_path),
            usage=usage,
            metadata={"model_call_count": 1},
        )


class _AlwaysInfraAdapter:
    name = "our"

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        return AdapterOutcome(
            status="infra_failure",
            duration_sec=0.1,
            usage=UsageMetrics(input_tokens=1),
            retryable=True,
            error="503 service unavailable",
        )


class _TaskLocalDiagnosisThenSuccessAdapter:
    name = "our"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        self.calls.append(request.case.instruction)
        if len(self.calls) == 1:
            return AdapterOutcome(
                status="infra_failure",
                duration_sec=0.1,
                usage=UsageMetrics(input_tokens=1),
                retryable=False,
                error="task-local diagnosis",
                metadata={"operational_status": "awaiting_diagnosis"},
            )
        workbook = load_workbook(request.workspace.input_path)
        workbook.active["A1"] = "completed after independent task failure"
        workbook.save(request.workspace.output_path)
        workbook.close()
        return AdapterOutcome(
            status="completed",
            duration_sec=0.1,
            output_path=str(request.workspace.output_path),
            usage=UsageMetrics(input_tokens=1),
            metadata={"model_call_count": 1},
        )


class _ExplodingAdapter:
    name = "our"

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        raise AssertionError("A completed condition must not call the adapter on resume")


class _AlwaysPassComparator:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, gt: Path, result: Path, check_board: dict) -> tuple[dict, bool]:
        self.calls += 1
        return {"compared": [gt.name, result.name]}, True


class _CandidateShapeThenPassComparator:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, gt: Path, result: Path, check_board: dict) -> tuple[dict, bool]:
        self.calls += 1
        if self.calls == 1:
            raise AttributeError("valid built-in rule has no Formula1")
        return {"compared": [gt.name, result.name]}, True


class _AlwaysCandidateShapeErrorComparator:
    def __call__(self, gt: Path, result: Path, check_board: dict):
        raise AttributeError("valid built-in rule has no Formula1")


class SheetCopilotDatasetTests(unittest.TestCase):
    def test_compat_object_guidance_is_opt_in_and_idempotent(self) -> None:
        objective = "Create a pivot from the sales table."
        guided = augment_sheetcopilot_objective(objective)
        self.assertIn(objective, guided)
        self.assertIn("w.pivot", guided)
        self.assertEqual(augment_sheetcopilot_objective(guided), guided)
        self.assertNotIn("SECRET_ACTION", guided)
        self.assertGreater(len(SHEETCOPILOT_OBJECT_GUIDANCE), 0)

    def test_production_uses_evidence_first_defaults_not_optimized_v2(self) -> None:
        _, original = sdk_variant_contract("our", "original")
        _, v1 = sdk_variant_contract("our", "optimized-v1")
        _, v2 = sdk_variant_contract("our", "optimized-v2")
        _, production = sdk_variant_contract("our", "production")
        _, snapshot = sdk_variant_contract("our", "snapshot")

        self.assertEqual(set(original.values()), {"0"})
        self.assertEqual(v1["DF_PROCESSING_SDK_WORKBOOK_GUARD_V2"], "1")
        self.assertEqual(v1["DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1"], "0")
        self.assertEqual(v2["DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1"], "1")
        self.assertEqual(v2["DF_PROCESSING_SDK_MAX_REPEATED_SEMANTIC_BLOCKERS"], "1")
        self.assertEqual(production["DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1"], "0")
        self.assertEqual(
            production["DF_PROCESSING_SDK_MAX_REPEATED_SEMANTIC_BLOCKERS"],
            "0",
        )
        self.assertEqual(
            production["DF_PROCESSING_SDK_LEGACY_SHADOW_DIAGNOSTICS"],
            "0",
        )
        self.assertEqual(production["DF_PROCESSING_SDK_INCREMENTAL_EXECUTION"], "off")
        self.assertEqual(production["DF_PROCESSING_SDK_BEST_OF_N"], "1")
        self.assertEqual(snapshot, {})

    def test_snapshot_source_is_validated_and_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            source_root = root / "frozen" / "src"
            processing = source_root / "tableflow" / "processing"
            processing.mkdir(parents=True)
            (processing / "__init__.py").write_text("# frozen\n", encoding="utf-8")
            manifest = initialize_sheetcopilot_condition(
                [load_sheetcopilot_cases(dataset)[0]],
                backend="our",
                model="claude-sonnet-5",
                base_url="https://gateway.example/v1",
                run_root=root / "runs" / "snapshot",
                scope="all",
                repeats=1,
                sdk_variant="snapshot",
                sdk_source_root=source_root,
            )
            self.assertEqual(manifest["sdk_variant"], "snapshot")
            self.assertEqual(manifest["sdk_source_root"], str(source_root.resolve()))
            self.assertEqual(
                manifest["sdk_runtime_env"]["TABLEFLOW_PROCESSING_SDK_SOURCE_ROOT"],
                str(source_root.resolve()),
            )
            self.assertTrue(manifest["sdk_source_digest"])
            with self.assertRaises(SheetCopilotRunError):
                initialize_sheetcopilot_condition(
                    [load_sheetcopilot_cases(dataset)[0]],
                    backend="our",
                    model="claude-sonnet-5",
                    base_url="https://gateway.example/v1",
                    run_root=root / "runs" / "invalid",
                    scope="all",
                    repeats=1,
                    sdk_variant="original",
                    sdk_source_root=source_root,
                )

    def test_scope_prompt_and_generation_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            dataset = _make_dataset(Path(temporary))
            cases = load_sheetcopilot_cases(dataset.parent)
            self.assertEqual(len(cases), 3)
            self.assertEqual(len(select_sheetcopilot_cases(cases, scope="processing")), 2)
            self.assertEqual(len(select_sheetcopilot_cases(cases, scope="core")), 1)
            self.assertEqual(len(select_sheetcopilot_cases(cases, scope="pivot")), 1)
            self.assertEqual(len(select_sheetcopilot_cases(cases, scope="all")), 3)
            report = inspect_sheetcopilot_dataset(dataset)
            self.assertEqual(report["scopes"]["processing"], 2)

            case = cases[0]
            objective = render_sheetcopilot_objective(case)
            prompt = render_sheetcopilot_cli_prompt(case)
            self.assertIn("Alpha context", objective)
            self.assertIn("input/input.xlsx", prompt)
            self.assertNotIn("input/input.xlsx", objective)
            self.assertNotIn("SECRET_ACTION", prompt)
            public_case = adapter_task_case(case)
            self.assertEqual(set(public_case.__dict__), {"instruction", "opaque_id"})

            workspace = stage_sheetcopilot_workspace(case, Path(temporary) / "workspace")
            files = {
                path.relative_to(workspace.root).as_posix()
                for path in workspace.root.rglob("*")
                if path.is_file()
            }
            self.assertEqual(files, {"input/input.xlsx"})


class SheetCopilotRunnerScoringTests(unittest.TestCase):
    def test_comparison_renderer_reports_the_actual_repeat_count(self) -> None:
        rendered = render_sheetcopilot_comparison(
            {
                "ground_truth_version": "v1",
                "generation_identity": {"repeats": 1},
                "rows": [
                    {
                        "backend": "our",
                        "model": "claude-sonnet-5",
                        "Exec@1": {"mean": 1.0, "max_min_gap": 0.0},
                        "Pass@1": {"mean": 0.5, "max_min_gap": 0.0},
                        "mean_valid_repeat_latency_sec": 2.0,
                        "reported_cost_usd": 99.0,
                        "estimated_cost_usd": 1.25,
                    }
                ],
            }
        )
        self.assertIn("summarizes one valid repeat per task", rendered)
        self.assertNotIn("three valid repeats", rendered)
        self.assertIn("Estimated cost (USD)", rendered)
        self.assertIn("1.2500", rendered)
        self.assertNotIn("99.0000", rendered)

    def test_cli_backend_original_variant_is_resolved_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            case = load_sheetcopilot_cases(dataset)[1]
            with patch(
                "tableflow_bench.processing.sheetcopilot_runner."
                "sheetcopilot_backend_cli_version",
                return_value={"ok": True, "version": "0.149.0", "raw": "test"},
            ):
                summary = run_sheetcopilot_condition(
                    [case],
                    backend="codex",
                    model="deepseek-v4-flash",
                    base_url="https://gateway.example/v1",
                    api_key="secret",
                    run_root=root / "runs" / "cli-backend",
                    scope="all",
                    repeats=1,
                    workers=1,
                    timeout_sec=60,
                    model_call_limit=50,
                    max_api_failures_per_repeat=1,
                    adapter=_PatternAdapter(),
                )
            self.assertEqual(summary["sdk_variant"], "not_applicable")
            self.assertEqual(summary["valid_repeat_count"], 1)

    def test_condition_root_uses_CC_and_keeps_legacy_runs_readable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run_root = Path(temporary)
            expected = run_root.resolve() / "CC" / "claude-sonnet-5"
            self.assertEqual(
                sheetcopilot_condition_root(
                    run_root,
                    "claude_code",
                    "claude-sonnet-5",
                ),
                expected,
            )
            legacy = run_root / "claude_code" / "claude-sonnet-5"
            legacy.mkdir(parents=True)
            self.assertEqual(
                sheetcopilot_condition_root(
                    run_root,
                    "claude_code",
                    "claude-sonnet-5",
                ),
                legacy.resolve(),
            )

    def test_frozen_repeat_one_import_is_verified_idempotent_and_resumable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            cases = load_sheetcopilot_cases(dataset)
            source_cases = cases[:2]
            source_root = root / "runs" / "source"
            run_sheetcopilot_condition(
                source_cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=source_root,
                scope="all",
                repeats=3,
                through_repeat=1,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=2,
                adapter=_PatternAdapter(),
            )
            source_condition = sheetcopilot_condition_root(
                source_root,
                "our",
                "deepseek-v4-flash",
            )
            target_root = root / "runs" / "target"
            initialize_sheetcopilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                run_root=target_root,
                scope="all",
                repeats=1,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=1,
            )
            target_condition = sheetcopilot_condition_root(
                target_root,
                "our",
                "deepseek-v4-flash",
            )
            report = import_frozen_sheetcopilot_attempts(
                cases,
                source_condition_roots=[source_condition],
                target_condition_root=target_condition,
            )
            self.assertEqual(report["imported_task_count"], 2)
            self.assertEqual(report["total_reused_task_count"], 2)
            records = read_sheetcopilot_records(target_condition)
            self.assertEqual(sum(bool(row.get("valid_repeat")) for row in records), 2)
            self.assertTrue(
                all(
                    (row.get("metadata") or {}).get("imported_from")
                    for row in records
                )
            )
            plan = plan_sheetcopilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                run_root=target_root,
                repeats=1,
            )
            self.assertEqual(plan["completed_valid_repeats"], 2)
            self.assertEqual(plan["pending_valid_repeats"], 1)

            repeated = import_frozen_sheetcopilot_attempts(
                cases,
                source_condition_roots=[source_condition],
                target_condition_root=target_condition,
            )
            self.assertEqual(repeated["imported_task_count"], 0)
            self.assertEqual(repeated["already_present_task_count"], 2)

    def test_frozen_import_can_select_tasks_from_a_larger_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            cases = load_sheetcopilot_cases(dataset)
            source_root = root / "runs" / "source-large"
            run_sheetcopilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=source_root,
                scope="all",
                repeats=1,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=2,
                adapter=_PatternAdapter(),
            )
            target_cases = cases[:2]
            target_root = root / "runs" / "target-small"
            initialize_sheetcopilot_condition(
                target_cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                run_root=target_root,
                scope="all",
                repeats=1,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=1,
            )
            report = import_frozen_sheetcopilot_attempts(
                target_cases,
                source_condition_roots=[
                    sheetcopilot_condition_root(
                        source_root,
                        "our",
                        "deepseek-v4-flash",
                    )
                ],
                target_condition_root=sheetcopilot_condition_root(
                    target_root,
                    "our",
                    "deepseek-v4-flash",
                ),
                source_case_catalog=cases,
            )
            self.assertEqual(report["imported_task_count"], 2)
            self.assertEqual(
                len(
                    read_sheetcopilot_records(
                        sheetcopilot_condition_root(
                            target_root,
                            "our",
                            "deepseek-v4-flash",
                        )
                    )
                ),
                3,
            )

    def test_candidate_shape_error_does_not_abort_later_ground_truth(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            case = load_sheetcopilot_cases(dataset)[0]
            answers = dataset / "task_sheet_answers" / "Book" / "1_Book"
            shutil.copy2(
                answers / "1_Book_gt1.xlsx",
                answers / "1_Book_gt2.xlsx",
            )
            shutil.copy2(
                answers / "1_Book_gt1_check.yaml",
                answers / "1_Book_gt2_check.yaml",
            )
            run_root = root / "runs" / "candidate-shape"
            run_sheetcopilot_condition(
                [case],
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=run_root,
                scope="core",
                repeats=3,
                through_repeat=1,
                max_new_valid_repeats=1,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=2,
                adapter=_PatternAdapter(),
            )
            comparator = _CandidateShapeThenPassComparator()
            report = score_sheetcopilot_condition(
                data_root=dataset,
                official_repo=root,
                run_root=run_root,
                backend="our",
                model="deepseek-v4-flash",
                comparator=comparator,
                through_repeat=1,
            )

            self.assertEqual(comparator.calls, 2)
            self.assertEqual(report["per_repeat"][0]["Pass@1"], 1.0)
            condition = sheetcopilot_condition_root(
                run_root,
                "our",
                "deepseek-v4-flash",
            )
            checkpoint = yaml.safe_load(
                (
                    condition
                    / "scores"
                    / "gt-v1"
                    / "1_Book"
                    / "repeat_01.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(
                checkpoint["comparisons"][0]["diagnostic"]["kind"],
                "official_comparator_candidate_shape_error",
            )

    def test_comparator_exception_is_pending_not_zero(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            case = load_sheetcopilot_cases(dataset)[0]
            run_root = root / "runs" / "scoring-pending"
            run_sheetcopilot_condition(
                [case], backend="our", model="deepseek-v4-flash",
                base_url="https://gateway.example/v1", api_key="secret",
                run_root=run_root, scope="core", repeats=1, workers=1,
                timeout_sec=60, model_call_limit=50,
                max_api_failures_per_repeat=2, adapter=_PatternAdapter(),
            )

            report = score_sheetcopilot_condition(
                data_root=dataset, official_repo=root, run_root=run_root,
                backend="our", model="deepseek-v4-flash",
                comparator=_AlwaysCandidateShapeErrorComparator(),
            )

            self.assertTrue(report["interim"])
            self.assertFalse(report["scoring_complete"])
            self.assertEqual(report["scoring_pending_count"], 1)
            self.assertEqual(report["per_repeat"][0]["scored_total"], 0)
            self.assertEqual(report["per_repeat"][0]["scoring_pending_count"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows path preflight")
    def test_long_windows_run_path_is_rejected_before_adapter_call(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            case = load_sheetcopilot_cases(dataset)[0]
            run_root = root / ("long-run-" + "x" * 180)
            with self.assertRaisesRegex(SheetCopilotRunError, "path is too long"):
                run_sheetcopilot_condition(
                    [case],
                    backend="our",
                    model="deepseek-v4-flash",
                    base_url="https://gateway.example/v1",
                    api_key="secret",
                    run_root=run_root,
                    scope="processing",
                    repeats=3,
                    timeout_sec=60,
                    model_call_limit=50,
                    adapter=_ExplodingAdapter(),
                )
            self.assertFalse(run_root.exists())

    def test_one_repeat_pilot_is_balanced_reusable_and_explicitly_original(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            cases = select_sheetcopilot_cases(
                load_sheetcopilot_cases(dataset), scope="processing"
            )
            run_root = root / "runs" / "pilot"
            adapter = _PatternAdapter()
            summary = run_sheetcopilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=run_root,
                scope="processing",
                repeats=3,
                through_repeat=1,
                max_new_valid_repeats=2,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=2,
                sdk_variant="original",
                adapter=adapter,
            )
            self.assertEqual(summary["valid_repeat_count"], 2)
            self.assertEqual(summary["scheduled_through_repeat"], 1)
            self.assertEqual(summary["sdk_variant"], "original")
            self.assertEqual(
                {(request.case.instruction, _repeat_from_request(request)) for request in adapter.calls},
                {("Alpha task", 1), ("Beta task", 1)},
            )
            self.assertTrue(
                all({v for k, v in request.runtime_env.items()
                     if k != "DF_PROCESSING_RUNTIME_TIMING_DIR"} == {"0"}
                    for request in adapter.calls)
            )

            comparator = _AlwaysPassComparator()
            report = score_sheetcopilot_condition(
                data_root=dataset,
                official_repo=root,
                run_root=run_root,
                backend="our",
                model="deepseek-v4-flash",
                comparator=comparator,
                through_repeat=1,
            )
            self.assertTrue(report["interim"])
            self.assertEqual(report["planned_repeats"], 3)
            self.assertEqual(report["repeats"], 1)
            self.assertEqual(report["sdk_variant"], "original")
            self.assertEqual(comparator.calls, 1)
            condition = sheetcopilot_condition_root(
                run_root, "our", "deepseek-v4-flash"
            )
            self.assertTrue(
                (
                    condition
                    / "scores"
                    / "gt-v1"
                    / "interim-through-repeat-01.json"
                ).is_file()
            )

    def test_three_valid_repeats_resume_and_official_metric_aggregation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            cases = select_sheetcopilot_cases(
                load_sheetcopilot_cases(dataset),
                scope="processing",
            )
            run_root = root / "runs" / "test-run"
            adapter = _PatternAdapter()
            summary = run_sheetcopilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=run_root,
                scope="processing",
                repeats=3,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=2,
                adapter=adapter,
            )
            self.assertEqual(summary["valid_repeat_count"], 6)
            self.assertEqual(summary["excluded_api_failure_count"], 1)
            self.assertEqual(summary["valid_status_counts"], {"completed": 3, "agent_failure": 3})
            self.assertIsNone(summary["halt"])

            condition = sheetcopilot_condition_root(
                run_root, "our", "deepseek-v4-flash"
            )
            records = read_sheetcopilot_records(condition)
            self.assertEqual(len(records), 7)
            self.assertEqual(
                [(row["repeat"], row["infra_attempt"]) for row in records[:2]],
                [(1, 1), (1, 2)],
            )
            self.assertTrue(
                (condition / "results" / "1_Book" / "1_Book_1.xlsx").is_file()
            )
            self.assertFalse(
                (condition / "results" / "1_Book" / "1_Book_3.xlsx").exists()
            )
            self.assertTrue(
                all(
                    request.provider_extra_body
                    == {
                        "chat_template_kwargs": {
                            "thinking": True,
                            "reasoning_effort": True,
                        }
                    }
                    for request in adapter.calls
                )
            )
            self.assertTrue(
                all(
                    "input/input.xlsx" not in (request.module_objective or "")
                    for request in adapter.calls
                )
            )
            self.assertTrue(
                all(
                    set(request.case.__dict__) == {"instruction", "opaque_id"}
                    for request in adapter.calls
                )
            )

            resumed = run_sheetcopilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=run_root,
                scope="processing",
                repeats=3,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=2,
                adapter=_ExplodingAdapter(),
            )
            self.assertEqual(resumed["scheduled_valid_repeats"], 0)

            comparator = _AlwaysPassComparator()
            report = score_sheetcopilot_condition(
                data_root=dataset,
                official_repo=root,
                run_root=run_root,
                backend="our",
                model="deepseek-v4-flash",
                gt_version="v1",
                comparator=comparator,
                input_rate_per_million=2.0,
                output_rate_per_million=10.0,
            )
            self.assertEqual(comparator.calls, 3)
            self.assertEqual(
                [row["Pass@1"] for row in report["per_repeat"]],
                [0.5, 1.0, 0.0],
            )
            self.assertEqual(report["aggregate"]["Pass@1"]["mean"], 0.5)
            self.assertEqual(report["aggregate"]["Pass@1"]["max_min_gap"], 1.0)
            self.assertEqual(report["efficiency"]["excluded_api_failure_count"], 1)
            self.assertAlmostEqual(report["cost"]["reported_cost_usd"], 0.07)
            self.assertAlmostEqual(report["cost"]["estimated_cost_usd"], 0.00028)
            self.assertFalse(report["action_metrics"]["comparable"])
            comparison = build_sheetcopilot_comparison(
                run_root=run_root,
                backends=("our",),
                models=("deepseek-v4-flash",),
                gt_version="v1",
            )
            self.assertEqual(comparison["rows"][0]["Pass@1"]["mean"], 0.5)
            self.assertTrue(
                (run_root / "SHEETCOPILOT_COMPARISON_gt-v1.md").is_file()
            )

            incompatible = sheetcopilot_condition_root(
                run_root,
                "codex",
                "deepseek-v4-flash",
            )
            shutil.copytree(
                sheetcopilot_condition_root(
                    run_root,
                    "our",
                    "deepseek-v4-flash",
                ),
                incompatible,
            )
            incompatible_manifest_path = incompatible / "manifest.json"
            incompatible_manifest = json.loads(
                incompatible_manifest_path.read_text(encoding="utf-8")
            )
            incompatible_manifest["backend"] = "codex"
            incompatible_manifest["processing_source_digest"] = "different-source"
            incompatible_manifest_path.write_text(
                json.dumps(incompatible_manifest, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                SheetCopilotCoverageError,
                "processing_source_digest",
            ):
                build_sheetcopilot_comparison(
                    run_root=run_root,
                    backends=("our", "codex"),
                    models=("deepseek-v4-flash",),
                    gt_version="v1",
                )

            cached_comparator = _AlwaysPassComparator()
            score_sheetcopilot_condition(
                data_root=dataset,
                official_repo=root,
                run_root=run_root,
                backend="our",
                model="deepseek-v4-flash",
                gt_version="v1",
                comparator=cached_comparator,
            )
            self.assertEqual(cached_comparator.calls, 0)

    def test_api_failures_do_not_consume_repeat_and_stop_after_retry_cap(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            case = load_sheetcopilot_cases(dataset)[0]
            run_root = root / "runs" / "failed-run"
            summary = run_sheetcopilot_condition(
                [case],
                backend="our",
                model="claude-sonnet-5",
                base_url="https://gateway.example",
                api_key="secret",
                run_root=run_root,
                scope="processing",
                repeats=3,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=2,
                adapter=_AlwaysInfraAdapter(),
            )
            self.assertEqual(summary["valid_repeat_count"], 0)
            self.assertEqual(summary["excluded_api_failure_count"], 2)
            self.assertEqual(summary["halt"]["reason"], "api_failures_exhausted")
            condition = sheetcopilot_condition_root(
                run_root, "our", "claude-sonnet-5"
            )
            records = read_sheetcopilot_records(condition)
            self.assertEqual({row["repeat"] for row in records}, {1})
            self.assertTrue(all(not row["valid_repeat"] for row in records))
            with self.assertRaisesRegex(
                SheetCopilotRunError,
                "Refusing an automatic paid retry",
            ):
                run_sheetcopilot_condition(
                    [case],
                    backend="our",
                    model="claude-sonnet-5",
                    base_url="https://gateway.example",
                    api_key="secret",
                    run_root=run_root,
                    scope="processing",
                    repeats=3,
                    workers=1,
                    timeout_sec=60,
                    model_call_limit=50,
                    max_api_failures_per_repeat=1,
                    adapter=_ExplodingAdapter(),
                )
            plan = plan_sheetcopilot_condition(
                [case],
                backend="our",
                model="claude-sonnet-5",
                run_root=run_root,
                repeats=3,
            )
            self.assertEqual(plan["pending_valid_repeats"], 3)
            self.assertTrue(plan["automatic_paid_retry_blocked"])
            with self.assertRaises(SheetCopilotCoverageError):
                score_sheetcopilot_condition(
                    data_root=dataset,
                    official_repo=root,
                    run_root=run_root,
                    backend="our",
                    model="claude-sonnet-5",
                    comparator=_AlwaysPassComparator(),
                )
            orphan = condition / "work" / "orphan" / "repeat_01" / "infra_99"
            orphan.mkdir(parents=True)
            with self.assertRaisesRegex(SheetCopilotRunError, "interrupted attempt"):
                run_sheetcopilot_condition(
                    [case],
                    backend="our",
                    model="claude-sonnet-5",
                    base_url="https://gateway.example",
                    api_key="secret",
                    run_root=run_root,
                    scope="processing",
                    repeats=3,
                    timeout_sec=60,
                    model_call_limit=50,
                    max_api_failures_per_repeat=2,
                    adapter=_ExplodingAdapter(),
                )

    def test_task_local_diagnosis_does_not_stop_independent_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = _make_dataset(root)
            cases = load_sheetcopilot_cases(dataset)[:2]
            adapter = _TaskLocalDiagnosisThenSuccessAdapter()
            summary = run_sheetcopilot_condition(
                cases,
                backend="our",
                model="claude-sonnet-5",
                base_url="https://gateway.example",
                api_key="secret",
                run_root=root / "runs" / "task-local-diagnosis",
                scope="all",
                repeats=1,
                workers=1,
                timeout_sec=60,
                model_call_limit=50,
                max_api_failures_per_repeat=2,
                adapter=adapter,
            )

            self.assertEqual(len(adapter.calls), 2)
            self.assertIsNone(summary["halt"])
            self.assertEqual(summary["valid_repeat_count"], 1)
            self.assertEqual(summary["pending_valid_repeats"], 1)


if __name__ == "__main__":
    unittest.main()
