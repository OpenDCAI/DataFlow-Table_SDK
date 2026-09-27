"""Opt-in evidence-linked report checks, not a factual-correctness oracle."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
import re
from statistics import mean
import uuid


OPERATIONS = ("identity", "sum", "mean", "min", "max", "difference", "ratio",
              "percent_change", "to_percent", "all_increasing", "all_decreasing")

QUALITY_PROMPT = """
EVIDENCE-LINKED REPORT CONTRACT:
Before calculating, identify a short coverage checklist from the USER'S question:
requested populations, time windows, comparisons, trends and limitations. Do not
broaden it into unrelated analysis. Answer each item or explain unavailable data.
Successful structured tool results include evidence_root, such as ev-1. Reference
their values with JSON pointers: ev-1#/result/mean for execute_analysis, or the
actual path in another tool's returned JSON. Escape ~ as ~0 and / as ~1 in keys.
When executing Python, return compact named facts, units, filters/time windows,
sample sizes and methods. Compute differences, rankings and rates in code, not
while writing prose. Null/nonfinite results are unavailable, never zero.
The outer output schema includes analysis_checks (internal audit, not user prose).
In coverage, record each requested question facet, answered/unavailable status,
supporting evidence refs and explanation. An unavailable item's explanation must
also appear in the report. In claims, register material numeric comparisons and
absolute assertions (especially all/none, min/max, difference, means and rates).
Keep the audit concise: usually 3-6 coverage items and 3-6 high-risk claims,
not every raw table cell. Do not omit user-requested results to shorten checks.
Each quote must be an EXACT substring of answer, summary, or a finding. Keep it
short and specific; reported must occur there with the stated precision. Use
unit, scope and method to document interpretation. Operands MUST reference
actual tool data, never literal guesses. A reference may resolve to a numeric
list; mean/sum/min/max consume all its values. difference = operand[0]-operand[1];
ratio = operand[0]/operand[1]; percent_change = (after-before)/before*100 for
operands [before,after]; to_percent multiplies a fraction by 100. all_increasing
and all_decreasing test a strictly ordered numeric sequence. To test whether ALL
groups increase, use min over their computed deltas, then describe that result
accurately; never generalize when one group is an exception.
Use reported=true/false for boolean checks. decimals is 0..8 for numeric display.
Compute and cite actual evidence. Do not produce unnecessary alternative number
spellings or repeat claims to satisfy a metric. Keep interpretations qualified:
neither execution success nor a passed arithmetic check proves causality or full
report correctness. Check that opening summary and tables agree before delivery.
"""


def output_schema(base, enabled):
    if not enabled:
        return base
    schema = deepcopy(base)
    coverage = {"type": "object", "additionalProperties": False,
                "required": ["question", "status", "refs", "explanation"], "properties": {
                    "question": {"type": "string"}, "status": {"type": "string", "enum": ["answered", "unavailable"]},
                    "refs": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                    "explanation": {"type": "string"}}}
    claim = {"type": "object", "additionalProperties": False,
             "required": ["quote", "operation", "operands", "reported", "decimals", "unit", "scope", "method"],
             "properties": {"quote": {"type": "string"}, "operation": {"type": "string", "enum": list(OPERATIONS)},
                            "operands": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 32},
                            "reported": {"anyOf": [{"type": "number"}, {"type": "boolean"}]},
                            "decimals": {"type": "integer", "minimum": 0, "maximum": 8},
                            "unit": {"type": "string"}, "scope": {"type": "string"}, "method": {"type": "string"}}}
    schema["required"].append("analysis_checks")
    schema["properties"]["analysis_checks"] = {
        "type": "object", "additionalProperties": False, "required": ["coverage", "claims"], "properties": {
            "coverage": {"type": "array", "minItems": 1, "maxItems": 12, "items": coverage},
            "claims": {"type": "array", "maxItems": 32, "items": claim}}}
    return schema


def report_body(payload):
    parts = [payload.get("answer"), payload.get("summary")]
    for name in ("question_answers", "key_findings"):
        for item in payload.get(name) or []:
            if isinstance(item, dict):
                parts.extend(item.get(k) for k in ("answer", "finding", "limitation"))
    for name in ("supporting_details", "limitations"):
        parts.extend(payload.get(name) or [])
    return "\n".join(v for v in parts if isinstance(v, str))


def calculate(operation, values):
    flat = []
    for value in values:
        flat.extend(value if isinstance(value, list) else [value])
    if not flat or len(flat) > 10000 or any(type(v) not in (int, float) or not math.isfinite(v) for v in flat):
        raise ValueError("operands must be finite numeric values, not null/booleans")
    if operation == "identity" and len(flat) == 1:
        return flat[0]
    if operation in {"sum", "mean", "min", "max"}:
        return {"sum": sum, "mean": mean, "min": min, "max": max}[operation](flat)
    if operation == "difference" and len(flat) == 2:
        return flat[0] - flat[1]
    if operation in {"ratio", "percent_change"} and len(flat) == 2:
        denominator = flat[1] if operation == "ratio" else flat[0]
        if denominator == 0:
            raise ValueError("zero denominator")
        return flat[0] / flat[1] if operation == "ratio" else (flat[1] - flat[0]) / flat[0] * 100
    if operation == "to_percent" and len(flat) == 1:
        return flat[0] * 100
    if operation in {"all_increasing", "all_decreasing"} and len(flat) >= 2:
        return all(b > a if operation == "all_increasing" else b < a for a, b in zip(flat, flat[1:]))
    raise ValueError("invalid operation or operand count")


class QualityLedger:
    def __init__(self):
        self.records = {}
        self.prefix = "ev-" + uuid.uuid4().hex[:10]
        self.bytes = 0
        self.dropped = 0

    def register(self, name, result, tool_input):
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
        size = len(encoded.encode())
        if len(self.records) >= 128 or self.bytes + size > 2 * 1024**2:
            self.dropped += 1
            return None
        ref = f"{self.prefix}-{len(self.records) + 1}"
        self.records[ref] = {"tool": name, "result": json.loads(encoded),
                             "sha256": hashlib.sha256(encoded.encode()).hexdigest(),
                             "input_sha256": hashlib.sha256(json.dumps(tool_input, sort_keys=True).encode()).hexdigest()}
        self.bytes += size
        return ref

    def resolve(self, reference):
        root, separator, pointer = reference.partition("#")
        if not separator or root not in self.records or (pointer and not pointer.startswith("/")):
            raise ValueError("unknown evidence reference; use evidence_root#/JSON/pointer")
        value = self.records[root]["result"]
        if pointer:
            for token in pointer[1:].split("/"):
                if re.search(r"~(?![01])", token):
                    raise ValueError("invalid JSON pointer escape")
                token = token.replace("~1", "/").replace("~0", "~")
                if isinstance(value, list):
                    if not re.fullmatch(r"0|[1-9]\d*", token):
                        raise ValueError("invalid array index")
                    value = value[int(token)]
                elif isinstance(value, dict):
                    value = value[token]
                else:
                    raise ValueError("pointer traverses scalar")
        return value

    def audit(self, payload):
        checks = payload.get("analysis_checks") or {}
        if not isinstance(checks, dict):
            checks = {}
        issues, verified = [], []
        body = report_body(payload)
        coverage, claims = checks.get("coverage", []), checks.get("claims", [])
        if not isinstance(coverage, list) or not 1 <= len(coverage) <= 12:
            issues.append({"type": "coverage_missing", "message": "Provide 1..12 requested question facets"})
            coverage = []
        for i, item in enumerate(coverage):
            try:
                if not item.get("question", "").strip() or not item.get("explanation", "").strip():
                    raise ValueError("question and explanation are required")
                if item.get("status") == "answered":
                    if not 1 <= len(item.get("refs", [])) <= 8:
                        raise ValueError("answered facet needs actual evidence refs")
                    for ref in item["refs"]:
                        self.resolve(ref)
                elif item.get("status") == "unavailable":
                    if item["explanation"] not in body:
                        raise ValueError("unavailable explanation must also be disclosed in the report")
                else:
                    raise ValueError("invalid coverage status")
            except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
                issues.append({"type": "coverage", "index": i, "message": str(exc)[:300]})
        if not isinstance(claims, list) or len(claims) > 32:
            issues.append({"type": "invalid_claims", "message": "Provide at most 32 claims"})
            claims = []
        if re.search(r"\d", body) and not claims:
            issues.append({"type": "claims_missing", "message": "Register key computed claims; no numerical claims were checked"})
        for i, claim in enumerate(claims):
            expected = None
            try:
                quote = claim["quote"]
                if not quote or quote not in body:
                    raise ValueError("claim quote must occur verbatim in report")
                if any(not str(claim.get(k) or "").strip() for k in ("unit", "scope", "method")):
                    raise ValueError("claim needs unit, scope and method")
                refs = claim["operands"]
                if not 1 <= len(refs) <= 32:
                    raise ValueError("invalid operand count")
                expected = calculate(claim["operation"], [self.resolve(ref) for ref in refs])
                reported = claim["reported"]
                if isinstance(expected, bool):
                    if type(reported) is not bool or reported != expected:
                        raise ValueError("boolean assertion contradicts the referenced sequence")
                else:
                    decimals = claim["decimals"]
                    if type(decimals) is not int or not 0 <= decimals <= 8:
                        raise ValueError("invalid decimal precision")
                    tolerance = 0.500001 * 10**(-decimals)
                    if type(reported) not in (int, float) or not math.isfinite(reported) or not math.isfinite(expected):
                        raise ValueError("nonfinite/missing result is not a measured value")
                    if abs(expected - reported) > tolerance:
                        raise ValueError("reported value differs from recomputed evidence")
                    tokens = re.findall(r"[-+]?(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?", quote.replace("−", "-"))
                    if not any(abs(float(t.replace(",", "")) - reported) <= 1e-8 for t in tokens):
                        raise ValueError("reported number must occur explicitly in claim quote")
                verified.append({"index": i, "quote": quote, "expected": expected, "refs": refs})
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
                if isinstance(expected, (float, int)) and not math.isfinite(expected):
                    expected = None
                issues.append({"type": "claim", "index": i, "expected": expected, "message": str(exc)[:300]})
        return {"status": "issues" if issues else "registered_checks_passed", "issues": issues[:48],
                "checked_claims": len(verified), "verified": verified, "coverage_items": len(coverage),
                "evidence_records": len(self.records), "dropped_records": self.dropped,
                "limitations": "Only registered arithmetic/references checked; semantic coverage, units, method correctness and all prose are not independently verified."}

    def repair_context(self, payload, audit):
        refs = set()
        checks = payload.get("analysis_checks") or {}
        if not isinstance(checks, dict):
            checks = {}
        for item in checks.get("claims", [])[:32]:
            if isinstance(item, dict):
                refs.update(v for v in item.get("operands", []) if isinstance(v, str))
        for item in checks.get("coverage", [])[:12]:
            if isinstance(item, dict):
                refs.update(v for v in item.get("refs", []) if isinstance(v, str))
        evidence = {}
        used = 0
        for ref in sorted(refs):
            try:
                value = self.resolve(ref)
                size = len(json.dumps(value, ensure_ascii=False))
                if size <= 4000 and used + size <= 24000:
                    evidence[ref] = value
                    used += size
            except (ValueError, TypeError, KeyError, IndexError):
                pass
        return {"audit": audit, "referenced_evidence": evidence,
                "available_roots": {k: v["tool"] for k, v in self.records.items()}, "draft": payload}
