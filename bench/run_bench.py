from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import datetime as dt
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from processing_sdk_cc.config import DATASET_PRESETS, ProcessingSDKCCConfig, REPO_ROOT
from processing_sdk_cc.entry import ProcessingSDKEntry
from processing_sdk_cc.bench.summarize_results import summarize_records


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Claude Agent SDK processing route.")
    parser.add_argument("--dataset", choices=sorted(DATASET_PRESETS), default="ritbench")
    parser.add_argument("--tasks", nargs="*", default=None, help="Task IDs, for example T001 T071.")
    parser.add_argument("--task-range", nargs=2, type=int, metavar=("START", "END"))
    parser.add_argument("--manifest", help="JSON/JSONL manifest containing task_id records.")
    parser.add_argument("--model", default=None)
    parser.add_argument("--fallback-model", default=None)
    parser.add_argument("--api-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--input-path", default=None)
    parser.add_argument("--output-prefix", default=None)
    parser.add_argument("--trajectory-dir", default=None)
    parser.add_argument("--effort", default=None)
    parser.add_argument("--max-turns", type=int, default=None)
    parser.add_argument("--subagent-max-turns", type=int, default=None)
    parser.add_argument("--repair-rounds", type=int, default=None)
    parser.add_argument("--task-timeout-sec", type=int, default=None)
    parser.add_argument("--max-workers", type=int, default=1)
    parser.add_argument(
        "--stop-after-cost-usd",
        type=float,
        default=_float_env("DF_SDK_CC_STOP_AFTER_COST_USD"),
        help="Stop scheduling new tasks after completed runs reach this batch cost. "
        "When set, tasks are run sequentially so queued work cannot continue after the cap.",
    )
    parser.add_argument(
        "--stop-on-zero-cache",
        action="store_true",
        default=_bool_env("DF_SDK_CC_STOP_ON_ZERO_CACHE", default=False),
        help="In sequential mode, stop scheduling later tasks after a completed model call reports input tokens but zero cache-read tokens.",
    )
    parser.add_argument(
        "--stop-after-elapsed-sec",
        type=float,
        default=_float_env("DF_SDK_CC_STOP_AFTER_ELAPSED_SEC"),
        help="Stop scheduling new tasks after completed runs reach this batch elapsed-time cap. "
        "When set, tasks are run sequentially so queued work cannot continue after the cap.",
    )
    parser.add_argument(
        "--stop-after-output-tokens",
        type=int,
        default=_int_env("DF_SDK_CC_STOP_AFTER_OUTPUT_TOKENS"),
        help="Stop scheduling new tasks after completed runs reach this batch output-token cap.",
    )
    parser.add_argument(
        "--stop-after-total-tokens",
        type=int,
        default=_int_env("DF_SDK_CC_STOP_AFTER_TOTAL_TOKENS"),
        help="Stop scheduling new tasks after completed runs reach this batch total-token cap.",
    )
    parser.add_argument(
        "--provider-preflight",
        action="store_true",
        default=_bool_env("DF_SDK_CC_PROVIDER_PREFLIGHT", default=False),
        help="Before scheduling work, send a tiny Anthropic-compatible request. If the provider has no available accounts, skip the batch instead of waiting for SDK timeouts.",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-excel-recalc", action="store_true")
    parser.add_argument(
        "--batch-root",
        default=None,
        help="Output directory for batch records. Defaults to artifacts/processing_sdk_cc/<timestamp>.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    tasks = resolve_tasks(args)
    if not tasks:
        raise SystemExit("No tasks selected. Use --tasks, --task-range, or --manifest.")

    batch_root = Path(args.batch_root) if args.batch_root else _default_batch_root(args.dataset)
    batch_root.mkdir(parents=True, exist_ok=True)
    records_path = batch_root / "records.jsonl"
    summary_path = batch_root / "summary.json"
    config_path = batch_root / "config.json"

    config = build_config(args)
    if args.provider_preflight:
        selected_config, error = _select_available_provider_config(config)
        if selected_config is None:
            config_path.write_text(
                json.dumps(redacted_config(config), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            records = _provider_unavailable_records(
                tasks=tasks,
                config=config,
                records_path=records_path,
                error=error,
            )
            summary = summarize_records(records)
            summary.update(
                {
                    "dataset": args.dataset,
                    "model": config.model,
                    "tasks": tasks,
                    "records_path": str(records_path),
                    "config_path": str(config_path),
                }
            )
            summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return
        config = selected_config
    config_path.write_text(
        json.dumps(redacted_config(config), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    records = run_tasks(
        tasks=tasks,
        config=config,
        batch_root=batch_root,
        records_path=records_path,
        max_workers=max(1, int(args.max_workers or 1)),
        stop_after_cost_usd=args.stop_after_cost_usd,
        stop_on_zero_cache=args.stop_on_zero_cache,
        stop_after_elapsed_sec=args.stop_after_elapsed_sec,
        stop_after_output_tokens=args.stop_after_output_tokens,
        stop_after_total_tokens=args.stop_after_total_tokens,
        provider_preflight=args.provider_preflight,
    )

    summary = summarize_records(records)
    summary.update(
        {
            "dataset": args.dataset,
            "model": config.model,
            "tasks": tasks,
            "records_path": str(records_path),
            "config_path": str(config_path),
        }
    )
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


def run_tasks(
    *,
    tasks: list[str],
    config: ProcessingSDKCCConfig,
    batch_root: Path,
    records_path: Path,
    max_workers: int,
    stop_after_cost_usd: float | None = None,
    stop_on_zero_cache: bool = False,
    stop_after_elapsed_sec: float | None = None,
    stop_after_output_tokens: int | None = None,
    stop_after_total_tokens: int | None = None,
    provider_preflight: bool = False,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if provider_preflight:
        selected_config, error = _select_available_provider_config(config)
        if selected_config is None:
            return _provider_unavailable_records(
                tasks=tasks,
                config=config,
                records_path=records_path,
                error=error,
            )
        config = selected_config
    if (
        (stop_after_cost_usd is not None and stop_after_cost_usd > 0)
        or stop_on_zero_cache
        or (stop_after_elapsed_sec is not None and stop_after_elapsed_sec > 0)
        or (stop_after_output_tokens is not None and stop_after_output_tokens > 0)
        or (stop_after_total_tokens is not None and stop_after_total_tokens > 0)
    ):
        return run_tasks_sequential_with_cost_stop(
            tasks=tasks,
            config=config,
            batch_root=batch_root,
            records_path=records_path,
            stop_after_cost_usd=stop_after_cost_usd or 0.0,
            stop_on_zero_cache=stop_on_zero_cache,
            stop_after_elapsed_sec=stop_after_elapsed_sec or 0.0,
            stop_after_output_tokens=stop_after_output_tokens or 0,
            stop_after_total_tokens=stop_after_total_tokens or 0,
            provider_preflight=provider_preflight,
        )
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_task = {
            executor.submit(
                ProcessingSDKEntry(config).run_task,
                task_id,
                logs_dir=batch_root / "logs",
            ): task_id
            for task_id in tasks
        }
        with records_path.open("w", encoding="utf-8") as handle:
            for future in concurrent.futures.as_completed(future_to_task):
                task_id = future_to_task[future]
                record = _future_record(future, task_id=task_id, config=config)
                records.append(record)
                _write_record(handle, record)
    return records


def run_tasks_sequential_with_cost_stop(
    *,
    tasks: list[str],
    config: ProcessingSDKCCConfig,
    batch_root: Path,
    records_path: Path,
    stop_after_cost_usd: float,
    stop_on_zero_cache: bool = False,
    stop_after_elapsed_sec: float = 0.0,
    stop_after_output_tokens: int = 0,
    stop_after_total_tokens: int = 0,
    provider_preflight: bool = False,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    total_cost = 0.0
    total_elapsed = 0.0
    total_output_tokens = 0
    total_tokens = 0
    zero_cache_seen = False
    with records_path.open("w", encoding="utf-8") as handle:
        for task_id in tasks:
            if stop_after_cost_usd > 0 and total_cost >= stop_after_cost_usd:
                skipped = {
                    "task_id": task_id,
                    "dataset": config.dataset,
                    "model": config.model,
                    "status": "skipped_cost_cap",
                    "success": False,
                    "score": 0.0,
                    "error": f"batch cost cap reached before scheduling task: ${total_cost:.4f} >= ${stop_after_cost_usd:.4f}",
                }
                records.append(skipped)
                _write_record(handle, skipped)
                continue
            if stop_after_elapsed_sec > 0 and total_elapsed >= stop_after_elapsed_sec:
                skipped = {
                    "task_id": task_id,
                    "dataset": config.dataset,
                    "model": config.model,
                    "status": "skipped_elapsed_cap",
                    "success": False,
                    "score": 0.0,
                    "error": f"batch elapsed-time cap reached before scheduling task: {total_elapsed:.1f}s >= {stop_after_elapsed_sec:.1f}s",
                }
                records.append(skipped)
                _write_record(handle, skipped)
                continue
            if stop_after_output_tokens > 0 and total_output_tokens >= stop_after_output_tokens:
                skipped = {
                    "task_id": task_id,
                    "dataset": config.dataset,
                    "model": config.model,
                    "status": "skipped_output_token_cap",
                    "success": False,
                    "score": 0.0,
                    "error": f"batch output-token cap reached before scheduling task: {total_output_tokens} >= {stop_after_output_tokens}",
                }
                records.append(skipped)
                _write_record(handle, skipped)
                continue
            if stop_after_total_tokens > 0 and total_tokens >= stop_after_total_tokens:
                skipped = {
                    "task_id": task_id,
                    "dataset": config.dataset,
                    "model": config.model,
                    "status": "skipped_total_token_cap",
                    "success": False,
                    "score": 0.0,
                    "error": f"batch total-token cap reached before scheduling task: {total_tokens} >= {stop_after_total_tokens}",
                }
                records.append(skipped)
                _write_record(handle, skipped)
                continue
            if zero_cache_seen:
                skipped = {
                    "task_id": task_id,
                    "dataset": config.dataset,
                    "model": config.model,
                    "status": "skipped_zero_cache_guard",
                    "success": False,
                    "score": 0.0,
                    "error": "previous model call reported input tokens but zero cache-read tokens",
                }
                records.append(skipped)
                _write_record(handle, skipped)
                continue
            if provider_preflight:
                selected_config, error = _select_available_provider_config(config)
                if selected_config is None:
                    for remaining_task_id in tasks[tasks.index(task_id) :]:
                        skipped = {
                            "task_id": remaining_task_id,
                            "dataset": config.dataset,
                            "model": config.model,
                            "status": "skipped_provider_unavailable",
                            "success": False,
                            "score": 0.0,
                            "error": error,
                        }
                        records.append(skipped)
                        _write_record(handle, skipped)
                    break
                config = selected_config
            try:
                record = ProcessingSDKEntry(config).run_task(task_id, logs_dir=batch_root / "logs").to_dict()
            except Exception as exc:  # pragma: no cover - defensive batch bookkeeping
                record = {
                    "task_id": task_id,
                    "dataset": config.dataset,
                    "model": config.model,
                    "status": "runner_exception",
                    "success": False,
                    "error": repr(exc),
                }
            records.append(record)
            total_cost += _record_cost_usd(record)
            total_elapsed += _record_elapsed_sec(record)
            total_output_tokens += _record_output_tokens(record)
            total_tokens += _record_total_tokens(record)
            if stop_on_zero_cache and _record_input_tokens(record) > 0 and _record_cache_read_tokens(record) == 0:
                zero_cache_seen = True
            _write_record(handle, record)
    return records


def _provider_unavailable_records(
    *,
    tasks: list[str],
    config: ProcessingSDKCCConfig,
    records_path: Path,
    error: str,
) -> list[dict[str, Any]]:
    records = [
        {
            "task_id": task_id,
            "dataset": config.dataset,
            "model": config.model,
            "status": "skipped_provider_unavailable",
            "success": False,
            "score": 0.0,
            "error": error,
        }
        for task_id in tasks
    ]
    with records_path.open("w", encoding="utf-8") as handle:
        for record in records:
            _write_record(handle, record)
    return records


def _select_available_provider_config(config: ProcessingSDKCCConfig) -> tuple[ProcessingSDKCCConfig | None, str]:
    candidates = [str(config.model)]
    if config.fallback_model and str(config.fallback_model) not in candidates:
        candidates.append(str(config.fallback_model))
    errors: list[str] = []
    for model in candidates:
        ok, error = _provider_preflight(config, model=model)
        if ok:
            if model == config.model:
                return config, ""
            return dataclasses.replace(config, model=model, fallback_model=""), ""
        errors.append(f"{model}: {error}")
    return None, "; ".join(errors)


def _provider_preflight(config: ProcessingSDKCCConfig, *, model: str | None = None) -> tuple[bool, str]:
    api_key = config.api_key or os.getenv("DF_API_KEY", "")
    if not api_key:
        return False, "provider preflight missing DF_API_KEY/api_key"
    payload = json.dumps(
        {
            "model": model or config.model,
            "max_tokens": 4,
            "messages": [{"role": "user", "content": "ping"}],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        config.api_url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            if 200 <= int(response.status) < 300:
                return True, ""
            return False, f"provider preflight failed with HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            body = ""
        return False, f"provider preflight failed with HTTP {exc.code}: {body}".strip()
    except Exception as exc:
        return False, f"provider preflight failed: {exc}"


def _future_record(
    future: concurrent.futures.Future[Any],
    *,
    task_id: str,
    config: ProcessingSDKCCConfig,
) -> dict[str, Any]:
    try:
        return future.result().to_dict()
    except Exception as exc:  # pragma: no cover - defensive batch bookkeeping
        return {
            "task_id": task_id,
            "dataset": config.dataset,
            "model": config.model,
            "status": "runner_exception",
            "success": False,
            "error": repr(exc),
        }


def _write_record(handle: Any, record: dict[str, Any]) -> None:
    handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    handle.flush()


def _record_cost_usd(record: dict[str, Any]) -> float:
    usage = record.get("usage") if isinstance(record.get("usage"), dict) else {}
    try:
        return float(usage.get("total_cost_usd") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _record_input_tokens(record: dict[str, Any]) -> int:
    usage = record.get("usage") if isinstance(record.get("usage"), dict) else {}
    token_usage = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}
    try:
        return int(token_usage.get("input_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _record_cache_read_tokens(record: dict[str, Any]) -> int:
    usage = record.get("usage") if isinstance(record.get("usage"), dict) else {}
    token_usage = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}
    try:
        return int(token_usage.get("cache_read_input_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _record_output_tokens(record: dict[str, Any]) -> int:
    usage = record.get("usage") if isinstance(record.get("usage"), dict) else {}
    token_usage = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}
    try:
        return int(token_usage.get("output_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _record_total_tokens(record: dict[str, Any]) -> int:
    return _record_input_tokens(record) + _record_output_tokens(record)


def _record_elapsed_sec(record: dict[str, Any]) -> float:
    try:
        return float(record.get("elapsed_sec") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def build_config(args: argparse.Namespace) -> ProcessingSDKCCConfig:
    overrides: dict[str, Any] = {}
    for arg_name, field_name in [
        ("model", "model"),
        ("fallback_model", "fallback_model"),
        ("api_url", "api_url"),
        ("api_key", "api_key"),
        ("input_path", "input_path"),
        ("output_prefix", "output_prefix"),
        ("trajectory_dir", "trajectory_dir"),
        ("effort", "effort"),
        ("max_turns", "max_turns"),
        ("subagent_max_turns", "subagent_max_turns"),
        ("repair_rounds", "repair_rounds"),
        ("task_timeout_sec", "task_timeout_sec"),
    ]:
        value = getattr(args, arg_name)
        if value is not None:
            overrides[field_name] = value
    if args.dry_run:
        overrides["dry_run"] = True
    if args.no_excel_recalc:
        overrides["excel_recalc"] = False
    return ProcessingSDKCCConfig.from_env(args.dataset, **overrides)


def resolve_tasks(args: argparse.Namespace) -> list[str]:
    selected: list[str] = []
    if args.tasks:
        selected.extend(args.tasks)
    if args.task_range:
        start, end = args.task_range
        if start > end:
            raise ValueError("--task-range START must be <= END")
        width = int(DATASET_PRESETS[args.dataset].get("task_id_width", 3))
        selected.extend(f"T{idx:0{width}d}" for idx in range(start, end + 1))
    if args.manifest:
        selected.extend(load_manifest_tasks(Path(args.manifest)))
    return list(dict.fromkeys(str(task) for task in selected if str(task).strip()))


def load_manifest_tasks(path: Path) -> list[str]:
    if path.suffix.lower() == ".jsonl":
        rows = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return _task_ids_from_manifest_data(rows)
    return _task_ids_from_manifest_data(json.loads(path.read_text(encoding="utf-8")))


def _task_ids_from_manifest_data(data: Any) -> list[str]:
    if isinstance(data, list):
        return [str(item.get("task_id", item)) if isinstance(item, dict) else str(item) for item in data]
    if isinstance(data, dict):
        if isinstance(data.get("records"), list):
            return _task_ids_from_manifest_data(data["records"])
        if isinstance(data.get("task_ids"), list):
            return [str(item) for item in data["task_ids"]]
        selected = data.get("selected")
        if isinstance(selected, list):
            return _task_ids_from_manifest_data(selected)
    return []


def redacted_config(config: ProcessingSDKCCConfig) -> dict[str, Any]:
    payload = dataclasses.asdict(config)
    if payload.get("api_key"):
        payload["api_key"] = "<redacted>"
    return payload


def _default_batch_root(dataset: str) -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    return REPO_ROOT / "artifacts" / "processing_sdk_cc" / f"{dataset}_{stamp}"


def _float_env(name: str) -> float | None:
    value = os.getenv(name)
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _int_env(name: str) -> int | None:
    value = os.getenv(name)
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _bool_env(name: str, *, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


if __name__ == "__main__":
    main()
