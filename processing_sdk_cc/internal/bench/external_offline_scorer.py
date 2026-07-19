"""Post-finalization scoring for standardized external benchmark tasks."""

from __future__ import annotations

import importlib.util
import inspect
import math
import time
from numbers import Real
from pathlib import Path
from typing import Any

import openpyxl


SHEETRM_METRIC_SCOPE = "artifact validity only"
SCORER_ERROR_STATUS = "infrastructure_or_scorer_error"


def _workbook_candidates(output_files: list[str]) -> list[Path]:
    candidates: list[Path] = []
    seen: set[str] = set()
    for value in output_files:
        path = Path(value)
        if not path.is_file() or path.suffix.casefold() not in {".xlsx", ".xlsm"}:
            continue
        identity = str(path.resolve()).casefold()
        if identity not in seen:
            seen.add(identity)
            candidates.append(path)
    return candidates


def _mark_scorer_error(report: dict[str, Any], error: str | BaseException) -> dict[str, Any]:
    report.update(
        {
            "scored": False,
            "score": None,
            "success": False,
            "evaluation_status": SCORER_ERROR_STATUS,
            "failure_class": "infrastructure-or-scorer-error",
            "error": repr(error) if isinstance(error, BaseException) else str(error),
        }
    )
    return report


def _signature_accepts(signature: inspect.Signature, *args: Any) -> bool:
    try:
        signature.bind(*args)
    except TypeError:
        return False
    return True


def _normalize_validity_result(result: Any) -> tuple[float, bool]:
    if isinstance(result, bool):
        return (1.0 if result else 0.0), result
    if isinstance(result, Real):
        score = float(result)
        if not math.isfinite(score):
            raise ValueError("SheetRM evaluator returned a non-finite score")
        return score, score >= 1.0
    if isinstance(result, dict):
        if "pass" in result:
            success = bool(result["pass"])
            return (1.0 if success else 0.0), success
        if "score" in result:
            score = float(result["score"])
            if not math.isfinite(score):
                raise ValueError("SheetRM evaluator returned a non-finite score")
            return score, bool(result.get("success", score >= 1.0))
        if "success" in result:
            success = bool(result["success"])
            return (1.0 if success else 0.0), success
    raise TypeError(
        "SheetRM evaluator must return a bool, a finite numeric score, or a dict containing pass/score/success"
    )


