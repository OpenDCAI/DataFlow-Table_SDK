from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

import yaml
from openpyxl import load_workbook

from .adapters import AgentAdapter, make_adapter, provider_fatal_reason, resolve_cli
from .contracts import (
    AdapterOutcome,
    AdapterRequest,
    BACKENDS,
    PROMPT_TRANSPORT,
    sdk_variant_contract,
)
from .sheetcopilot_dataset import (
    SHEETCOPILOT_PROMPT_CONTRACT,
    SheetCopilotCase,
    adapter_task_case,
    provider_extra_body_for_model,
    render_sheetcopilot_cli_prompt,
    render_sheetcopilot_objective,
    sha256_file,
    sheetcopilot_public_digest,
    stage_sheetcopilot_workspace,
)
from .network_bootstrap import ensure_benchmark_network_route


RUN_SCHEMA = "tableflow.processing.sheetcopilot-run.v1"
ATTEMPT_SCHEMA = "tableflow.processing.sheetcopilot-attempt.v1"
SUMMARY_SCHEMA = "tableflow.processing.sheetcopilot-summary.v1"
TERMINAL_STATUSES = frozenset({"completed", "agent_failure"})
MINIMUM_CLI_VERSIONS = {"claude": (2, 1, 220), "codex": (0, 147, 0)}
BACKEND_DIRECTORY_NAMES = {
    "our": "our",
    "claude_code": "CC",
    "codex": "codex",
}
WINDOWS_SAFE_GENERATION_PATH_LIMIT = 240
IDENTITY_FIELDS = (
    "schema_version",
    "backend",
    "model",
    "base_url",
    "scope",
    "repeats",
    "task_uids",
    "dataset_public_digest",
    "prompt_contract",
    "prompt_set_digest",
    "module_objective_set_digest",
    "model_call_limit",
    "context_window",
    "timeout_sec",
    "provider_extra_body",
    "processing_source_digest",
    "sdk_source_root",
    "sdk_source_digest",
    "sdk_snapshot_id",
    "sdk_snapshot_tree_digest",
    "cli_version",
    "sdk_variant",
    "sdk_runtime_env",
)


class SheetCopilotRunError(RuntimeError):
    pass


