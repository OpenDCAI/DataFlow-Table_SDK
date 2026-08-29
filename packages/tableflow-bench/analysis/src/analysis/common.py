"""Shared execution, accounting, and serialization helpers for benchmark runs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable


# The gateway exposes Anthropic-style usage. Keep rates configurable because
# the public model catalog can change without a benchmark code change.
DEFAULT_PRICES = {
    "claude-sonnet-5": {"input": 3.0, "output": 15.0, "cache_read": 0.30, "cache_write": 3.75},
    "gpt-5.6-terra": {"input": 2.0, "output": 12.0, "cache_read": 0.20, "cache_write": 2.50},
    # The gateway does not publish a price catalog. These DeepSeek fallback
    # rates are inferred from a no-cache gateway usage/cost response and remain
    # overridable through TABLE_PRICE_JSON.
    "deepseek-v4-flash": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25},
}

DEFAULT_PRICE_SOURCES = {
    "claude-sonnet-5": "configured_public_fallback",
    "gpt-5.6-terra": "openai_official_2026-08-29",
    "deepseek-v4-flash": "gateway_inferred_2026-08-29",
}

API_FAILURE_TYPES = {
    "api_auth",
    "api_connection",
    "api_error",
    "api_rate_limit",
    "api_server",
    "api_timeout",
}

_JSONL_LOCK = threading.Lock()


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
    with _JSONL_LOCK, path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=json_default) + "\n")
        handle.flush()


def load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    if not source.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in source.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def hash_payload(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=json_default).encode()).hexdigest()[:16]


def model_slug(model: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", model).strip("-") or "model"


def experiment_key(benchmark: str, agent: str, model: str, task_id: str, trial_index: int) -> str:
    return "/".join((benchmark, agent, model_slug(model), str(task_id), str(trial_index)))


def result_key(row: dict[str, Any]) -> tuple[str, int]:
    return str(row.get("task_id", "")), int(row.get("trial_index", 0) or 0)


def is_api_failure(value: dict[str, Any] | str | None) -> bool:
    failure = value.get("failure_type") if isinstance(value, dict) else value
    return str(failure or "") in API_FAILURE_TYPES


def load_trial_results(path: str | Path, task_ids: set[str], trials: int) -> tuple[list[dict[str, Any]], set[tuple[str, int]]]:
    """Load one valid record for each requested task/trial pair."""
    selected: dict[tuple[str, int], dict[str, Any]] = {}
    for row in load_jsonl(path):
        key = result_key(row)
        if key[0] not in task_ids or key[1] < 1 or key[1] > trials:
            continue
        if row.get("valid_trial") is False or is_api_failure(row):
            continue
        selected.setdefault(key, row)
    rows = list(selected.values())
    return rows, set(selected)


def load_attempt_counts(path: str | Path) -> dict[tuple[str, int], int]:
    counts: dict[tuple[str, int], int] = {}
    for row in load_jsonl(path):
        key = result_key(row)
        counts[key] = max(counts.get(key, 0), int(row.get("attempt_index", 0) or 0))
    return counts


def run_valid_trial(
    call: Callable[[], dict[str, Any]],
    *,
    metadata: dict[str, Any],
    attempts_path: str | Path,
    results_path: str | Path,
    initial_attempt: int = 0,
    max_api_attempts: int = 12,
) -> dict[str, Any] | None:
    """Run until one non-API outcome is produced or the API retry cap is hit."""
    for offset in range(1, max_api_attempts + 1):
        attempt_index = initial_attempt + offset
        try:
            row = call()
        except Exception as exc:  # callers should normally return structured failures
            detail = f"{type(exc).__name__}: {exc}"
            row = {
                "failure_type": classify_failure(detail),
                "error": detail,
                "duration_ms": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
            }
        row = {**metadata, **row, "attempt_index": attempt_index}
        api_failure = is_api_failure(row)
        attempt = {**row, "record_type": "attempt", "api_failure": api_failure}
        append_jsonl(attempts_path, attempt)
        if not api_failure:
            valid = {**row, "record_type": "result", "valid_trial": True}
            append_jsonl(results_path, valid)
            return valid
        time.sleep(min(30.0, 2.0 ** min(offset - 1, 4)))
    return None


def trial_aggregates(
    rows: list[dict[str, Any]],
    trials: int,
    aggregate: Callable[[list[dict[str, Any]]], dict[str, Any]],
    metrics: tuple[str, ...],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Aggregate each experimental round, then compute mean/min/max/range."""
    rounds: list[dict[str, Any]] = []
    for trial_index in range(1, trials + 1):
        summary = {"trial_index": trial_index, **aggregate([row for row in rows if int(row.get("trial_index", 0) or 0) == trial_index])}
        rounds.append(summary)
    spread: dict[str, Any] = {}
    for metric in metrics:
        values = [float(item[metric]) for item in rounds if isinstance(item.get(metric), (int, float))]
        if not values:
            continue
        spread[f"{metric}_trial_mean"] = sum(values) / len(values)
        spread[f"{metric}_trial_min"] = min(values)
        spread[f"{metric}_trial_max"] = max(values)
        spread[f"{metric}_trial_range"] = max(values) - min(values)
    return rounds, spread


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


