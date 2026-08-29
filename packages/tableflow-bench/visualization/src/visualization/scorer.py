"""Deterministic artifact-contract scorer for VisEval runs."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from tableflow_bench.analysis.scorer import percentile


ALLOWED_TYPES = {"bar", "horizontal_bar", "line", "area", "scatter", "bubble", "histogram", "box", "pie", "donut", "heatmap", "dashboard"}


def _canonical_chart_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    for prefix in ("grouping ", "stacked "):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return {"horizontal_bar": "bar", "area": "line", "donut": "pie"}.get(text, text)


def _canonical_field(value: Any) -> str:
    text = str(value or "").strip().lower().replace("`", "")
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"\b[a-z_]\w*\.", "", text)
    return text


def _semantic_scores(artifact: dict[str, Any], task: dict[str, Any]) -> dict[str, int | float]:
    spec = artifact.get("spec") if isinstance(artifact.get("spec"), dict) else artifact
    expected = task.get("vis_obj") if isinstance(task.get("vis_obj"), dict) else {}
    expected_type = _canonical_chart_type(task.get("chart"))
    actual_type = _canonical_chart_type(spec.get("chart_type"))
    type_match = int(bool(expected_type) and actual_type == expected_type)
    x_match = int(_canonical_field(spec.get("x")) == _canonical_field(expected.get("x_name")))
    actual_y = _canonical_field(spec.get("y"))
    expected_y = _canonical_field(expected.get("y_name"))
    # Count is a derived measure and is intentionally allowed to be omitted
    # from the physical result schema by the renderer.
    y_match = int(actual_y == expected_y or (not actual_y and expected_y.startswith("count(")))
    return {
        "chart_type_match": type_match,
        "x_match": x_match,
        "y_match": y_match,
        "semantic_score": (type_match + x_match + y_match) / 3.0 if expected else 0.0,
    }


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
    return {
        "validity": validity,
        "legality": legality,
        "readability": readability,
        "vis_eval_score": (validity + legality + readability) / 3.0,
        "chart_type": chart_type,
        "x": x,
        "y": y,
        **_semantic_scores(artifact, task),
    }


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
        "semantic_score": mean("semantic_score"),
        "chart_type_accuracy": mean("chart_type_match"),
        "x_accuracy": mean("x_match"),
        "y_accuracy": mean("y_match"),
        "latency_ms_mean": mean("duration_ms"),
        "latency_ms_p50": percentile([float(row["duration_ms"]) for row in rows if isinstance(row.get("duration_ms"), (int, float))], 50),
        "latency_ms_p95": percentile([float(row["duration_ms"]) for row in rows if isinstance(row.get("duration_ms"), (int, float))], 95),
        "cost_usd": sum(float(row.get("cost_usd", 0) or 0) for row in rows),
        "gateway_cost_usd": sum(float(row.get("gateway_cost_usd", 0) or 0) for row in rows),
        "input_tokens": sum(int(row.get("input_tokens", 0) or 0) for row in rows),
        "output_tokens": sum(int(row.get("output_tokens", 0) or 0) for row in rows),
        "cache_read_input_tokens": sum(int(row.get("cache_read_input_tokens", 0) or 0) for row in rows),
        "cache_creation_input_tokens": sum(int(row.get("cache_creation_input_tokens", 0) or 0) for row in rows),
        "tokens": sum(int(row.get("input_tokens", 0) or 0) + int(row.get("output_tokens", 0) or 0) for row in rows),
        "failure_types": dict(Counter(row.get("failure_type") for row in rows if row.get("failure_type"))),
    }


def load_results(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