def run_sheetcopilot_condition(
    cases: Iterable[SheetCopilotCase],
    *,
    backend: str,
    model: str,
    base_url: str,
    api_key: str,
    run_root: str | Path,
    scope: str,
    repeats: int = 3,
    workers: int = 1,
    timeout_sec: int = 1800,
    model_call_limit: int = 50,
    max_api_failures_per_repeat: int = 2,
    context_window: int = 200000,
    resume: bool = True,
    max_new_valid_repeats: int | None = None,
    through_repeat: int | None = None,
    sdk_variant: str = "original",
    sdk_source_root: str | Path | None = None,
    adapter: AgentAdapter | None = None,
) -> dict[str, Any]:
    selected = list(cases)
    _validate_run_args(
        selected,
        backend=backend,
        repeats=repeats,
        workers=workers,
        timeout_sec=timeout_sec,
        model_call_limit=model_call_limit,
        max_api_failures=max_api_failures_per_repeat,
        context_window=context_window,
        max_new_valid_repeats=max_new_valid_repeats,
        through_repeat=through_repeat,
        sdk_variant=sdk_variant,
    )
    scheduled_through = through_repeat or repeats
    sdk_variant_contract(backend, sdk_variant)
    if adapter is None and backend == "our" and not model.casefold().startswith("claude"):
        raise SheetCopilotRunError(
            "Original Our Processing uses Claude Agent SDK for its main orchestrator; "
            "a non-Claude model is not a valid original-SDK capability condition."
        )
    manifest = initialize_sheetcopilot_condition(
        selected,
        backend=backend,
        model=model,
        base_url=base_url,
        run_root=run_root,
        scope=scope,
        repeats=repeats,
        workers=workers,
        timeout_sec=timeout_sec,
        model_call_limit=model_call_limit,
        max_api_failures_per_repeat=max_api_failures_per_repeat,
        context_window=context_window,
        resume=resume,
        sdk_variant=sdk_variant,
        sdk_source_root=sdk_source_root,
    )
    condition_root = sheetcopilot_condition_root(run_root, backend, model)
    records_path = condition_root / "records.jsonl"
    sdk_runtime_env = dict(manifest.get("sdk_runtime_env") or {})

    quarantined_reruns = _pending_rerun_keys(condition_root)
    retry_pending = os.getenv("TABLEFLOW_RETRY_PENDING_RERUN", "").strip() == "1"
    # Interrupted directories remain quarantined evidence even when an
    # operator explicitly authorizes a fresh infra attempt.  The new attempt
    # receives the next infra_NN identity; no prior record or partial folder is
    # overwritten.
    _assert_no_uncommitted_attempts(condition_root, quarantined_reruns)
    existing_records = read_sheetcopilot_records(condition_root)
    terminal = _terminal_records(existing_records)
    # Any prior non-terminal provider/infrastructure attempt is quarantined for
    # later diagnosis. It must not block unrelated tasks or trigger a paid
    # automatic replay during a continuation run.
    if retry_pending:
        pending_rerun: set[tuple[str, int]] = set()
        # The environment switch is the explicit operator authorization.  It
        # disables only the paid-retry refusal for non-terminal attempts; all
        # terminal outcomes remain immutable and unscheduled.
    else:
        pending_rerun = set(quarantined_reruns)
        _assert_no_automatic_paid_retry(existing_records, terminal, pending_rerun)
    _repair_published_artifacts(condition_root, terminal)
    pending_repeats = {case.uid: [] for case in selected}
    remaining_budget = max_new_valid_repeats
    for repeat in range(1, scheduled_through + 1):
        for case in selected:
            if (case.uid, repeat) in terminal or (case.uid, repeat) in pending_rerun:
                continue
            if remaining_budget is not None and remaining_budget <= 0:
                continue
            pending_repeats[case.uid].append(repeat)
            if remaining_budget is not None:
                remaining_budget -= 1
    pending_by_case = [
        (case, pending_repeats[case.uid])
        for case in selected
        if pending_repeats[case.uid]
    ]

    selected_uids = {case.uid for case in selected}
    record_lock = threading.Lock()
    halt_event = threading.Event()
    halt: dict[str, str] = {}
    execution_adapter = adapter or make_adapter(backend)
    batch_admitted = time.monotonic()

    def execute(item: tuple[SheetCopilotCase, list[int]]) -> None:
        case, pending_repeats = item
        for repeat in pending_repeats:
            if halt_event.is_set():
                return
            outcome_records = _run_valid_repeat(
                case,
                repeat=repeat,
                adapter=execution_adapter,
                condition_root=condition_root,
                backend=backend,
                model=model,
                base_url=base_url,
                api_key=api_key,
                timeout_sec=timeout_sec,
                model_call_limit=model_call_limit,
                max_api_failures=max_api_failures_per_repeat,
                context_window=context_window,
                sdk_runtime_env=sdk_runtime_env,
                prior_records=existing_records,
                records_path=records_path,
                record_lock=record_lock,
                admission_queue_sec=time.monotonic() - batch_admitted,
            )
            for record in outcome_records:
                if record.get("status") != "infra_failure":
                    continue
                reason = provider_fatal_reason(str(record.get("error") or ""))
                if reason:
                    halt.update(
                        reason=reason,
                        task_uid=case.uid,
                        repeat=str(repeat),
                    )
                    halt_event.set()
                    return
                # A task-local SDK diagnosis is not evidence that the provider
                # or every remaining task is unavailable. Keep the failed
                # task record and continue the batch. Only a proven harness
                # invariant failure is a non-provider global stop.
                if str(record.get("failure_class") or "") == "harness_failure":
                    halt.update(
                        reason="harness_failure",
                        task_uid=case.uid,
                        repeat=str(repeat),
                    )
                    halt_event.set()
                    return
            if outcome_records and not any(
                bool(record.get("valid_repeat")) for record in outcome_records
            ):
                # Exhausted retryable provider failures are a batch-wide
                # availability signal. A non-retryable task-local diagnostic
                # is already preserved above and must not suppress later
                # independent tasks.
                if all(
                    str(record.get("failure_class") or "") == "api_failure"
                    for record in outcome_records
                ):
                    halt.update(
                        reason="api_failures_exhausted",
                        task_uid=case.uid,
                        repeat=str(repeat),
                    )
                    halt_event.set()
                return

    if workers == 1:
        for item in pending_by_case:
            execute(item)
            if halt_event.is_set():
                break
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(execute, item) for item in pending_by_case]
            for future in as_completed(futures):
                future.result()
                if halt_event.is_set():
                    for pending in futures:
                        pending.cancel()
                    break

    all_records = read_sheetcopilot_records(condition_root)
    terminal = {
        key: value
        for key, value in _terminal_records(all_records).items()
        if key[0] in selected_uids
    }
    _write_task_logs(condition_root, selected, terminal, repeats)
    summary = _condition_summary(
        manifest,
        all_records,
        terminal,
        scheduled=sum(len(item[1]) for item in pending_by_case),
        scheduled_through=scheduled_through,
        halt=halt or None,
    )
    _write_json(condition_root / "summary.json", summary)
    if halt:
        _write_json(
            condition_root / "halt.json",
            {**halt, "schema_version": "tableflow.processing.sheetcopilot-halt.v1", "at": _now()},
        )
    else:
        (condition_root / "halt.json").unlink(missing_ok=True)
    return summary