def table_preview_text(path: str | Path, max_rows: int = 5, max_chars: int = 6000) -> str:
    """Return a bounded structural preview that cannot substitute for reading the file."""
    path = Path(path)
    try:
        import pandas as pd

        if path.suffix.lower() in {".xlsx", ".xls"}:
            workbook = pd.ExcelFile(path)
            sheets = workbook.sheet_names
            frame = pd.read_excel(path, sheet_name=sheets[0]) if sheets else pd.DataFrame()
            header = f"sheets={sheets}; preview_sheet={sheets[0] if sheets else None}"
        else:
            frame = pd.read_csv(path, nrows=max_rows)
            header = "preview_rows_only=true"
        preview = (
            f"file={path.name}; bytes={path.stat().st_size}; {header}\n"
            f"columns={list(frame.columns)}\n"
            f"dtypes={{{', '.join(f'{column!r}: {str(dtype)!r}' for column, dtype in frame.dtypes.items())}}}\n"
            f"first_{max_rows}_rows_only:\n{frame.head(max_rows).to_string(index=False)}"
        )
        return preview[:max_chars]
    except Exception as exc:
        return f"file={path.name}; bytes={path.stat().st_size}; preview_error={type(exc).__name__}: {exc}"[:max_chars]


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


def _first_number(usage: dict[str, Any], *keys: str) -> float:
    for key in keys:
        if key not in usage or usage[key] is None:
            continue
        try:
            return float(usage[key] or 0)
        except (TypeError, ValueError):
            continue
    return 0.0


def normalize_usage(usage: dict[str, Any]) -> dict[str, int]:
    """Normalize token counters without double-counting alias fields."""
    details = usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}
    prompt_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    cache_read = _first_number(usage, "cache_read_input_tokens", "cache_read", "cache_read_tokens")
    if not cache_read:
        cache_read = _first_number(details, "cached_tokens") or _first_number(prompt_details, "cached_tokens")
    cache_write = _first_number(usage, "cache_creation_input_tokens", "cache_write", "cache_creation_tokens")
    if not cache_write:
        cache_write = _first_number(details, "cache_write_tokens") or _first_number(prompt_details, "cache_write_tokens")
    normalized = {
        "input_tokens": int(_first_number(usage, "input_tokens", "input", "prompt_tokens")),
        "output_tokens": int(_first_number(usage, "output_tokens", "output", "completion_tokens")),
        "cache_read_input_tokens": int(cache_read),
        "cache_creation_input_tokens": int(cache_write),
    }
    total = int(_first_number(usage, "total_tokens"))
    normalized["total_tokens"] = total or sum(normalized.values())
    return normalized


