"""Deterministic artifact-contract scorer for VisEval runs."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from tableflow_bench.analysis.scorer import percentile


ALLOWED_TYPES = {"bar", "horizontal_bar", "line", "area", "scatter", "bubble", "histogram", "box", "pie", "donut", "heatmap", "dashboard"}


def score_artifact(artifact: dict[str, Any] | None, task: dict[str, Any], previews: list[dict[str, Any]]) -> dict[str, Any]:
    artifact = artifact or {}
    spec = artifact.get("spec") if isinstance(artifact.get("spec"), dict) else artifact
    chart_type = str(spec.get("chart_type", "")).lower()
    # The SDK's advanced lane emits an ECharts JSON artifact (no PNG), while
    # the fast lane emits both PNG and JSON. Both are valid VisEval outputs.
    has_json = _exists(artifact.get("spec_path"))
    has_image = _exists(artifact.get("image_path"))
    has_echarts = isinstance(artifact.get("echarts_option"), dict) or isinstance(spec.get("echarts_option"), dict)
    validity = int(has_json and (has_image or has_echarts))
    columns = {str(col.get("name")) for preview in previews for col in (preview.get("columns") or []) if isinstance(col, dict)}
    x, y = spec.get("x"), spec.get("y")
    legality = int(validity and chart_type in ALLOWED_TYPES and (x is None or str(x) in columns) and (y is None or str(y) in columns))
    readability = _readability(artifact, spec, validity)
    return {"validity": validity, "legality": legality, "readability": readability, "vis_eval_score": (validity + legality + readability) / 3.0, "chart_type": chart_type, "x": x, "y": y}


def _exists(value: Any) -> bool:
    try:
        path = Path(str(value))
        return path.is_file() and path.stat().st_size > 0
    except (OSError, TypeError, ValueError):
        return False


def _readability(artifact: dict[str, Any], spec: dict[str, Any], validity: int) -> int:
    if not validity or not str(spec.get("title", "")).strip():
        return 0
    image = artifact.get("image_path")
    if image:
        try:
            from PIL import Image
            with Image.open(image) as handle:
                width, height = handle.size
                if width < 320 or height < 200:
                    return 0
        except Exception:
            return 0
    elif not isinstance(artifact.get("echarts_option", spec.get("echarts_option")), dict):
        return 0
    return 1


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def mean(key: str) -> float:
        values = [float(row[key]) for row in rows if isinstance(row.get(key), (int, float))]
        return sum(values) / len(values) if values else 0.0
    return {
        "tasks": len(rows),
        "completed": sum(int(not row.get("failure_type")) for row in rows),
        "failed": sum(int(bool(row.get("failure_type"))) for row in rows),
        "validity": mean("validity"),
        "legality": mean("legality"),
        "readability": mean("readability"),
        "vis_eval_score": mean("vis_eval_score"),
        "latency_ms_mean": mean("duration_ms"),
        "latency_ms_p50": percentile([float(row["duration_ms"]) for row in rows if isinstance(row.get("duration_ms"), (int, float))], 50),
        "latency_ms_p95": percentile([float(row["duration_ms"]) for row in rows if isinstance(row.get("duration_ms"), (int, float))], 95),
        "cost_usd": sum(float(row.get("cost_usd", 0) or 0) for row in rows),
        "input_tokens": sum(int(row.get("input_tokens", 0) or 0) for row in rows),
        "output_tokens": sum(int(row.get("output_tokens", 0) or 0) for row in rows),
        "tokens": sum(int(row.get("input_tokens", 0) or 0) + int(row.get("output_tokens", 0) or 0) for row in rows),
        "failure_types": dict(Counter(row.get("failure_type") for row in rows if row.get("failure_type"))),
    }


def load_results(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
