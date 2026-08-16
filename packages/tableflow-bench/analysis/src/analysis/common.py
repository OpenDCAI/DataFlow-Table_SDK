"""Shared execution, accounting, and serialization helpers for benchmark runs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable


# The gateway exposes Anthropic-style usage. Keep rates configurable because
# the public model catalog can change without a benchmark code change.
DEFAULT_PRICES = {
    "claude-sonnet-5": {"input": 3.0, "output": 15.0, "cache_read": 0.30, "cache_write": 3.75},
}


def json_default(value: Any) -> str:
    return str(value)


def write_jsonl(path: str | Path, rows: list[dict[str, Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, default=json_default) + "\n")


def append_jsonl(path: str | Path, row: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=json_default) + "\n")


def hash_payload(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=json_default).encode()).hexdigest()[:16]


def first_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("answer", "response", "content", "text", "output", "message", "result"):
            if key in value:
                text = first_text(value[key])
                if text:
                    return text
        return json.dumps(value, ensure_ascii=False, default=json_default)
    if isinstance(value, list):
        return "\n".join(first_text(item) for item in value if first_text(item))
    return "" if value is None else str(value)


def extract_usage(value: Any) -> dict[str, int | float]:
    """Find token counters in SDK/CLI JSON without depending on one schema."""
    found: dict[str, int | float] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            low = str(key).lower().replace("-", "_")
            if isinstance(item, (int, float)) and any(token in low for token in ("token", "input", "output", "cache", "cost")):
                found[low] = item
            elif isinstance(item, (dict, list)):
                nested = extract_usage(item)
                for nested_key, nested_value in nested.items():
                    found.setdefault(nested_key, nested_value)
    elif isinstance(value, list):
        for item in value:
            for key, nested_value in extract_usage(item).items():
                found.setdefault(key, nested_value)
    return found


def compute_cost(usage: dict[str, Any], model: str) -> float:
    prices = dict(DEFAULT_PRICES.get(model, DEFAULT_PRICES["claude-sonnet-5"]))
    env_prices = os.environ.get("TABLE_PRICE_JSON")
    if env_prices:
        try:
            prices.update(json.loads(env_prices).get(model, {}))
        except (TypeError, ValueError):
            pass
    def val(*keys: str) -> float:
        return sum(float(usage.get(key, 0) or 0) for key in keys)
    input_tokens = val("input_tokens", "input", "prompt_tokens")
    output_tokens = val("output_tokens", "output", "completion_tokens")
    cache_read = val("cache_read_input_tokens", "cache_read", "cache_read_tokens")
    cache_write = val("cache_creation_input_tokens", "cache_write", "cache_creation_tokens")
    explicit = usage.get("cost_usd") or usage.get("total_cost_usd")
    if explicit is not None:
        return float(explicit)
    return (input_tokens * prices["input"] + output_tokens * prices["output"] + cache_read * prices["cache_read"] + cache_write * prices["cache_write"]) / 1_000_000


_PROXY_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_tokens",
)


def _usage_bucket() -> dict[str, int]:
    return {key: 0 for key in _PROXY_USAGE_FIELDS} | {"request_count": 0}


def load_proxy_usage(path: str | Path) -> tuple[dict[str, dict[str, int]], dict[str, int], int]:
    """Load per-task and run-level usage records emitted by the Codex proxy."""
    by_task: dict[str, dict[str, int]] = {}
    total = _usage_bucket()
    invalid = 0
    usage_path = Path(path)
    if not usage_path.is_file():
        return by_task, total, invalid
    for line in usage_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            invalid += 1
            continue
        if record.get("status") != "completed":
            continue
        source = record.get("usage") if isinstance(record.get("usage"), dict) else {}
        details = source.get("input_tokens_details") if isinstance(source.get("input_tokens_details"), dict) else {}
        normalized = dict(source)
        normalized.setdefault("cache_read_input_tokens", details.get("cached_tokens", 0))
        normalized.setdefault("cache_creation_input_tokens", details.get("cache_write_tokens", 0))
        bucket = by_task.setdefault(str(record.get("task_id") or ""), _usage_bucket())
        bucket["request_count"] += 1
        total["request_count"] += 1
        for key in _PROXY_USAGE_FIELDS:
            value = normalized.get(key, 0)
            try:
                value = int(value or 0)
            except (TypeError, ValueError):
                value = 0
            bucket[key] += value
            total[key] += value
    return by_task, total, invalid


def apply_proxy_usage(rows: list[dict[str, Any]], usage_path: str | Path, model: str) -> dict[str, Any]:
    """Replace CLI token fallbacks with usage returned by the upstream gateway."""
    by_task, total, invalid = load_proxy_usage(usage_path)
    matched_requests = 0
    for row in rows:
        item = by_task.get(str(row.get("task_id", "")))
        if not item or not item.get("request_count"):
            row.setdefault("usage_source", "cli_aggregate_fallback")
            continue
        matched_requests += item["request_count"]
        row.update({key: item[key] for key in _PROXY_USAGE_FIELDS})
        row["cost_usd"] = compute_cost(item, model)
        row["usage_source"] = "proxy_response"
        row["proxy_request_count"] = item["request_count"]
    summary = {
        "usage_source": "proxy_response" if total["request_count"] else "cli_aggregate_fallback",
        "usage_file": str(usage_path),
        "proxy_request_count": total["request_count"],
        "proxy_matched_request_count": matched_requests,
        "proxy_unmatched_request_count": total["request_count"] - matched_requests,
        "proxy_invalid_usage_records": invalid,
        **{key: total[key] for key in _PROXY_USAGE_FIELDS},
    }
    if total["request_count"]:
        summary["cost_usd"] = compute_cost(total, model)
        summary["tokens"] = total["total_tokens"] or total["input_tokens"] + total["output_tokens"]
    return summary


def run_headless_cli(
    command: list[str],
    prompt: str,
    *,
    env: dict[str, str],
    timeout_s: int = 900,
) -> dict[str, Any]:
    started = time.perf_counter()
    argv = list(command)
    # Some released benchmark tables contain embedded NULs.  They are valid
    # file bytes, but POSIX subprocess arguments cannot contain NUL characters.
    prompt = prompt.replace("\x00", "")
    # Claude Code treats the argument immediately following ``-p`` as the
    # prompt; putting it after other flags silently starts a generic session.
    if "-p" in argv and argv.index("-p") == len(argv) - 1:
        argv.append(prompt)
    elif "-p" in argv:
        argv.insert(argv.index("-p") + 1, prompt)
    else:
        argv.append(prompt)
    process = subprocess.run(
        argv,
        text=True,
        capture_output=True,
        env={**os.environ, **env},
        timeout=timeout_s,
        check=False,
    )
    duration_ms = int((time.perf_counter() - started) * 1000)
    stdout = process.stdout.strip()
    parsed: Any = None
    for candidate in (stdout, *reversed(stdout.splitlines())):
        try:
            parsed = json.loads(candidate)
            break
        except (TypeError, ValueError):
            continue
    usage = extract_usage(parsed if parsed is not None else (stdout + "\n" + process.stderr))
    if not usage:
        token_match = re.search(r"tokens used\s*\n\s*([\d,]+)", stdout + "\n" + process.stderr, re.I)
        if token_match:
            # Codex prints only the aggregate count in exec mode; charge it
            # conservatively as output tokens and preserve the raw transcript.
            usage["output_tokens"] = int(token_match.group(1).replace(",", ""))
    return {
        "returncode": process.returncode,
        "stdout": stdout,
        "stderr": process.stderr[-8000:],
        "parsed": parsed,
        "text": first_text(parsed) if parsed is not None else stdout,
        "usage": usage,
        "duration_ms": duration_ms,
        "failure_type": None if process.returncode == 0 else classify_failure(process.stderr or stdout),
    }


def classify_failure(text: str) -> str:
    text = text or ""
    if re.search(r"401|403|auth|api.?key|credential", text, re.I):
        return "auth"
    if re.search(r"429|rate.?limit|quota|billing", text, re.I):
        return "rate_limit"
    if re.search(r"timed out|timeout", text, re.I):
        return "timeout"
    return "tool_error"


def resolve_path(root: Path, value: Any) -> Path | None:
    if not value:
        return None
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if isinstance(value, dict):
        for key in ("path", "file", "filename", "name"):
            if value.get(key):
                value = value[key]
                break
    if not value:
        return None
    candidate = Path(str(value))
    if candidate.is_file():
        return candidate
    relative = Path(str(value).removeprefix("./"))
    bases = (
        root,
        root / "DABench" / "da-dev-tables",
        root / "TeleTableBench" / "data",
        root / "TeleTableBench" / "data" / "Chinese",
        root / "TeleTableBench" / "data" / "English",
        root / "viseval_dataset",
        root / "viseval_dataset" / "visEval_dataset",
        root / "viseval_dataset" / "visEval_dataset" / "databases",
    )
    for base in bases:
        direct = base / relative
        if direct.exists():
            return direct
    # Do not recursively search by basename.  A benchmark record that points
    # to a missing table must remain missing; matching an unrelated file can
    # produce a plausible-looking but invalid score.
    return None


def task_question(task: dict[str, Any]) -> str:
    for key in ("question", "query", "prompt", "instruction", "goal", "task"):
        value = task.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return first_text(task)