def explicit_gateway_cost(usage: dict[str, Any]) -> float | None:
    for key in ("cost_usd", "total_cost_usd"):
        if key in usage and usage[key] is not None:
            try:
                return float(usage[key])
            except (TypeError, ValueError):
                pass
    return None


def price_source(model: str) -> str:
    env_prices = os.environ.get("TABLE_PRICE_JSON")
    if env_prices:
        try:
            if model in json.loads(env_prices):
                return "TABLE_PRICE_JSON"
        except (TypeError, ValueError):
            pass
    return DEFAULT_PRICE_SOURCES.get(model, "unpriced")


def compute_cost(usage: dict[str, Any], model: str) -> float:
    """Return protocol-comparable cost from normalized tokens and one rate card."""
    prices = dict(DEFAULT_PRICES.get(model, {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0}))
    env_prices = os.environ.get("TABLE_PRICE_JSON")
    if env_prices:
        try:
            prices.update(json.loads(env_prices).get(model, {}))
        except (TypeError, ValueError):
            pass
    normalized = normalize_usage(usage)
    input_tokens = normalized["input_tokens"]
    output_tokens = normalized["output_tokens"]
    cache_read = normalized["cache_read_input_tokens"]
    cache_write = normalized["cache_creation_input_tokens"]
    return (input_tokens * prices["input"] + output_tokens * prices["output"] + cache_read * prices["cache_read"] + cache_write * prices["cache_write"]) / 1_000_000


def usage_metrics(usage: dict[str, Any], model: str) -> dict[str, Any]:
    normalized = normalize_usage(usage)
    return {
        **normalized,
        "cost_usd": compute_cost(normalized, model),
        "gateway_cost_usd": explicit_gateway_cost(usage),
        "cost_rate_source": price_source(model),
    }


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
        usage_key = str(record.get("experiment_key") or record.get("task_id") or "")
        bucket = by_task.setdefault(usage_key, _usage_bucket())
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
        usage_key = str(row.get("experiment_key") or row.get("task_id", ""))
        item = by_task.get(usage_key)
        if not item or not item.get("request_count"):
            row.setdefault("usage_source", "cli_aggregate_fallback")
            continue
        matched_requests += item["request_count"]
        row.update({key: item[key] for key in _PROXY_USAGE_FIELDS})
        row["cost_usd"] = compute_cost(item, model)
        row["gateway_cost_usd"] = None
        row["cost_rate_source"] = price_source(model)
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
        summary["gateway_cost_usd"] = None
        summary["cost_rate_source"] = price_source(model)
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
    try:
        process = subprocess.run(
            argv,
            text=True,
            capture_output=True,
            env={**os.environ, **env},
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "returncode": -1,
            "stdout": first_text(exc.stdout),
            "stderr": first_text(exc.stderr),
            "parsed": None,
            "text": first_text(exc.stdout),
            "usage": {},
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "failure_type": "api_timeout",
        }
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
    if re.search(r"bwrap|bubblewrap|sandbox.*(?:permission|namespace)|user namespaces?", text, re.I):
        return "sandbox_error"
    if re.search(r"401|403|auth|api.?key|credential", text, re.I):
        return "api_auth"
    if re.search(r"429|rate.?limit|quota|billing", text, re.I):
        return "api_rate_limit"
    if re.search(r"timed out|timeout|deadline exceeded", text, re.I):
        return "api_timeout"
    if re.search(r"connection (?:reset|refused|aborted)|connecterror|network is unreachable|dns|temporary failure", text, re.I):
        return "api_connection"
    if re.search(r"\b5\d\d\b|bad gateway|service unavailable|upstream", text, re.I):
        return "api_server"
    if re.search(r"apierror|api error|model .*not (?:found|available)|invalid model", text, re.I):
        return "api_error"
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