def _load_evaluate(eval_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(f"sheetrm_eval_{abs(hash(str(eval_path.resolve())))}", eval_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load SheetRM evaluator: {eval_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    evaluate = getattr(module, "evaluate", None)
    if not callable(evaluate):
        raise AttributeError(f"SheetRM evaluator has no callable evaluate(): {eval_path}")
    return evaluate


def _score_sheetrm(task_dir: Path, output_files: list[str]) -> dict[str, Any]:
    started = time.time()
    eval_path = task_dir / "eval.py"
    report: dict[str, Any] = {
        "source": "sheetrm_packaged_artifact_validity_evaluator",
        "provider_mode": "oracle",
        "visible_to_runtime": False,
        "used_for_repair": False,
        "scored": False,
        "metric_scope": SHEETRM_METRIC_SCOPE,
        "score": None,
        "success": False,
        "evaluation_status": SCORER_ERROR_STATUS,
        "failure_class": "infrastructure-or-scorer-error",
        "error": None,
        "eval_path": str(eval_path),
        "output_paths": [str(path) for path in output_files],
    }
    if not eval_path.is_file():
        report = _mark_scorer_error(report, f"missing SheetRM evaluator: {eval_path}")
        report["elapsed_sec"] = time.time() - started
        return report
    if not output_files:
        report.update(
            {
                "scored": True,
                "score": 0.0,
                "evaluation_status": "scored",
                "failure_class": None,
                "error": "missing output artifact",
            }
        )
        report["elapsed_sec"] = time.time() - started
        return report

    try:
        evaluate = _load_evaluate(eval_path)
        signature = inspect.signature(evaluate)
        output_paths = [str(path) for path in output_files]
        one_arg = (output_paths,)
        two_args = (output_paths[0], str(task_dir))
        accepts_one = _signature_accepts(signature, *one_arg)
        accepts_two = _signature_accepts(signature, *two_args)

        if accepts_one and not accepts_two:
            call_style = "evaluate(output_paths)"
            result = evaluate(*one_arg)
        elif accepts_two and not accepts_one:
            if len(output_paths) != 1:
                report.update(
                    {
                        "evaluation_status": "unscored_output_ambiguity",
                        "failure_class": "output_ambiguity",
                        "error": "two-argument SheetRM evaluator requires one unambiguous output path",
                        "output_candidates": [str(path) for path in output_paths],
                        "ambiguity": True,
                    }
                )
                report["elapsed_sec"] = time.time() - started
                return report
            call_style = "evaluate(output_path, task_dir)"
            result = evaluate(*two_args)
        elif accepts_one and accepts_two:
            parameter_names = [
                parameter.name.casefold()
                for parameter in signature.parameters.values()
                if parameter.kind
                in {inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD}
            ]
            if parameter_names and parameter_names[0] in {"output_paths", "outputs", "paths"}:
                call_style = "evaluate(output_paths)"
                result = evaluate(*one_arg)
            elif len(parameter_names) >= 2 and "task" in parameter_names[1] and "dir" in parameter_names[1]:
                if len(output_paths) != 1:
                    report.update(
                        {
                            "evaluation_status": "unscored_output_ambiguity",
                            "failure_class": "output_ambiguity",
                            "error": "two-argument SheetRM evaluator requires one unambiguous output path",
                            "output_candidates": [str(path) for path in output_paths],
                            "ambiguity": True,
                        }
                    )
                    report["elapsed_sec"] = time.time() - started
                    return report
                call_style = "evaluate(output_path, task_dir)"
                result = evaluate(*two_args)
            else:
                raise TypeError(f"ambiguous SheetRM evaluator signature: {signature}")
        else:
            raise TypeError(
                "unsupported SheetRM evaluator signature; expected evaluate(output_paths) "
                "or evaluate(output_path, task_dir)"
            )

        score, success = _normalize_validity_result(result)
        report.update(
            {
                "scored": True,
                "score": score,
                "success": success,
                "evaluation_status": "scored",
                "failure_class": None,
                "error": None,
                "evaluator_call_style": call_style,
                "evaluator_result": result,
            }
        )
    except Exception as exc:
        _mark_scorer_error(report, exc)
    report["elapsed_sec"] = time.time() - started
    return report


def _values_equal(left: Any, right: Any) -> bool:
    if left in {None, ""} and right in {None, ""}:
        return True
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if math.isnan(float(left)) and math.isnan(float(right)):
            return True
        return math.isclose(float(left), float(right), rel_tol=1e-9, abs_tol=1e-9)
    return left == right


def _style_signature(cell: Any) -> tuple[str, ...]:
    return (
        str(cell.font),
        str(cell.fill),
        str(cell.border),
        str(cell.alignment),
        str(cell.number_format),
        str(cell.protection),
    )


def score_finch_workbook(task_dir: Path, output_files: list[str]) -> dict[str, Any]:
    started = time.time()
    candidates = _workbook_candidates(output_files)
    golden = task_dir / "gt.xlsx"
    report: dict[str, Any] = {
        "source": "finch_logical_workbook_exact_scorer",
        "provider_mode": "oracle",
        "visible_to_runtime": False,
        "used_for_repair": False,
        "scored": True,
        "metric_scope": "workbook sheets, cell values/formulas, cell styles, and merged ranges",
        "score": 0.0,
        "success": False,
        "error": None,
    }
    if not candidates:
        report["error"] = "missing output workbook"
        report["elapsed_sec"] = time.time() - started
        return report
    if len(candidates) > 1:
        report.update(
            {
                "scored": False,
                "score": None,
                "evaluation_status": "unscored_output_ambiguity",
                "failure_class": "output_ambiguity",
                "error": f"ambiguous Finch output workbook selection: {len(candidates)} candidates",
                "ambiguity": True,
                "output_candidates": [str(path) for path in candidates],
            }
        )
        report["elapsed_sec"] = time.time() - started
        return report
    output = candidates[0]
    if not golden.is_file():
        report.update(
            {
                "scored": False,
                "metric_scope": "none",
                "score": None,
                "evaluation_status": "unscored_no_deterministic_oracle",
                "failure_class": "missing_oracle",
                "error": "missing Finch gt.xlsx",
            }
        )
        report["elapsed_sec"] = time.time() - started
        return report
    value_mismatches = 0
    style_mismatches = 0
    structure_mismatches = 0
    examples: list[dict[str, Any]] = []
    expected = None
    actual = None
    try:
        expected = openpyxl.load_workbook(golden, data_only=False)
        actual = openpyxl.load_workbook(output, data_only=False)
        if expected.sheetnames != actual.sheetnames:
            structure_mismatches += 1
            examples.append({"kind": "sheet_names", "expected": expected.sheetnames, "actual": actual.sheetnames})
        for sheet_name in expected.sheetnames:
            if sheet_name not in actual.sheetnames:
                continue
            expected_sheet = expected[sheet_name]
            actual_sheet = actual[sheet_name]
            if set(expected_sheet.merged_cells.ranges) != set(actual_sheet.merged_cells.ranges):
                structure_mismatches += 1
                if len(examples) < 20:
                    examples.append({"kind": "merged_ranges", "sheet": sheet_name})
            max_row = max(expected_sheet.max_row, actual_sheet.max_row)
            max_column = max(expected_sheet.max_column, actual_sheet.max_column)
            for row in range(1, max_row + 1):
                for column in range(1, max_column + 1):
                    expected_cell = expected_sheet.cell(row=row, column=column)
                    actual_cell = actual_sheet.cell(row=row, column=column)
                    if not _values_equal(expected_cell.value, actual_cell.value):
                        value_mismatches += 1
                        if len(examples) < 20:
                            examples.append(
                                {
                                    "kind": "value",
                                    "sheet": sheet_name,
                                    "cell": expected_cell.coordinate,
                                    "expected": expected_cell.value,
                                    "actual": actual_cell.value,
                                }
                            )
                    if _style_signature(expected_cell) != _style_signature(actual_cell):
                        style_mismatches += 1
                        if len(examples) < 20:
                            examples.append({"kind": "style", "sheet": sheet_name, "cell": expected_cell.coordinate})
        success = value_mismatches == 0 and style_mismatches == 0 and structure_mismatches == 0
        report.update(
            {
                "score": 1.0 if success else 0.0,
                "success": success,
                "value_mismatch_count": value_mismatches,
                "style_mismatch_count": style_mismatches,
                "structure_mismatch_count": structure_mismatches,
                "mismatch_examples": examples,
                "output_path": str(output),
                "golden_path": str(golden),
                "evaluation_status": "scored",
                "failure_class": None,
            }
        )
    except Exception as exc:
        _mark_scorer_error(report, exc)
    finally:
        if expected is not None:
            expected.close()
        if actual is not None:
            actual.close()
    report["elapsed_sec"] = time.time() - started
    return report


def score_external_task(dataset: str, task_dir: Path, output_files: list[str]) -> dict[str, Any]:
    if dataset == "sheetrm":
        return _score_sheetrm(task_dir, output_files)
    if dataset == "finch":
        return score_finch_workbook(task_dir, output_files)
    return {
        "source": "external_unscored",
        "provider_mode": "oracle",
        "visible_to_runtime": False,
        "used_for_repair": False,
        "scored": False,
        "metric_scope": "none",
        "score": None,
        "success": False,
        "error": "standardized task has no offline oracle or evaluator",
    }