def initialize_sheetcopilot_condition(
    cases: Iterable[SheetCopilotCase],
    *,
    backend: str,
    model: str,
    base_url: str,
    run_root: str | Path,
    scope: str,
    repeats: int = 3,
    workers: int = 1,
    timeout_sec: int = 1800,
    model_call_limit: int = 50,
    max_api_failures_per_repeat: int = 1,
    context_window: int = 200000,
    resume: bool = True,
    sdk_variant: str = "original",
    sdk_source_root: str | Path | None = None,
) -> dict[str, Any]:
    """Create or verify a generation manifest without starting a paid call."""

    selected = list(cases)
    _validate_run_args(
        selected,
        backend=backend,
        repeats=repeats,
        workers=workers,
        timeout_sec=timeout_sec,
        model_call_limit=model_call_limit,
        max_api_failures=max_api_failures_per_repeat,
        context_window=context_window,
        max_new_valid_repeats=None,
        through_repeat=repeats,
        sdk_variant=sdk_variant,
    )
    resolved_variant, sdk_runtime_env = sdk_variant_contract(backend, sdk_variant)
    resolved_source_root = _resolve_sdk_source_root(
        backend=backend,
        sdk_variant=resolved_variant,
        sdk_source_root=sdk_source_root,
    )
    if resolved_source_root is not None:
        sdk_runtime_env["TABLEFLOW_PROCESSING_SDK_SOURCE_ROOT"] = str(
            resolved_source_root
        )
    network_route = ensure_benchmark_network_route(base_url)
    root = Path(run_root).expanduser().resolve()
    condition_root = sheetcopilot_condition_root(root, backend, model)
    _assert_generation_path_budget(condition_root, selected, repeats)
    condition_root.mkdir(parents=True, exist_ok=True)
    manifest_path = condition_root / "manifest.json"
    manifest = _build_manifest(
        selected,
        run_root=root,
        backend=backend,
        model=model,
        base_url=base_url,
        scope=scope,
        repeats=repeats,
        workers=workers,
        timeout_sec=timeout_sec,
        model_call_limit=model_call_limit,
        max_api_failures=max_api_failures_per_repeat,
        context_window=context_window,
        sdk_variant=resolved_variant,
        sdk_runtime_env=sdk_runtime_env,
        sdk_source_root=resolved_source_root,
    )
    manifest["network_route"] = network_route
    cli_version = manifest.get("cli_version")
    if isinstance(cli_version, dict) and not cli_version.get("ok"):
        raise SheetCopilotRunError(
            f"{backend} CLI preflight failed: "
            f"{cli_version.get('error') or cli_version.get('raw')}"
        )
    existing_manifest = _read_json(manifest_path)
    if existing_manifest:
        if not resume:
            raise FileExistsError(
                f"Condition already exists; choose another run id: {condition_root}"
            )
        _verify_resume(existing_manifest, manifest)
        manifest["created_at"] = existing_manifest.get("created_at")
        manifest["resumed_at"] = _now()
    elif any(condition_root.iterdir()):
        raise SheetCopilotRunError(
            f"Condition directory contains files without a manifest: {condition_root}"
        )
    _write_json(manifest_path, manifest)
    return manifest


def plan_sheetcopilot_condition(
    cases: Iterable[SheetCopilotCase],
    *,
    backend: str,
    model: str,
    run_root: str | Path,
    repeats: int = 3,
    through_repeat: int | None = None,
    sdk_variant: str = "original",
    sdk_source_root: str | Path | None = None,
) -> dict[str, Any]:
    selected = list(cases)
    scheduled_through = through_repeat or repeats
    resolved_variant, _runtime_env = sdk_variant_contract(backend, sdk_variant)
    resolved_source_root = _resolve_sdk_source_root(
        backend=backend,
        sdk_variant=resolved_variant,
        sdk_source_root=sdk_source_root,
    )
    if not 1 <= scheduled_through <= repeats:
        raise ValueError("through_repeat must be between 1 and repeats")
    condition_root = sheetcopilot_condition_root(run_root, backend, model)
    records = read_sheetcopilot_records(condition_root)
    terminal = _terminal_records(records)
    expected = {
        (case.uid, repeat)
        for case in selected
        for repeat in range(1, scheduled_through + 1)
    }
    done = expected.intersection(terminal)
    invalid = [
        record
        for record in records
        if (str(record.get("task_uid")), int(record.get("repeat") or 0)) in expected
        and not record.get("valid_repeat")
    ]
    unresolved_invalid = [
        record
        for record in invalid
        if (
            str(record.get("task_uid") or ""),
            int(record.get("repeat") or 0),
        )
        not in terminal
    ]
    return {
        "condition_root": str(condition_root),
        "backend": backend,
        "model": model,
        "task_count": len(selected),
        "repeats": repeats,
        "through_repeat": scheduled_through,
        "sdk_variant": resolved_variant,
        "sdk_source_root": (
            str(resolved_source_root) if resolved_source_root is not None else None
        ),
        "expected_valid_repeats": len(expected),
        "completed_valid_repeats": len(done),
        "pending_valid_repeats": len(expected - done),
        "excluded_infrastructure_attempts": len(invalid),
        "automatic_paid_retry_blocked": bool(unresolved_invalid),
        "paid_calls_started": False,
    }


def read_sheetcopilot_records(condition_root: str | Path) -> list[dict[str, Any]]:
    root = Path(condition_root)
    records: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    logs_root = root / "work"
    if logs_root.is_dir():
        for path in sorted(logs_root.glob("*/repeat_*/infra_*/attempt.json")):
            value = _read_json(path)
            if not value:
                continue
            key = _attempt_key(value)
            if key in seen:
                raise SheetCopilotRunError(f"Duplicate attempt record: {key}")
            seen.add(key)
            records.append(value)
    records.sort(
        key=lambda row: (
            str(row.get("task_uid") or ""),
            int(row.get("repeat") or 0),
            int(row.get("infra_attempt") or 0),
        )
    )
    return records


