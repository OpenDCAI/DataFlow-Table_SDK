from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tableflow_bench.processing.contracts import AdapterOutcome, AdapterRequest
from tableflow_bench.processing.citbench_dataset import (
    adapter_task_case,
    citbench_public_digest,
    inspect_citbench_release,
    load_citbench_offline_cases,
    stage_citbench_workspace,
)
from tableflow_bench.processing.citbench_pilot import (
    compare_like_citbench_construction,
    score_citbench_pilot_condition,
)
from tableflow_bench.processing.citbench_pilot_runner import (
    run_citbench_pilot_condition,
)


class _CSVAdapter:
    name = "our"

    def __init__(self) -> None:
        self.requests: list[AdapterRequest] = []

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        self.requests.append(request)
        request.workspace.output_path.write_text("a\n2\n", encoding="utf-8")
        return AdapterOutcome(
            status="completed",
            duration_sec=0.1,
            output_path=str(request.workspace.output_path),
        )


def _make_frozen_release(root: Path) -> Path:
    task = root / "output" / "task" / "DI" / "DI-S-E" / "locked-instance"
    src = task / "src"
    src.mkdir(parents=True)
    (task / "task.json").write_text(
        json.dumps({"task": {"target_en": "Use input.csv and output gt.csv."}}),
        encoding="utf-8",
    )
    (task / "ans.py").write_text("SECRET", encoding="utf-8")
    (task / "exec.json").write_text("{}", encoding="utf-8")
    (src / "input.csv").write_text("a\n1\n", encoding="utf-8")
    (src / "gt.csv").write_text("a\n2\n", encoding="utf-8")
    return root


class CITBenchDatasetTests(unittest.TestCase):
    def test_repository_construction_comparison_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gold = root / "gold.csv"
            prediction = root / "prediction.csv"
            gold.write_text("id,value,name\n1,1.25,a\n2,2.5,b\n", encoding="utf-8")
            prediction.write_text(
                "name,value,id\nb,2.5000001,2\na,1.2500001,1\n", encoding="utf-8"
            )
            result = compare_like_citbench_construction(gold, prediction)
            self.assertTrue(result["structure_match"])
            self.assertTrue(result["exact_match"])
            prediction.write_text("id,value,name\n1,1.25,a\n", encoding="utf-8")
            result = compare_like_citbench_construction(gold, prediction)
            self.assertFalse(result["structure_match"])
            self.assertFalse(result["exact_match"])

    def test_pipeline_checkout_is_blocked_before_paid_calls(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "ritbench").mkdir()
            (root / "data").mkdir()
            report = inspect_citbench_release(root)
            self.assertEqual(report["status"], "blocked_missing_frozen_release")
            self.assertFalse(report["paid_calls_started"])
            self.assertFalse(report["official_scoring_ready"])

    def test_frozen_case_stages_only_public_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = _make_frozen_release(root / "release")
            cases = load_citbench_offline_cases(release)
            self.assertEqual(len(cases), 1)
            case = cases[0]
            self.assertEqual(case.uid, "DI/DI-S-E/locked-instance")
            self.assertEqual(citbench_public_digest(cases), citbench_public_digest(cases))
            self.assertEqual(
                set(adapter_task_case(case).__dict__), {"instruction", "opaque_id"}
            )

            workspace = stage_citbench_workspace(case, root / "workspace")
            files = {
                path.relative_to(workspace.root).as_posix()
                for path in workspace.root.rglob("*")
                if path.is_file()
            }
            self.assertEqual(files, {"input/input.csv"})
            self.assertEqual(workspace.output_path.name, "gt.csv")
            self.assertEqual(workspace.generation_inputs, (workspace.input_path,))

            report = inspect_citbench_release(release)
            self.assertEqual(report["status"], "blocked_missing_official_scorer")
            self.assertEqual(report["frozen_offline_tasks"], 1)

    def test_csv_runner_resume_original_sdk_and_score(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = _make_frozen_release(root / "release")
            cases = load_citbench_offline_cases(release)
            run_root = root / "runs" / "pilot"
            adapter = _CSVAdapter()
            summary = run_citbench_pilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=run_root,
                timeout_sec=60,
                model_call_limit=50,
                sdk_variant="original",
                adapter=adapter,
            )
            self.assertEqual(summary["terminal_task_count"], 1)
            self.assertEqual(summary["sdk_variant"], "original")
            self.assertEqual(len(adapter.requests), 1)
            self.assertEqual(set(adapter.requests[0].runtime_env.values()), {"0"})
            self.assertEqual(adapter.requests[0].artifact_kind, "csv")
            self.assertEqual(
                {
                    path.relative_to(adapter.requests[0].workspace.root).as_posix()
                    for path in adapter.requests[0].workspace.root.rglob("*")
                    if path.is_file() and "output" not in path.parts
                },
                {"input/input.csv"},
            )
            resumed = run_citbench_pilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=run_root,
                timeout_sec=60,
                model_call_limit=50,
                sdk_variant="original",
                adapter=adapter,
            )
            self.assertEqual(resumed["scheduled_tasks"], 0)
            self.assertEqual(len(adapter.requests), 1)
            report = score_citbench_pilot_condition(release, run_root / "our" / "deepseek-v4-flash")
            self.assertEqual(report["exact_completion_rate"], 1.0)

    def test_score_uses_frozen_manifest_task_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = _make_frozen_release(root / "release")
            second = release / "output" / "task" / "ZZ" / "ZZ-S-E" / "second-instance"
            (second / "src").mkdir(parents=True)
            (second / "task.json").write_text(
                json.dumps({"task": {"target_en": "Use input.csv and output gt.csv."}}),
                encoding="utf-8",
            )
            (second / "src" / "input.csv").write_text("a\n1\n", encoding="utf-8")
            (second / "src" / "gt.csv").write_text("a\n2\n", encoding="utf-8")
            cases = list(reversed(load_citbench_offline_cases(release)))
            run_root = root / "runs" / "pilot"
            run_citbench_pilot_condition(
                cases,
                backend="our",
                model="deepseek-v4-flash",
                base_url="https://gateway.example/v1",
                api_key="secret",
                run_root=run_root,
                timeout_sec=60,
                model_call_limit=50,
                sdk_variant="original",
                adapter=_CSVAdapter(),
            )
            report = score_citbench_pilot_condition(
                release,
                run_root / "our" / "deepseek-v4-flash",
            )
            self.assertEqual([row["task_uid"] for row in report["rows"]], [case.uid for case in cases])
            self.assertEqual(report["exact_completion_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
