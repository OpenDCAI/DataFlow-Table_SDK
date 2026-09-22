"""Offline scorers for DABench and T2RBench plus run aggregation."""

from __future__ import annotations

import ast
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any


_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?")
_TOKEN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")
SCORING_VERSION = "analysis-v3-structured-values"
_SCALAR_NUMBER = re.compile(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?|[-+]?\.\d+(?:[eE][-+]?\d+)?")
_TAG = re.compile(r"@(?P<tag>[A-Za-z_]\w*)\[|(?m:^[ \t]*(?:[-*][ \t]+)?(?:\*\*|`)?(?P<line>[A-Za-z_]\w*)\[)")
_ASSIGNMENT = re.compile(r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*|`)?([A-Za-z_]\w*)(?:\*\*|`)?[ \t]*[:=][ \t]*(.+?)[ \t]*$")
_INVALID_LITERAL = object()


def structured_value(value: Any) -> Any:
    """Symmetric, bounded literal decoding, without guessing values from prose."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text[0] not in "{[\"'" or len(text) > 16384:
        return value
    duplicate = False
    def object_pairs(pairs):
        nonlocal duplicate
        obj = {}
        for key, item in pairs:
            if key in obj:
                duplicate = True
            obj[key] = item
        return obj
    try:
        parsed = json.loads(text, object_pairs_hook=object_pairs)
        if duplicate:
            return _INVALID_LITERAL
        return parsed
    except (ValueError, RecursionError):
        pass
    try:
        tree = ast.parse(text, mode="eval")
        if sum(1 for _ in ast.walk(tree)) > 2000:
            return _INVALID_LITERAL
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                keys = [ast.literal_eval(key) for key in node.keys]
                if len(set(keys)) != len(keys):
                    return _INVALID_LITERAL
        parsed = ast.literal_eval(tree)
        return parsed if isinstance(parsed, (dict, list, str)) else value
    except (ValueError, TypeError, SyntaxError, RecursionError):
        return value


def normalize_text(value: Any) -> str:
    text = str(value if value is not None else "").strip().lower().replace("，", ",")
    text = re.sub(r"\s+", " ", text)
    return text.strip(" .。;；:：")


def answer_text(value: Any) -> Any:
    """Unwrap the strict JSON envelope requested by all three agents."""
    if isinstance(value, dict):
        return value.get("answer", value.get("response", value.get("text", value)))
    text = str(value if value is not None else "").strip()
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
    for match in _NUMBER.findall(str(value if value is not None else "")):
        try:
            result.append(float(match.replace(",", "")))
        except ValueError:
            continue
    return result


def exact_match(prediction: Any, gold: Any, tolerance: float = 1e-6) -> bool:
    """Compare an extracted value, never mine numbers from surrounding prose."""
    prediction, gold = structured_value(prediction), structured_value(gold)
    if prediction is _INVALID_LITERAL or gold is _INVALID_LITERAL:
        return False
    if isinstance(prediction, (list, tuple)) or isinstance(gold, (list, tuple)):
        return (
            isinstance(prediction, (list, tuple)) and isinstance(gold, (list, tuple))
            and len(prediction) == len(gold)
            and all(exact_match(a, b, tolerance) for a, b in zip(prediction, gold))
        )
    if isinstance(prediction, dict) or isinstance(gold, dict):
        return (
            isinstance(prediction, dict) and isinstance(gold, dict)
            and prediction.keys() == gold.keys()
            and all(exact_match(prediction[k], gold[k], tolerance) for k in gold)
        )
    if prediction is None or gold is None:
        return prediction is gold
    pred_text, gold_text = str(prediction).strip(), str(gold).strip()
    if any(v.casefold() in {"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"} for v in (pred_text, gold_text)):
        return False
    if _SCALAR_NUMBER.fullmatch(pred_text) and _SCALAR_NUMBER.fullmatch(gold_text):
        a, b = float(pred_text.replace(",", "")), float(gold_text.replace(",", ""))
        return math.isfinite(a) and math.isfinite(b) and math.isclose(a, b, rel_tol=tolerance, abs_tol=tolerance)
    return normalize_text(prediction) == normalize_text(gold)


def _tag_values(text: str) -> tuple[dict[str, list[Any]], bool]:
    values: dict[str, list[Any]] = {}
    malformed = False
    position = 0
    while match := _TAG.search(text, position):
        start = end = match.end()
        depth, quoted, escaped = 1, None, False
        while end < len(text):
            char = text[end]
            if escaped:
                escaped = False
            elif quoted and char == "\\":
                escaped = True
            elif quoted and char == quoted:
                quoted = None
            elif not quoted and char in {'"', "'"} and (end == start or text[end - 1] in "[{,: \t"):
                quoted = char
            elif not quoted:
                depth += int(char == "[") - int(char == "]")
                if depth == 0:
                    break
            end += 1
        if depth:
            malformed = True
            break
        value: Any = text[start:end].strip()
        if value.startswith(("[", '"')):
            try:
                value = json.loads(value)
            except ValueError:
                malformed = True
        values.setdefault((match.group("tag") or match.group("line")).casefold(), []).append(value)
        position = end + 1
    return values, malformed


def extract_named_answers(prediction: Any) -> tuple[dict[str, list[Any]], str, bool]:
    """Extract tags or a JSON map without seeing gold values or selecting a winner."""
    duplicate_json_key = False

    def object_pairs(pairs):
        nonlocal duplicate_json_key
        obj = {}
        for name, value in pairs:
            if name in obj:
                duplicate_json_key = True
            obj[name] = value
        return obj

    value = prediction
    if isinstance(value, str):
        text = value.strip()
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
        candidate = fenced.group(1) if fenced else text
        try:
            value = json.loads(candidate, object_pairs_hook=object_pairs)
        except ValueError:
            value = text
    if isinstance(value, dict):
        for envelope in ("answer", "response", "text", "answers"):
            if envelope in value:
                values, method, malformed = extract_named_answers(value[envelope])
                return values, method, malformed or duplicate_json_key
        values = {}
        for name, item in value.items():
            values.setdefault(str(name).casefold(), []).append(item)
        return values, "json_fields", duplicate_json_key
    if isinstance(value, str):
        values = {}
        malformed = False
        def fenced_object(match):
            nonlocal malformed
            try:
                decoded = json.loads(match.group(1), object_pairs_hook=object_pairs)
            except ValueError:
                return match.group(0)
            if not isinstance(decoded, dict):
                return match.group(0)
            fields, _, invalid = extract_named_answers(decoded)
            malformed |= invalid or duplicate_json_key
            for name, items in fields.items():
                values.setdefault(name, []).extend(items)
            return ""
        remaining = re.sub(r"```json\s*(.*?)\s*```", fenced_object, value, flags=re.S)
        tags, invalid = _tag_values(remaining)
        malformed |= invalid
        for name, items in tags.items():
            values.setdefault(name, []).extend(items)
        for line in remaining.splitlines():
            line = line.strip()
            if line.startswith("**") and line.endswith("**"):
                line = line[2:-2]
            elif line.startswith("`") and line.endswith("`"):
                line = line[1:-1]
            match = _ASSIGNMENT.fullmatch(line)
            if match:
                candidate = match.group(2).strip()
                decoded = structured_value(candidate)
                if decoded is _INVALID_LITERAL:
                    malformed = True
                elif (_SCALAR_NUMBER.fullmatch(candidate) or re.fullmatch(r"[A-Za-z_][\w.-]*", candidate)
                      or isinstance(decoded, (dict, list)) or decoded != candidate):
                    values.setdefault(match.group(1).casefold(), []).append(decoded)
        if values or malformed:
            return values, "named_fields", malformed
    return {"": [value]}, "bare_value", False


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
    common = label.get("common_answers")
    if isinstance(common, list) and common:
        expected = {str(item[0]).casefold(): item[1] for item in common if isinstance(item, (list, tuple)) and len(item) == 2}
        if len(expected) != len(common):
            return {
                "scoring_version": SCORING_VERSION, "score_status": "unscorable_label",
                "label_issue": "invalid or repeated gold fields without group identifiers",
                "exact_match": None, "answer_accuracy": None, "answer_count": 0,
                "matched_answers": 0, "answer_matches": {}, "gold": common,
                "predicted": prediction,
            }
    else:
        gold = _label_value(label, "answer", "label", "ground_truth", "target")
        if gold is None:
            raise ValueError("DABench label has no answer")
        expected = {"": gold}
    extracted, method, malformed = extract_named_answers(prediction)
    if method == "bare_value" and extracted[""][0] in (None, ""):
        malformed = True
    if "" in extracted and len(expected) == 1 and next(iter(expected)) != "":
        extracted.setdefault(next(iter(expected)), []).extend(extracted.pop(""))
    conflicts = [name for name, values in extracted.items() if any(not exact_match(values[0], v) for v in values[1:])]
    matches = {
        name: int(not malformed and name not in conflicts and name in extracted and exact_match(extracted[name][0], gold))
        for name, gold in expected.items()
    }
    matched = sum(matches.values())
    return {
        "scoring_version": SCORING_VERSION,
        "score_status": "scored",
        "exact_match": int(matched == len(expected)),
        "answer_accuracy": matched / len(expected),
        "answer_count": len(expected), "matched_answers": matched,
        "answer_matches": matches, "gold": expected,
        "extracted_answers": extracted, "extraction_method": method,
        "missing_answers": sorted(set(expected) - set(extracted)),
        "conflicting_answers": conflicts, "malformed_answer": malformed,
        "predicted": prediction,
    }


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

    points = [re.sub(r"^(?:Key Point|关键点)\s*\d+\s*[:：]", "", part.strip(), flags=re.I).strip()
              for part in re.split(r"\n\s*\n|(?=(?:Key Point|关键点)\s*\d+\s*[:：])", str(reference or ""), flags=re.I) if part.strip()]
    pred_tokens = set(_TOKEN.findall(text.lower()))
    coverages = []
    for point in points:
        tokens = set(_TOKEN.findall(point.lower()))
        coverages.append(len(tokens & pred_tokens) / len(tokens) if tokens else 0.0)
    icc = sum(coverages) / len(coverages) if coverages else (1.0 if text.strip() else 0.0)

    sentences = [part.strip() for part in re.split(r"[。！？!?\n]+", text) if part.strip()]
    connectors = sum(text.lower().count(token) for token in ("because", "therefore", "however", "indicating", "因此", "同时", "表明"))
    structure = min(len(sentences) / 5.0, 1.0)
    coherence = min(1.0, 0.5 * structure + 0.5 * min(connectors / 2.0, 1.0))
    style = 0.0 if not text.strip() else (0.7 if "```" in text or text.lstrip().startswith("{") else 1.0)
    gec = (nac + icc + coherence + style) / 4.0
    return {"scoring_version": SCORING_VERSION, "metric_kind": "local_proxy_not_official",
            "nac": nac, "icc": icc, "gec": gec, "avg": (nac + icc + gec) / 3.0, "gold": reference, "predicted": prediction}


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
        "scorable_trials": sum(isinstance(r.get("exact_match", r.get("avg")), (int, float)) for r in rows),
        "unscorable_trials": sum(r.get("score_status") == "unscorable_label" for r in rows),
        "answer_accuracy": mean("answer_accuracy"),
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