def _pending_rerun_keys(condition_root: Path) -> set[tuple[str, int]]:
    """Read explicit operator quarantine entries without treating them as answers."""
    path = condition_root / "pending_rerun.json"
    if not path.is_file():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    entries = payload.get("tasks", []) if isinstance(payload, dict) else []
    result = set()
    for item in entries:
        if isinstance(item, dict) and item.get("task_uid"):
            result.add((str(item["task_uid"]), int(item.get("repeat", 1))))
    return result


def _assert_no_uncommitted_attempts(condition_root: Path, pending_rerun: set[tuple[str, int]] | None = None) -> None:
    work_root = condition_root / "work"
    if not work_root.is_dir():
        return
    incomplete = [
        path
        for path in work_root.glob("*/repeat_*/infra_*")
        if path.is_dir() and not (path / "attempt.json").is_file()
    ]
    if pending_rerun:
        incomplete = [p for p in incomplete if (p.parts[-3], int(p.parts[-2].split('_')[-1])) not in pending_rerun]
    if incomplete:
        sample = ", ".join(str(path.relative_to(condition_root)) for path in incomplete[:5])
        raise SheetCopilotRunError(
            "Found an interrupted attempt with no committed outcome. Refusing an "
            f"automatic paid rerun; inspect or archive it first: {sample}"
        )


def _assert_no_automatic_paid_retry(
    records: Iterable[dict[str, Any]],
    terminal: dict[tuple[str, int], dict[str, Any]],
    pending_rerun: set[tuple[str, int]] | None = None,
) -> None:
    pending_rerun = pending_rerun or set()
    unresolved = [
        record
        for record in records
        if not record.get("valid_repeat")
        and (str(record.get("task_uid") or ""), int(record.get("repeat") or 0)) not in pending_rerun
        and (str(record.get("task_uid") or ""), int(record.get("repeat") or 0)) not in terminal
    ]
    if not unresolved:
        return
    sample = ", ".join(
        f"{record.get('task_uid')}/repeat_{int(record.get('repeat') or 0):02d}"
        for record in unresolved[:5]
    )
    raise SheetCopilotRunError(
        "A prior infrastructure/API attempt has no valid benchmark outcome. "
        "Refusing an automatic paid retry; keep the saved logs and inspect the "
        f"failure before explicitly authorizing another call: {sample}"
    )


def sheetcopilot_condition_root(
    run_root: str | Path,
    backend: str,
    model: str,
) -> Path:
    root = Path(run_root).expanduser().resolve()
    directory = BACKEND_DIRECTORY_NAMES.get(backend, backend)
    canonical = root / directory / _model_slug(model)
    legacy = root / backend / _model_slug(model)
    if canonical != legacy and not canonical.exists() and legacy.exists():
        return legacy
    return canonical


def _assert_generation_path_budget(
    condition_root: Path,
    cases: Iterable[SheetCopilotCase],
    repeats: int,
) -> None:
    if os.name != "nt":
        return
    candidates = [
        condition_root
        / "work"
        / case.opaque_id
        / f"repeat_{repeats:02d}"
        / "infra_99"
        / "r"
        / "a"
        / "2"
        / "workbook_semantic_transaction.json"
        for case in cases
    ]
    longest = max(candidates, key=lambda path: len(str(path)))
    if len(str(longest)) > WINDOWS_SAFE_GENERATION_PATH_LIMIT:
        raise SheetCopilotRunError(
            "SheetCopilot run path is too long for reliable Windows workbook "
            f"generation ({len(str(longest))} > "
            f"{WINDOWS_SAFE_GENERATION_PATH_LIMIT}). Shorten --run-id or "
            "--output-root before starting paid calls."
        )


