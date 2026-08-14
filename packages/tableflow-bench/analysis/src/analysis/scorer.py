"""Offline scorers for DABench and T2RBench plus run aggregation."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any


_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?")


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
        return len(pred_num) == len(gold_num) and all(math.isclose(a, b, rel_tol=tolerance, abs_tol=tolerance) for a, b in zip(pred_num, gold_num))
    return normalize_text(prediction) == normalize_text(gold)


def _label_value(label: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in label:
            return label[key]
    return None


def score_dabench(prediction: Any, label: dict[str, Any]) -> dict[str, Any]:
    gold = _label_value(label, "answer", "label", "ground_truth", "target")
    if gold is None and len(label) == 1:
        gold = next(iter(label.values()))
    return {"exact_match": int(exact_match(prediction, gold)), "gold": gold, "predicted": prediction}


def score_t2rbench(prediction: Any, task: dict[str, Any]) -> dict[str, Any]:
    """Score the official NAC/ICC/GEC contract when reference fields exist.

    The released task files use slightly different names across revisions;
    this scorer accepts all known aliases and leaves unavailable components as
    null rather than silently treating them as correct.
    """
    reference = task.get("answer", task.get("output", task.get("label", task.get("target"))))
    pred = prediction if isinstance(prediction, dict) else {"text": prediction}
    text = str(pred.get("text", pred.get("answer", prediction)) or "")
    gold_text = str(reference or "")
    pred_nums, gold_nums = numbers(text), numbers(gold_text)
    nac = int(bool(text.strip()))
    if gold_nums:
        nac = int(bool(pred_nums) and len(pred_nums) == len(gold_nums) and all(math.isclose(a, b, rel_tol=1e-4, abs_tol=1e-6) for a, b in zip(pred_nums, gold_nums)))
    pred_code = normalize_text(pred.get("code", pred.get("formula", "")))
    gold_code = normalize_text(task.get("gold_code", task.get("formula", "")))
    icc = None if not gold_code else int(pred_code == gold_code)
    pred_explain = normalize_text(pred.get("explanation", pred.get("reasoning", text)))
    gold_explain = normalize_text(task.get("gold_explanation", task.get("explanation", "")))
    gec = None if not gold_explain else int(bool(pred_explain) and (pred_explain == gold_explain or all(token in pred_explain for token in gold_explain.split()[:5])))
    values = [float(v) for v in (nac, icc, gec) if v is not None]
    return {"nac": nac, "icc": icc, "gec": gec, "avg": sum(values) / len(values) if values else 0.0, "gold": reference, "predicted": prediction}


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    completed = [row for row in rows if not row.get("failure_type")]
    def mean(key: str) -> float | None:
        values = [float(row[key]) for row in completed if isinstance(row.get(key), (int, float))]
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
        "latency_ms_mean": mean("duration_ms"),
        "latency_ms_p50": percentile([float(r["duration_ms"]) for r in completed if isinstance(r.get("duration_ms"), (int, float))], 50),
        "latency_ms_p95": percentile([float(r["duration_ms"]) for r in completed if isinstance(r.get("duration_ms"), (int, float))], 95),
        "cost_usd": sum(float(row.get("cost_usd", 0) or 0) for row in rows),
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
