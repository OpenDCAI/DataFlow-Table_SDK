"""Versioned output and outcome contracts shared by live and offline evaluation."""

from __future__ import annotations

from typing import Any
import requests

from .scorer import SCORING_VERSION, score_dabench, score_t2rbench


EVALUATION_PROTOCOL = "analysis-module-v2"
REPORT_SERIALIZER = "generated-report-body-v1"


def report_text(result: dict[str, Any]) -> str:
    """Collect generated content, excluding questions, traces, and run metadata."""
    parts = [result.get("answer"), result.get("summary")]
    for item in result.get("question_answers") or []:
        if isinstance(item, dict):
            parts.extend([item.get("answer"), item.get("limitation")])
            parts.extend(item.get("evidence") or [])
    for item in result.get("key_findings") or []:
        if isinstance(item, dict):
            parts.extend([item.get("title"), item.get("finding")])
            parts.extend(item.get("evidence") or [])
    for name in ("supporting_details", "recommendations", "limitations"):
        parts.extend(result.get(name) or [])
    appendix = result.get("detailed_appendix") or {}
    for item in (appendix.get("per_source") or {}).values():
        if isinstance(item, dict):
            parts.append(item.get("summary"))
            parts.extend(item.get("findings") or [])
            parts.extend(item.get("evidence") or [])
    for name in ("cross_findings", "image_findings"):
        parts.extend(appendix.get(name) or [])
    return "\n\n".join(dict.fromkeys(item.strip() for item in parts if isinstance(item, str) and item.strip()))


def sdk_failure_type(result: Any) -> str | None:
    if not isinstance(result, dict):
        return "output_parse_error"
    meta = result.get("_meta") or {}
    # Only structured transport evidence may exclude a trial. Human-facing
    # fallback text is also used for execution errors and is not evidence.
    failure = meta.get("failure") or {}
    result_status = (meta.get("artifacts") or {}).get("result_status") or {}
    status = failure.get("http_status", result_status.get("api_error_status"))
    if isinstance(status, int) and not isinstance(status, bool):
        if status in {401, 403}:
            return "api_auth"
        if status == 429:
            return "api_rate_limit"
        if status in {408, 504}:
            return "api_timeout"
        if 500 <= status < 600:
            return "api_server"
    if failure.get("transport_error") in {"connect_timeout", "read_timeout"}:
        return "api_timeout"
    if failure.get("transport_error") == "connection_error":
        return "api_connection"
    if result.get("status") == "needs_input":
        return "needs_input"
    if (meta.get("artifacts") or {}).get("parse_error"):
        return "output_parse_error"
    if result.get("status") not in {None, "completed"}:
        return "execution_error"
    if not str(result.get("answer") or "").strip():
        return "empty_answer"
    return None


def exception_failure_type(exc: Exception) -> str:
    if isinstance(exc, requests.exceptions.Timeout):
        return "api_timeout"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "api_connection"
    if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
        return sdk_failure_type({"status": "failed", "_meta": {"failure": {"http_status": exc.response.status_code}}}) or "execution_error"
    return "execution_error"


def score_outcome(benchmark: str, prediction: Any, task: dict[str, Any], failure_type: str | None = None) -> dict[str, Any]:
    if benchmark == "dabench":
        scored = score_dabench(prediction, task.get("label", {}))
        if failure_type and scored.get("score_status") != "unscorable_label":
            scored.update(exact_match=0, answer_accuracy=0.0, matched_answers=0)
            scored["answer_matches"] = {key: 0 for key in scored["answer_matches"]}
    elif benchmark == "t2rbench":
        scored = score_t2rbench(prediction, task)
        if failure_type:
            scored.update({name: 0.0 for name in ("nac", "icc", "gec", "avg")})
    else:
        raise ValueError(f"unsupported analysis benchmark: {benchmark}")
    return {**scored, "evaluation_protocol": EVALUATION_PROTOCOL}


def require_matching_protocol(rows: list[dict[str, Any]]) -> None:
    if any(row.get("scoring_version") != SCORING_VERSION or row.get("evaluation_protocol") != EVALUATION_PROTOCOL for row in rows):
        raise ValueError("existing results use a different evaluation protocol; use a new output root or offline rescore")