def _run_valid_repeat(
    case: SheetCopilotCase,
    *,
    repeat: int,
    adapter: AgentAdapter,
    condition_root: Path,
    backend: str,
    model: str,
    base_url: str,
    api_key: str,
    timeout_sec: int,
    model_call_limit: int,
    max_api_failures: int,
    context_window: int,
    sdk_runtime_env: dict[str, str],
    prior_records: list[dict[str, Any]],
    records_path: Path,
    record_lock: threading.Lock,
    admission_queue_sec: float = 0.0,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    previous = [
        row
        for row in prior_records
        if row.get("task_uid") == case.uid and int(row.get("repeat") or 0) == repeat
    ]
    repeat_root = condition_root / "work" / case.opaque_id / f"repeat_{repeat:02d}"
    existing_numbers = [int(row.get("infra_attempt") or 0) for row in previous]
    if repeat_root.is_dir():
        for path in repeat_root.glob("infra_*"):
            match = re.fullmatch(r"infra_(\d+)", path.name)
            if match:
                existing_numbers.append(int(match.group(1)))
    start = max(existing_numbers, default=0) + 1
    prompt = render_sheetcopilot_cli_prompt(case)
    objective = render_sheetcopilot_objective(case)
    extra_body = provider_extra_body_for_model(model)

    for offset in range(max_api_failures):
        delivery_started = time.monotonic()
        delivery_started_at = _now()
        infra_attempt = start + offset
        attempt_root = repeat_root / f"infra_{infra_attempt:02d}"
        workspace = stage_sheetcopilot_workspace(case, attempt_root / "workspace")
        log_dir = attempt_root / "adapter_logs"
        started_at = _now()
        outcome = adapter.run(
            AdapterRequest(
                case=adapter_task_case(case),
                workspace=workspace,
                tool_bin=None,
                prompt=prompt,
                log_dir=log_dir,
                model=model,
                base_url=base_url,
                api_key=api_key,
                timeout_sec=timeout_sec,
                context_window=context_window,
                model_call_limit=model_call_limit,
                module_objective=objective,
                module_objective_contract=(
                    "sheetcopilot_public_context_task_and_readme_conventions"
                ),
                prompt_contract=SHEETCOPILOT_PROMPT_CONTRACT,
                provider_extra_body=extra_body,
                runtime_env={**sdk_runtime_env,
                             "DF_PROCESSING_RUNTIME_TIMING_DIR": str((log_dir / "runtime-timing").resolve())},
            )
        )
        normalized, classification = _normalize_outcome(outcome)
        artifact_path: Path | None = None
        artifact_sha256: str | None = None
        if normalized.status == "completed":
            candidate = Path(str(normalized.output_path or ""))
            if not _readable_workbook(candidate):
                normalized.status = "agent_failure"
                normalized.retryable = False
                normalized.output_path = None
                normalized.error = "Adapter reported completion without a readable workbook"
                classification = "invalid_output"
            else:
                artifact_path = attempt_root / "artifact.xlsx"
                shutil.copy2(candidate, artifact_path)
                artifact_sha256 = sha256_file(artifact_path)
        valid_repeat = normalized.status in TERMINAL_STATUSES
        record = {
            "schema_version": ATTEMPT_SCHEMA,
            "run_id": condition_root.parents[1].name,
            "backend": backend,
            "model": model,
            "prompt_contract": SHEETCOPILOT_PROMPT_CONTRACT,
            "task_uid": case.uid,
            "opaque_id": case.opaque_id,
            "sheet_name": case.sheet_name,
            "task_number": case.number,
            "categories": list(case.categories),
            "repeat": repeat,
            "infra_attempt": infra_attempt,
            "status": normalized.status,
            "valid_repeat": valid_repeat,
            "api_failure_excluded": classification == "api_failure",
            "failure_class": classification,
            "retryable": normalized.retryable,
            "duration_sec": round(normalized.duration_sec, 3),
            "return_code": normalized.return_code,
            "error": normalized.error,
            "usage": asdict(normalized.usage),
            "artifact_path": (
                str(artifact_path.relative_to(condition_root)) if artifact_path else None
            ),
            "artifact_sha256": artifact_sha256,
            "published_output_path": (
                str(_published_path(condition_root, case, repeat).relative_to(condition_root))
                if artifact_path
                else None
            ),
            "started_at": started_at,
            "finished_at": _now(),
            "metadata": {
                **normalized.metadata,
                "prompt_sha256": _sha256_text(prompt),
                "module_objective_sha256": _sha256_text(objective),
                "prompt_transport": PROMPT_TRANSPORT,
                "generation_case_fields": ["instruction", "opaque_id"],
                "oracle_fields_passed_to_generation": False,
                "sdk_runtime_env": sdk_runtime_env,
            },
        }
        _write_json_new(attempt_root / "attempt.json", record)
        with record_lock:
            with records_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        records.append(record)
        if artifact_path is not None:
            _publish_artifact(
                artifact_path,
                _published_path(condition_root, case, repeat),
                artifact_sha256 or "",
            )
        # Publication, not execution success or official grading, is delivery.
        # Keep the historical adapter duration untouched for old comparisons.
        delivery_finished = time.monotonic()
        adapter_timing = normalized.metadata.get("timing")
        _write_json_new(attempt_root / "delivery.json", {
            "schema_version": "tableflow.delivery-timing.v2",
            "started_at": delivery_started_at,
            "finished_at": _now(),
            "status": normalized.status,
            "delivered": artifact_path is not None,
            "wall_seconds": round(delivery_finished - delivery_started, 6),
            "adapter_seconds": normalized.duration_sec,
            "adapter_timing": adapter_timing,
            "provider_wait_seconds": (
                adapter_timing.get("provider_wait_seconds")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "provider_wait_wall_seconds": (
                adapter_timing.get("provider_wait_wall_seconds")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "provider_window_known": (
                adapter_timing.get("provider_window_known")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "provider_request_interval_clipped_count": (
                adapter_timing.get("provider_request_interval_clipped_count")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "adapter_non_request_seconds": (
                adapter_timing.get("adapter_non_request_seconds")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "agent_local_seconds": (
                adapter_timing.get("agent_local_seconds")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "provider_timing_complete": (
                adapter_timing.get("provider_timing_complete")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "provider_timing_unknown_reason": (
                adapter_timing.get("provider_timing_unknown_reason")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "excel_queue_seconds": (
                adapter_timing.get("excel_queue_seconds")
                if isinstance(adapter_timing, dict)
                else None
            ),
            "measurement_start": "worker_attempt_dispatch_before_staging",
            "measurement_end": "published_artifact_ready_or_attempt_failed",
            "includes_runtime_queue": True,
            "includes_batch_admission_queue": False,
            "batch_admission_queue_seconds": round(admission_queue_sec, 6),
            "wall_since_batch_admission_seconds": round(
                admission_queue_sec + delivery_finished - delivery_started, 6
            ) if offset == 0 else None,
            "includes_official_scoring": False,
            "runtime_timing_dir": "adapter_logs/runtime-timing",
        })
        if valid_repeat or not normalized.retryable:
            break
        if provider_fatal_reason(normalized.error or ""):
            break
    return records


def _normalize_outcome(outcome: AdapterOutcome) -> tuple[AdapterOutcome, str]:
    if outcome.status == "completed":
        return outcome, "completed"
    if outcome.status == "agent_failure":
        return outcome, "agent_failure"
    operational_status = str(
        (outcome.metadata or {}).get("operational_status") or ""
    )
    if operational_status in {
        "awaiting_recovery", "awaiting_rerun", "awaiting_diagnosis",
        "harness_failure",
    }:
        # Preserve the pause. A task-level paid retry is not equivalent to
        # resuming the interrupted workbook operation.
        outcome.retryable = False
        outcome.output_path = None
        return outcome, operational_status
    error = str(outcome.error or "")
    if error.startswith("Timed out after"):
        outcome.status = "infra_failure"
        outcome.retryable = False
        outcome.output_path = None
        outcome.metadata.update({"operational_status": "awaiting_diagnosis",
                                 "failure_origin": "unknown", "timeout_scope": "adapter_wall_clock"})
        return outcome, "awaiting_diagnosis"
    if outcome.retryable:
        return outcome, "api_failure"
    return outcome, "infrastructure_failure"


def _terminal_records(
    records: Iterable[dict[str, Any]],
) -> dict[tuple[str, int], dict[str, Any]]:
    terminal: dict[tuple[str, int], dict[str, Any]] = {}
    for record in records:
        if not record.get("valid_repeat"):
            continue
        key = (str(record.get("task_uid") or ""), int(record.get("repeat") or 0))
        if key in terminal:
            raise SheetCopilotRunError(f"Multiple valid outcomes for one repeat: {key}")
        terminal[key] = record
    return terminal


def _repair_published_artifacts(
    condition_root: Path,
    terminal: dict[tuple[str, int], dict[str, Any]],
) -> None:
    for record in terminal.values():
        if record.get("status") != "completed":
            continue
        artifact = condition_root / str(record.get("artifact_path") or "")
        output = condition_root / str(record.get("published_output_path") or "")
        expected = str(record.get("artifact_sha256") or "")
        if not artifact.is_file() or sha256_file(artifact) != expected:
            raise SheetCopilotRunError(
                f"Frozen attempt artifact is missing or changed: {artifact}"
            )
        _publish_artifact(artifact, output, expected)


def _publish_artifact(source: Path, target: Path, expected_sha256: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        if sha256_file(target) != expected_sha256:
            raise SheetCopilotRunError(f"Refusing to overwrite changed result: {target}")
        return
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    shutil.copy2(source, temporary)
    if sha256_file(temporary) != expected_sha256:
        temporary.unlink(missing_ok=True)
        raise SheetCopilotRunError(f"Artifact copy verification failed: {target}")
    os.replace(temporary, target)


def _write_task_logs(
    condition_root: Path,
    cases: list[SheetCopilotCase],
    terminal: dict[tuple[str, int], dict[str, Any]],
    repeats: int,
) -> None:
    for case in cases:
        task_root = condition_root / "results" / case.uid
        task_root.mkdir(parents=True, exist_ok=True)
        attempts = []
        for repeat in range(1, repeats + 1):
            record = terminal.get((case.uid, repeat))
            attempts.append(
                {
                    "repeat": repeat,
                    "status": record.get("status") if record else "incomplete",
                    "failure_class": record.get("failure_class") if record else None,
                    "action_count_comparable": False,
                }
            )
        value = {
            "schema_version": "tableflow.processing.sheetcopilot-task-log.v1",
            "task_uid": case.uid,
            "repeat_count": repeats,
            "attempts": attempts,
            "A50_A90": "not_comparable_for_generic_file-editing_agents",
        }
        (task_root / f"{case.uid}_log.yaml").write_text(
            yaml.safe_dump(value, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )


def _build_manifest(
    cases: list[SheetCopilotCase],
    *,
    run_root: Path,
    backend: str,
    model: str,
    base_url: str,
    scope: str,
    repeats: int,
    workers: int,
    timeout_sec: int,
    model_call_limit: int,
    max_api_failures: int,
    context_window: int,
    sdk_variant: str,
    sdk_runtime_env: dict[str, str],
    sdk_source_root: Path | None,
) -> dict[str, Any]:
    prompts = [render_sheetcopilot_cli_prompt(case) for case in cases]
    objectives = [render_sheetcopilot_objective(case) for case in cases]
    snapshot = _snapshot_metadata(sdk_source_root)
    return {
        "schema_version": RUN_SCHEMA,
        "run_id": run_root.name,
        "created_at": _now(),
        "backend": backend,
        "model": model,
        "base_url": _public_base_url(base_url),
        "scope": scope,
        "repeats": repeats,
        "workers": workers,
        "timeout_sec": timeout_sec,
        "model_call_limit": model_call_limit,
        "max_api_failures_per_repeat_per_invocation": max_api_failures,
        "context_window": context_window,
        "task_count": len(cases),
        "task_uids": [case.uid for case in cases],
        "dataset_public_digest": sheetcopilot_public_digest(cases),
        "prompt_contract": SHEETCOPILOT_PROMPT_CONTRACT,
        "prompt_transport": PROMPT_TRANSPORT,
        "prompt_set_digest": _string_set_digest(prompts),
        "module_objective_set_digest": _string_set_digest(objectives),
        "backend_input_contract": (
            "public_context_task_and_readme_conventions"
            if backend == "our"
            else "same_semantics_plus_workspace_paths"
        ),
        "provider_extra_body": provider_extra_body_for_model(model),
        "processing_source_digest": _sheetcopilot_harness_digest(),
        "sdk_source_root": str(sdk_source_root) if sdk_source_root is not None else None,
        "sdk_source_digest": (
            _selected_sdk_source_digest(sdk_source_root) if backend == "our" else None
        ),
        "sdk_snapshot_id": snapshot.get("snapshot_id"),
        "sdk_snapshot_tree_digest": snapshot.get("snapshot_tree_digest"),
        "cli_version": sheetcopilot_backend_cli_version(backend),
        "sdk_variant": sdk_variant,
        "sdk_runtime_env": sdk_runtime_env,
        "api_key_source": _api_key_source(),
        "oracle_files_staged": False,
        "atomic_actions_passed_to_generation": False,
        "runtime_task_paths_are_opaque": True,
    }


def _condition_summary(
    manifest: dict[str, Any],
    records: list[dict[str, Any]],
    terminal: dict[tuple[str, int], dict[str, Any]],
    *,
    scheduled: int,
    scheduled_through: int,
    halt: dict[str, str] | None,
) -> dict[str, Any]:
    expected = int(manifest["task_count"]) * int(manifest["repeats"])
    selected = set(manifest["task_uids"])
    relevant = [row for row in records if row.get("task_uid") in selected]
    valid = [row for row in terminal.values() if row.get("task_uid") in selected]
    return {
        "schema_version": SUMMARY_SCHEMA,
        "run_id": manifest["run_id"],
        "backend": manifest["backend"],
        "model": manifest["model"],
        "task_count": manifest["task_count"],
        "repeats": manifest["repeats"],
        "expected_valid_repeats": expected,
        "valid_repeat_count": len(valid),
        "pending_valid_repeats": expected - len(valid),
        "scheduled_valid_repeats": scheduled,
        "scheduled_through_repeat": scheduled_through,
        "sdk_variant": manifest["sdk_variant"],
        "valid_status_counts": dict(Counter(row["status"] for row in valid)),
        "excluded_api_failure_count": sum(
            bool(row.get("api_failure_excluded")) for row in relevant
        ),
        "total_provider_attempt_records": len(relevant),
        "halt": halt,
        "finished_at": _now(),
    }


def _validate_run_args(
    cases: list[SheetCopilotCase],
    *,
    backend: str,
    repeats: int,
    workers: int,
    timeout_sec: int,
    model_call_limit: int,
    max_api_failures: int,
    context_window: int,
    max_new_valid_repeats: int | None,
    through_repeat: int | None,
    sdk_variant: str,
) -> None:
    if not cases:
        raise ValueError("Task selection is empty")
    if backend not in BACKENDS:
        raise ValueError(f"Unknown backend: {backend}")
    if min(repeats, workers, timeout_sec, model_call_limit, max_api_failures) < 1:
        raise ValueError("repeat, worker, timeout, call limit, and retry values must be positive")
    if context_window < 1024:
        raise ValueError("context_window must be at least 1024")
    if max_new_valid_repeats is not None and max_new_valid_repeats < 1:
        raise ValueError("max_new_valid_repeats must be positive")
    if through_repeat is not None and not 1 <= through_repeat <= repeats:
        raise ValueError("through_repeat must be between 1 and repeats")
    sdk_variant_contract(backend, sdk_variant)


def _verify_resume(existing: dict[str, Any], current: dict[str, Any]) -> None:
    changed = [field for field in IDENTITY_FIELDS if existing.get(field) != current.get(field)]
    if os.getenv("TABLEFLOW_PENDING_CONTINUATION") == "1":
        changed = [field for field in changed if field != "processing_source_digest"]
    if changed:
        raise SheetCopilotRunError(
            "Cannot resume because the generation contract changed: " + ", ".join(changed)
        )


def _published_path(condition_root: Path, case: SheetCopilotCase, repeat: int) -> Path:
    return condition_root / "results" / case.uid / case.output_name(repeat)


def _readable_workbook(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        workbook = load_workbook(path, read_only=True, data_only=False)
        workbook.close()
        return True
    except Exception:
        return False


def _attempt_key(record: dict[str, Any]) -> tuple[str, int, int]:
    return (
        str(record.get("task_uid") or ""),
        int(record.get("repeat") or 0),
        int(record.get("infra_attempt") or 0),
    )


def _model_slug(model: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", model.strip()).strip("-.")
    if not slug:
        raise ValueError("Model name is empty")
    return slug


def _string_set_digest(values: list[str]) -> str:
    return _sha256_text(json.dumps(values, ensure_ascii=False, separators=(",", ":")))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _project_root() -> Path:
    # Frozen bundles have a different depth from packages/tableflow-bench.
    # Resolve the repository by a required file, not a guessed parent count.
    for parent in Path(__file__).resolve().parents:
        if (parent / "src/tableflow/core/openai_anthropic_proxy.py").is_file():
            return parent
    raise FileNotFoundError("Cannot resolve the shared provider adapter source")


def _processing_source_digest() -> str:
    package_root = Path(__file__).resolve().parent
    project_root = _project_root()
    generation_modules = (
        "adapters.py",
        "claude_chat_bridge.py",
        "codex_bridge.py",
        "contracts.py",
        "our_worker.py",
        "provider_proxy.py",
        "sheetcopilot_dataset.py",
        "sheetcopilot_runner.py",
    )
    paths = [package_root / name for name in generation_modules]
    processing_root = project_root / "src" / "tableflow" / "processing"
    if processing_root.is_dir():
        paths.extend(sorted(processing_root.rglob("*.py")))
    paths.append(
        project_root / "src" / "tableflow" / "core" / "openai_anthropic_proxy.py"
    )
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.relative_to(project_root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _selected_sdk_source_digest(source_root: Path | None) -> str:
    if source_root is None:
        return _processing_source_digest()
    paths = sorted((source_root / "tableflow" / "processing").rglob("*.py"))
    if not paths:
        raise FileNotFoundError(f"No Processing source files under {source_root}")
    proxy = source_root / "tableflow" / "core" / "openai_anthropic_proxy.py"
    if proxy.is_file():
        paths.append(proxy)
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.relative_to(source_root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _resolve_sdk_source_root(
    *,
    backend: str,
    sdk_variant: str,
    sdk_source_root: str | Path | None,
) -> Path | None:
    if sdk_source_root is None:
        if backend == "our" and sdk_variant == "snapshot":
            raise SheetCopilotRunError("sdk_variant=snapshot requires --sdk-source-root")
        return None
    if backend != "our" or sdk_variant != "snapshot":
        raise SheetCopilotRunError(
            "--sdk-source-root requires backend=our and sdk_variant=snapshot"
        )
    root = Path(sdk_source_root).expanduser().resolve()
    if not (root / "tableflow" / "processing").is_dir():
        raise SheetCopilotRunError(
            "SDK source root must contain tableflow/processing: " + str(root)
        )
    return root


def _snapshot_metadata(source_root: Path | None) -> dict[str, str | None]:
    if source_root is None:
        return {"snapshot_id": None, "snapshot_tree_digest": None}
    manifest = _read_json(source_root.parent / "BASELINE_MANIFEST.json") or {}
    tree = manifest.get("tree_before_manifest") or {}
    return {
        "snapshot_id": str(manifest.get("snapshot_id") or "") or None,
        "snapshot_tree_digest": str(tree.get("sha256_digest") or "") or None,
    }


def _sheetcopilot_harness_digest() -> str:
    package_root = Path(__file__).resolve().parent
    project_root = _project_root()
    paths = [
        package_root / name
        for name in (
            "adapters.py",
            "claude_chat_bridge.py",
            "codex_bridge.py",
            "contracts.py",
            "provider_proxy.py",
            "sheetcopilot_dataset.py",
            "sheetcopilot_runner.py",
        )
    ]
    paths.append(
        project_root / "src" / "tableflow" / "core" / "openai_anthropic_proxy.py"
    )
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.relative_to(project_root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def sheetcopilot_backend_cli_version(backend: str) -> dict[str, Any] | None:
    name = {"claude_code": "claude", "codex": "codex"}.get(backend)
    if name is None:
        return None
    try:
        executable = resolve_cli(name)
        result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        raw = (result.stdout or result.stderr).strip()
        parsed = _parse_cli_version(raw)
        minimum = MINIMUM_CLI_VERSIONS[name]
        return {
            "executable": executable,
            "raw": raw,
            "version": ".".join(str(value) for value in parsed) if parsed else None,
            "minimum": ".".join(str(value) for value in minimum),
            "ok": result.returncode == 0 and parsed is not None and parsed >= minimum,
            "exit_code": result.returncode,
            "error": None,
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _parse_cli_version(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?!\d)", value)
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _public_base_url(value: str) -> str:
    parsed = urlsplit(value.rstrip("/"))
    host = parsed.hostname or ""
    if parsed.port:
        host += f":{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path.rstrip("/"), "", ""))


def _api_key_source() -> str:
    for name in ("TABLEFLOW_BENCH_API_KEY", "DF_LAB_API_KEY", "DF_API_KEY"):
        if os.getenv(name):
            return name
    return "explicit_argument"


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _write_json_new(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, default=str)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SheetCopilotRunError(f"Cannot read JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise SheetCopilotRunError(f"Expected a JSON object: {path}")
    return value


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
