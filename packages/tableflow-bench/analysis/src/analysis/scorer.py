"""Offline scorers for DABench and T2RBench plus run aggregation."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any


_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?")
_TOKEN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


def normalize_text(value: Any) -> str:
    text = str(value or "").strip().lower().replace("，", ",")
    text = re.sub(r"\s+", " ", text)
    return text.strip(" .。;；:：")


def answer_text(value: Any) -> Any:
    """Unwrap the strict JSON envelope requested by all three agents."""
    if isinstance(value, dict):
        return value.get("answer", value.get("response", value.get("text", value)))
    text = str(value or "").strip()
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            return answer_text(payload)
    except (TypeError, ValueError):
        pass
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            payload = json.loads(text[start : end + 1])
            if isinstance(payload, dict):
                return answer_text(payload)
        except (TypeError, ValueError):
            pass
    return value


def numbers(value: Any) -> list[float]:
    result: list[float] = []
    for match in _NUMBER.findall(str(value or "")):
        try:
            result.append(float(match.replace(",", "")))
        except ValueError:
            continue
    return result


def exact_match(prediction: Any, gold: Any, tolerance: float = 1e-6) -> bool:
    """DABench exact match with numeric formatting tolerance."""
    prediction = answer_text(prediction)
    gold = answer_text(gold)
    pred_num, gold_num = numbers(prediction), numbers(gold)
    if pred_num and gold_num:
        # Structured envelopes are unwrapped above. SDK responses may be
        # prose, in which case the requested answer is emitted first and
        # supporting counts/ranges follow it.
        if len(gold_num) == 1:
            return math.isclose(pred_num[0], gold_num[0], rel_tol=tolerance, abs_tol=tolerance)
        return len(pred_num) >= len(gold_num) and all(math.isclose(a, b, rel_tol=tolerance, abs_tol=tolerance) for a, b in zip(pred_num, gold_num))
    return normalize_text(prediction) == normalize_text(gold)


def _label_value(label: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in label:
            return label[key]
    common = label.get("common_answers")
    if isinstance(common, list):
        # DABench stores answers as ``[[name, value], ...]``. Preserve the
        # released order so multi-value answers can be compared numerically.
        values = [item[-1] for item in common if isinstance(item, (list, tuple)) and item]
        if values:
            return values if len(values) > 1 else values[0]
    return None


def score_dabench(prediction: Any, label: dict[str, Any]) -> dict[str, Any]:
    gold = _label_value(label, "answer", "label", "ground_truth", "target")
    if gold is None and len(label) == 1:
        gold = next(iter(label.values()))
    return {"exact_match": int(exact_match(prediction, gold)), "gold": gold, "predicted": prediction}


def score_t2rbench(prediction: Any, task: dict[str, Any]) -> dict[str, Any]:
    """Apply a reproducible local proxy for T2R's NAC/ICC/GEC metrics.

    The release contains reference keypoints but not the paper's external
    coder-model and BERTScore judge services. NAC is numeric evidence recall,
    ICC is keypoint token recall, and GEC is a documented report-quality proxy
    combining coverage, numerical support, structure, and coherence.
    """
    reference = task.get("reference_key_points", task.get("answer", task.get("output", task.get("label", task.get("target", "")))))
    pred = prediction if isinstance(prediction, dict) else {"text": prediction}
    text = str(answer_text(pred.get("answer", pred.get("text", prediction))) or "")
    gold_text = re.sub(r"(?:Key Point|关键点)\s*\d+\s*[:：]", "", str(reference or ""), flags=re.I)
    pred_nums, gold_nums = numbers(text), numbers(gold_text)
    unmatched = list(pred_nums)
    matched = 0
    for expected in gold_nums:
        for index, actual in enumerate(unmatched):
            if math.isclose(actual, expected, rel_tol=1e-4, abs_tol=1e-6):
                matched += 1
                unmatched.pop(index)
                break
    nac = matched / len(gold_nums) if gold_nums else (1.0 if text.strip() else 0.0)

    points = [part.strip() for part in re.split(r"\n\s*\n|(?=(?:Key Point|关键点)\s*\d+\s*[:：])", gold_text) if part.strip()]
    pred_tokens = set(_TOKEN.findall(text.lower()))
    coverages = []
    for point in points:
        tokens = set(_TOKEN.findall(point.lower()))
        coverages.append(len(tokens & pred_tokens) / len(tokens) if tokens else 0.0)
    icc = sum(coverages) / len(coverages) if coverages else (1.0 if text.strip() else 0.0)

    sentences = [part.strip() for part in re.split(r"[。！？!?\\n]+", text) if part.strip()]
    connectors = sum(text.lower().count(token) for token in ("because", "therefore", "however", "indicating", "因此", "同时", "表明"))
    structure = min(len(sentences) / 5.0, 1.0)
    coherence = min(1.0, 0.5 * structure + 0.5 * min(connectors / 2.0, 1.0))
    style = 0.0 if not text.strip() else (0.7 if "```" in text or text.lstrip().startswith("{") else 1.0)
    gec = (nac + icc + coherence + style) / 4.0
    return {"nac": nac, "icc": icc, "gec": gec, "avg": (nac + icc + gec) / 3.0, "gold": reference, "predicted": prediction}


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    completed = [row for row in rows if not row.get("failure_type")]
    def mean(key: str, source: list[dict[str, Any]] = rows) -> float | None:
        values = [float(row[key]) for row in source if isinstance(row.get(key), (int, float))]
        return sum(values) / len(values) if values else None
    return {
        "tasks": len(rows),
        "completed": len(completed),
        "failed": len(rows) - len(completed),
        "accuracy": mean("exact_match"),
        "nac": mean("nac"),
        "icc": mean("icc"),
        "gec": mean("gec"),
        "avg": mean("avg"),
        "latency_ms_mean": mean("duration_ms", completed),
        "latency_ms_p50": percentile([float(r["duration_ms"]) for r in completed if isinstance(r.get("duration_ms"), (int, float))], 50),
        "latency_ms_p95": percentile([float(r["duration_ms"]) for r in completed if isinstance(r.get("duration_ms"), (int, float))], 95),
        "cost_usd": sum(float(row.get("cost_usd", 0) or 0) for row in rows),
        "gateway_cost_usd": sum(float(row.get("gateway_cost_usd", 0) or 0) for row in rows),
        "cache_read_input_tokens": sum(int(row.get("cache_read_input_tokens", 0) or 0) for row in rows),
        "cache_creation_input_tokens": sum(int(row.get("cache_creation_input_tokens", 0) or 0) for row in rows),
        "input_tokens": sum(int(row.get("input_tokens", 0) or 0) for row in rows),
        "output_tokens": sum(int(row.get("output_tokens", 0) or 0) for row in rows),
        "tokens": sum(int(row.get("input_tokens", 0) or 0) + int(row.get("output_tokens", 0) or 0) for row in rows),
        "failure_types": dict(Counter(row.get("failure_type") for row in rows if row.get("failure_type"))),
    }


def percentile(values: list[float], p: int) -> float | None:
    if not values:
        return None
    values = sorted(values)
    index = (len(values) - 1) * p / 100
    lower, upper = math.floor(index), math.ceil(index)
    if lower == upper:
        return values[lower]
    return values[lower] + (values[upper] - values[lower]) * (index - lower)


def load_results(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
