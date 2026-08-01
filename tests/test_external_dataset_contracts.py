from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

from openpyxl import Workbook

from processing_sdk_cc.internal.bench.external_offline_scorer import (
    score_external_task,
    score_finch_workbook,
)


RUNNER_SOURCE = (
    Path(__file__).parents[1]
    / "processing_sdk_cc"
    / "internal"
    / "bench"
    / "run_benchmark_smoke.py"
)


def _load_public_contract_functions() -> tuple[Any, Any]:
    tree = ast.parse(RUNNER_SOURCE.read_text(encoding="utf-8"), filename=str(RUNNER_SOURCE))
    selected: list[ast.stmt] = []
    assignment_names = {"PUBLIC_TASK_TEXT_KEYS", "SENSITIVE_META_KEY_RE"}
    function_names = {"load_task_meta", "public_task_payload", "raw_inputs"}
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in assignment_names for target in node.targets
        ):
            selected.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in function_names:
            selected.append(node)
    namespace: dict[str, Any] = {"Any": Any, "Path": Path, "json": json, "re": re}
    contract_module = ast.Module(body=selected, type_ignores=[])
    exec(compile(contract_module, str(RUNNER_SOURCE), "exec"), namespace)
    return namespace["public_task_payload"], namespace["raw_inputs"]


def _write_workbook(path: Path, value: object = "unchanged") -> None:
    workbook = Workbook()
    workbook.active["A1"] = value
    workbook.save(path)


def _write_artifact_validity_evaluator(path: Path, *, signature: str = "output_paths") -> None:
    if signature == "output_paths":
        function = """def evaluate(output_paths: list[str]) -> float:
    output = Path(output_paths[0])
    if not output.is_file():
        return 0.0
    from openpyxl import load_workbook
    load_workbook(output).close()
    return 1.0
"""
    elif signature == "output_path_task_dir":
        function = """def evaluate(output_path: str, task_dir: str) -> dict:
    output = Path(output_path)
    from openpyxl import load_workbook
    load_workbook(output).close()
    return {"pass": Path(task_dir).name == "T001", "reason": "Output is valid Excel"}
"""
    else:
        raise ValueError(signature)
    path.write_text(
        "from pathlib import Path\n\n" + function,
        encoding="utf-8",
    )


def test_runtime_input_contract_excludes_gold_and_evaluator(tmp_path: Path) -> None:
    _, raw_inputs = _load_public_contract_functions()
    task_dir = tmp_path / "T001"
    raw_dir = task_dir / "raw"
    raw_dir.mkdir(parents=True)
    source = raw_dir / "source.xlsx"
    _write_workbook(source)
    _write_workbook(task_dir / "gt.xlsx", "oracle")
    (task_dir / "eval.py").write_text("raise AssertionError('offline only')\n", encoding="utf-8")

    assert raw_inputs(task_dir) == [source]


def test_public_payload_exposes_objective_but_not_reference_text(tmp_path: Path) -> None:
    public_task_payload, _ = _load_public_contract_functions()
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    (task_dir / "task_meta.json").write_text(
        '{"target_en":"update the workbook","reference_text":"gold answer",'
        '"expected_output":"oracle workbook"}',
        encoding="utf-8",
    )

    payload = public_task_payload(task_dir)

    assert payload["task_objective"] == "update the workbook"
    assert "gold answer" not in str(payload)
    assert "oracle workbook" not in str(payload)
    assert "expected_output" in payload["sensitive_fields_redacted"]


def test_sheetrm_one_argument_evaluator_measures_artifact_validity_only(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_artifact_validity_evaluator(task_dir / "eval.py")
    output = tmp_path / "unchanged.xlsx"
    _write_workbook(output, "does not satisfy the task")

    report = score_external_task("sheetrm", task_dir, [str(output)])

    assert report["success"] is True
    assert report["score"] == 1.0
    assert report["metric_scope"].startswith("artifact validity only")
    assert report["evaluator_call_style"] == "evaluate(output_paths)"


def test_sheetrm_two_argument_evaluator_is_supported(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_artifact_validity_evaluator(task_dir / "eval.py", signature="output_path_task_dir")
    output = tmp_path / "result.xlsx"
    _write_workbook(output)

    report = score_external_task("sheetrm", task_dir, [str(output)])

    assert report["scored"] is True
    assert report["success"] is True
    assert report["evaluator_call_style"] == "evaluate(output_path, task_dir)"
    assert report["evaluator_result"]["reason"] == "Output is valid Excel"


def test_sheetrm_two_argument_evaluator_reports_ambiguous_outputs(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_artifact_validity_evaluator(task_dir / "eval.py", signature="output_path_task_dir")
    first = tmp_path / "first.xlsx"
    second = tmp_path / "second.xlsx"
    _write_workbook(first)
    _write_workbook(second)

    report = score_external_task("sheetrm", task_dir, [str(first), str(second)])

    assert report["scored"] is False
    assert report["score"] is None
    assert report["failure_class"] == "output_ambiguity"
    assert report["evaluation_status"] == "unscored_output_ambiguity"
    assert report["ambiguity"] is True
    assert report["output_candidates"] == [str(first), str(second)]


def test_sheetrm_evaluator_exception_is_not_a_model_zero(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    (task_dir / "eval.py").write_text(
        "def evaluate(output_paths):\n    raise TypeError('internal evaluator bug')\n",
        encoding="utf-8",
    )
    output = tmp_path / "result.xlsx"
    _write_workbook(output)

    report = score_external_task("sheetrm", task_dir, [str(output)])

    assert report["scored"] is False
    assert report["score"] is None
    assert report["evaluation_status"] == "infrastructure_or_scorer_error"
    assert report["failure_class"] == "infrastructure-or-scorer-error"
    assert "internal evaluator bug" in report["error"]


def test_sheetrm_invalid_evaluator_result_is_scorer_error(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    (task_dir / "eval.py").write_text(
        "def evaluate(output_paths):\n    return 'valid'\n",
        encoding="utf-8",
    )
    output = tmp_path / "result.xlsx"
    _write_workbook(output)

    report = score_external_task("sheetrm", task_dir, [str(output)])

    assert report["scored"] is False
    assert report["score"] is None
    assert report["failure_class"] == "infrastructure-or-scorer-error"


def test_finch_task_without_workbook_gold_is_unscored(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    output = tmp_path / "result.xlsx"
    _write_workbook(output)

    report = score_finch_workbook(task_dir, [str(output)])

    assert report["scored"] is False
    assert report["metric_scope"] == "none"
    assert report["error"] == "missing Finch gt.xlsx"
