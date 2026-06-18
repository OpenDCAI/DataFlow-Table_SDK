from __future__ import annotations

import importlib.util
import time
from pathlib import Path
from typing import Any

from tableflows.contracts import WorkflowState


class OfflineBenchmarkScorer:
    """Runs benchmark evaluators after runtime finalization.

    The returned report is intentionally marked as oracle/offline evidence and is
    never converted into repair hints.
    """

    def __init__(self, eval_path: str | Path | None = None, *, enabled: bool = True) -> None:
        self.eval_path = Path(eval_path) if eval_path else None
        self.enabled = enabled

    def score(self, output_paths: list[str | Path], *, finalized: bool) -> dict[str, Any]:
        if not finalized:
            raise ValueError("OfflineBenchmarkScorer may only run after finalization")
        report: dict[str, Any] = {
            "source": "offline_benchmark_scorer",
            "provider_mode": "oracle",
            "visible_to_runtime": False,
            "used_for_repair": False,
            "score": 0.0,
            "success": False,
            "error": None,
        }
        if not self.enabled:
            report.update({"skipped": True, "skip_reason": "disabled"})
            return report
        if not self.eval_path:
            report.update({"skipped": True, "skip_reason": "missing_eval_path"})
            return report
        if not output_paths or not Path(output_paths[0]).is_file():
            report.update({"error": "missing output artifact"})
            return report
        if not self.eval_path.is_file():
            report.update({"error": f"missing evaluator: {self.eval_path}"})
            return report

        started = time.time()
        spec = importlib.util.spec_from_file_location(f"offline_eval_{abs(hash(str(self.eval_path)))}", self.eval_path)
        if spec is None or spec.loader is None:
            report.update({"error": f"cannot load evaluator: {self.eval_path}"})
            return report
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
            score = float(module.evaluate([str(path) for path in output_paths]))
            report.update(
                {
                    "score": score,
                    "success": score >= 1.0,
                    "elapsed_sec": time.time() - started,
                    "eval_path": str(self.eval_path),
                    "output_paths": [str(path) for path in output_paths],
                }
            )
            return report
        except Exception as exc:
            report.update({"error": repr(exc), "elapsed_sec": time.time() - started})
            return report

    def score_state(self, state: WorkflowState) -> dict[str, Any]:
        if not state.finalized:
            raise ValueError("OfflineBenchmarkScorer may only run after WorkflowState.finalized=True")
        report = self.score(state.artifact_paths(), finalized=True)
        state.benchmark_report = report
        return report

