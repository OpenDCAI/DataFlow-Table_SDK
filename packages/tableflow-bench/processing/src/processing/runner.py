from __future__ import annotations

import hashlib
import json
import os
import shutil
import shlex
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .adapters import AgentAdapter, make_adapter, provider_fatal_reason
from .contracts import (
    AdapterOutcome,
    AdapterRequest,
    AttemptRecord,
    BenchmarkCase,
    PROMPT_CONTRACT_VERSION,
    PROMPT_TRANSPORT,
    official_model_call_limit,
    render_public_prompt,
)
from .dataset import public_dataset_digest, stage_public_workspace
from .network_bootstrap import ensure_benchmark_network_route
from .sdk_source import selected_processing_source


RECORD_SCHEMA = "tableflow.processing.benchmark-attempt.v1"
MANIFEST_SCHEMA = "tableflow.processing.benchmark-run.v1"
TRANSIENT_PROVIDER_REASONS = frozenset({"provider_overloaded"})
IDENTITY_FIELDS = (
    "schema_version",
    "backend",
    "model",
    "base_url",
    "context_window",
    "model_call_limit",
    "timeout_sec",
    "max_infra_attempts",
    "prompt_contract",
    "prompt_transport",
    "cli_environment_contract",
    "prompt_source_sha256",
    "prompt_set_digest",
    "official_tool_sha256",
    "adapter_contract",
    "task_uids",
    "dataset_public_digest",
    "generation_implementation",
    "runtime_policy",
    "credit_rates",
)


def run_backend(
    cases: Iterable[BenchmarkCase],
    *,
    backend: str,
    model: str,
    base_url: str,
    api_key: str,
    run_root: str | Path,
    workers: int = 1,
    timeout_sec: int = 1800,
    max_infra_attempts: int = 3,
    context_window: int = 200000,
    resume: bool = True,
    adapter_contract: dict[str, Any] | None = None,
    cost_cap: float | None = None,
    cost_reserve: float = 0.0,
    runtime_env: dict[str, str] | None = None,
    credit_rates: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    selected = list(cases)
    runtime_env = dict(runtime_env or {})
    if cost_cap is not None and credit_rates is None:
        raise ValueError("A cost cap requires explicit credit_rates; no tariff is inferred")
    if credit_rates is not None:
        from .provider_proxy import TokenCostBudget
        TokenCostBudget(1, 'credits', *credit_rates)
    if not selected:
        raise ValueError("Task selection is empty")
    if workers < 1 or timeout_sec < 1 or max_infra_attempts < 1:
        raise ValueError("workers, timeout_sec, and max_infra_attempts must be positive")
    if context_window < 1024:
        raise ValueError("context_window must be at least 1024")
    if cost_cap is not None and cost_cap <= 0:
        raise ValueError("cost_cap must be positive when provided")
    if cost_reserve < 0 or (cost_cap is not None and cost_reserve >= cost_cap):
        raise ValueError("cost_reserve must be non-negative and smaller than cost_cap")
    network_route = ensure_benchmark_network_route(base_url)
    model_call_limits = {official_model_call_limit(case) for case in selected}
    if len(model_call_limits) != 1:
        raise ValueError(
            "Selected SpreadsheetBench 2 tasks use different model-call limits: "
            f"{sorted(model_call_limits)}"
        )
    model_call_limit = model_call_limits.pop()

    run_root = Path(run_root).expanduser().resolve()
    backend_root = run_root / backend
    backend_root.mkdir(parents=True, exist_ok=True)
    records_path = backend_root / "records.jsonl"
    manifest_path = backend_root / "manifest.json"
    manifest = {
        "schema_version": MANIFEST_SCHEMA,
        "run_id": run_root.name,
        "created_at": _now(),
        "backend": backend,
        "model": model,
        "base_url": base_url.rstrip("/"),
        "network_route": network_route,
        "context_window": context_window,
        "model_call_limit": model_call_limit,
        "workers": workers,
        "timeout_sec": timeout_sec,
        "max_infra_attempts": max_infra_attempts,
        "prompt_contract": PROMPT_CONTRACT_VERSION,
        "prompt_transport": PROMPT_TRANSPORT,
        "cli_environment_contract": "windows-cli-v1" if os.name == "nt" and backend != "our" else None,
        "prompt_source_sha256": _prompt_source_hashes(selected),
        "prompt_set_digest": _prompt_set_digest(selected),
        "official_tool_sha256": _official_tool_hashes(selected[0]),
        "adapter_contract": adapter_contract
        or {
            "factory": "tableflow_bench.processing.adapters.make_adapter",
            "backend": backend,
        },
        "backend_input_contract": (
            "public_dataset_instruction_only"
            if backend == "our"
            else "official_cli_instance_template"
        ),
        "task_count": len(selected),
        "task_uids": [case.uid for case in selected],
        "dataset_public_digest": public_dataset_digest(selected),
        "generation_implementation": _generation_implementation(backend),
        "runtime_policy": {key: value for key, value in runtime_env.items()
                           if key in {'DF_PROCESSING_ALLOW_PAID', 'DF_PROCESSING_BUDGET_LEDGER',
                                      'DF_PROCESSING_MAX_TOTAL_CREDITS', 'DF_PROCESSING_CREDIT_RATES',
                                      'DF_PROCESSING_PRECISE_QUERIES', 'DF_PROCESSING_SWE_PROVIDER_PROTOCOL'}},
        "credit_rates": list(credit_rates) if credit_rates is not None else None,
        "api_key_source": _api_key_source(),
        "oracle_files_staged": False,
        "runtime_task_paths_are_opaque": True,
    }
    existing_manifest = _read_json(manifest_path)
    if existing_manifest:
        if not resume:
            raise FileExistsError(
                f"Backend run already exists: {backend_root}; choose a new run id"
            )
        _verify_resume_contract(existing_manifest, manifest)
        manifest["created_at"] = (
            existing_manifest.get("created_at") or manifest["created_at"]
        )
        manifest["resumed_at"] = _now()
    elif records_path.exists():
        raise FileExistsError(f"Records exist without a manifest: {records_path}")
    _write_json(manifest_path, manifest)

    existing_records = read_records(records_path)
    budget_threshold = (
        None if cost_cap is None else max(0.0, cost_cap - cost_reserve)
    )
    existing_cost = estimate_records_cost(existing_records, credit_rates)
    if budget_threshold is not None and existing_cost >= budget_threshold:
        _write_json(
            backend_root / "budget_halt.json",
            {
                "schema_version": "tableflow.processing.budget-halt.v1",
                "status": "halted",
                "backend": backend,
                "model": model,
                "cost_cap": cost_cap,
                "cost_reserve": cost_reserve,
                "observed_cost": round(existing_cost, 6),
                "halted_at": _now(),
                "reason": "budget_cap_reached_before_resume",
            },
        )
        raise RuntimeError(
            f"Budget guard stopped {backend}: observed cost ${existing_cost:.4f} "
            f"reached the resume threshold ${budget_threshold:.4f}"
        )
    latest = _latest_by_task(existing_records)
    pending: list[tuple[BenchmarkCase, int, int]] = []
    for case in selected:
        prior = latest.get(case.uid)
        if prior is None:
            pending.append((case, 1, max_infra_attempts))
            continue
        status = str(prior.get("status") or "")
        if status in {"completed", "agent_failure"}:
            continue
        if status != "infra_failure":
            raise ValueError(
                f"Cannot resume {case.uid}: unknown attempt status {status!r}"
            )
        start_attempt = int(prior.get("attempt") or 0) + 1
        pending.append(
            (case, start_attempt, start_attempt + max_infra_attempts - 1)
        )

    adapter = make_adapter(backend)

    def execute(item: tuple[BenchmarkCase, int, int]) -> list[AttemptRecord]:
        case, start_attempt, max_attempt_number = item
        return _run_case(
            case,
            adapter=adapter,
            backend=backend,
            model=model,
            base_url=base_url,
            api_key=api_key,
            run_root=run_root,
            backend_root=backend_root,
            timeout_sec=timeout_sec,
            context_window=context_window,
            model_call_limit=model_call_limit,
            start_attempt=start_attempt,
            max_attempt_number=max_attempt_number,
            runtime_env=runtime_env,
        )

    def retain(attempts: list[AttemptRecord]) -> dict[str, str] | None:
        with records_path.open("a", encoding="utf-8") as handle:
            for attempt in attempts:
                handle.write(
                    json.dumps(
                        attempt.to_dict(), ensure_ascii=False, default=str
                    )
                    + "\n"
                )
            handle.flush()
        for attempt in attempts:
            reason = provider_fatal_reason(attempt.error or "")
            if _should_halt_provider(reason):
                return {"reason": reason, "task_uid": attempt.task_uid}
        if budget_threshold is not None:
            observed_cost = estimate_records_cost(read_records(records_path), credit_rates)
            if observed_cost >= budget_threshold:
                return {
                    "reason": "budget_cap_reached",
                    "task_uid": attempts[-1].task_uid if attempts else "",
                    "observed_cost": f"{observed_cost:.6f}",
                }
        return None

    provider_halt: dict[str, str] | None = None
    if workers == 1:
        # Strictly sequential scheduling prevents the next paid task from starting
        # before a provider halt from the current task has been observed.
        for item in pending:
            provider_halt = retain(execute(item))
            if provider_halt:
                break
    else:
        pool = ThreadPoolExecutor(max_workers=workers)
        futures = {pool.submit(execute, item): item[0].uid for item in pending}
        try:
            for future in as_completed(futures):
                provider_halt = retain(future.result())
                if provider_halt:
                    for pending_future in futures:
                        pending_future.cancel()
                    break
        finally:
            pool.shutdown(wait=True, cancel_futures=provider_halt is not None)

    if provider_halt:
        is_budget_halt = provider_halt.get("reason") == "budget_cap_reached"
        halt_path = backend_root / ("budget_halt.json" if is_budget_halt else "provider_halt.json")
        halt_report = {
            "schema_version": (
                "tableflow.processing.budget-halt.v1"
                if is_budget_halt
                else "tableflow.processing.provider-halt.v1"
            ),
            "status": "halted",
            "backend": backend,
            "model": model,
            "reason": provider_halt["reason"],
            "task_uid": provider_halt["task_uid"],
            "halted_at": _now(),
        }
        if is_budget_halt:
            halt_report.update(
                {
                    "cost_cap": cost_cap,
                    "cost_reserve": cost_reserve,
                    "observed_cost": float(provider_halt.get("observed_cost") or 0.0),
                }
            )
        _write_json(halt_path, halt_report)
        if is_budget_halt:
            raise RuntimeError(
                f"Budget guard stopped {backend} at observed cost "
                f"${float(provider_halt.get('observed_cost') or 0.0):.4f}; "
                "completed records are preserved for a later resume"
            )
        raise RuntimeError(
            f"Provider halted {backend}: {provider_halt['reason']}; "
            "fix credentials/quota and rerun the same command to resume"
        )
    (backend_root / "provider_halt.json").unlink(missing_ok=True)

    records = read_records(records_path)
    selected_uids = {case.uid for case in selected}
    latest = {
        uid: record
        for uid, record in _latest_by_task(records).items()
        if uid in selected_uids
    }
    summary = {
        "schema_version": "tableflow.processing.benchmark-summary.v1",
        "run_id": run_root.name,
        "backend": backend,
        "model": model,
        "model_call_limit": model_call_limit,
        "task_count": len(selected),
        "scheduled_task_count": len(pending),
        "resumed": bool(existing_manifest),
        "terminal_task_count": len(latest),
        "status_counts": dict(Counter(str(row.get("status")) for row in latest.values())),
        "attempt_count": sum(
            1 for row in records if str(row.get("task_uid") or "") in selected_uids
        ),
        "total_duration_sec": round(
            sum(
                float(row.get("duration_sec") or 0)
                for row in records
                if str(row.get("task_uid") or "") in selected_uids
            ),
            3,
        ),
        "finished_at": _now(),
    }
    _write_json(backend_root / "summary.json", summary)
    return summary


def read_records(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                rows.append(value)
    seen = {_record_key(row) for row in rows}
    work_root = path.parent / "work"
    if work_root.is_dir():
        for record_path in sorted(work_root.glob("*/attempt_*/record.json")):
            value = _read_json(record_path)
            if value and _record_key(value) not in seen:
                rows.append(value)
                seen.add(_record_key(value))
    rows.sort(
        key=lambda row: (
            str(row.get("started_at") or ""),
            int(row.get("attempt") or 0),
        )
    )
    return rows


def estimate_records_cost(rows: Iterable[dict[str, Any]], rates=None) -> float | None:
    """Apply the caller's tariff; an unpriced usage record has unknown cost."""
    if rates is None:
        return None

    total = 0.0
    for row in rows:
        usage = row.get("usage") or {}
        total += (
            float(usage.get("input_tokens") or 0) * rates[0]
            + float(usage.get("output_tokens") or 0) * rates[1]
            + float(usage.get("cache_read_tokens") or 0) * rates[2]
            + float(usage.get("cache_write_tokens") or 0) * rates[3]
        ) / 1_000_000
    return total


def _should_halt_provider(reason: str | None) -> bool:
    """Return whether a provider reason is terminal for the whole batch."""

    # Quota, authentication and routing failures stop paid generation.  A
    # provider-side CPU overload is a transient infrastructure condition; the
    # attempt retains its diagnostic and is retried after a cooldown instead.
    return bool(reason) and reason not in TRANSIENT_PROVIDER_REASONS


def _run_case(
    case: BenchmarkCase,
    *,
    adapter: AgentAdapter,
    backend: str,
    model: str,
    base_url: str,
    api_key: str,
    run_root: Path,
    backend_root: Path,
    timeout_sec: int,
    context_window: int,
    model_call_limit: int,
    start_attempt: int,
    max_attempt_number: int,
    runtime_env: dict[str, str] | None = None,
) -> list[AttemptRecord]:
    attempts: list[AttemptRecord] = []
    task_root = backend_root / "work" / case.opaque_id
    published_output = backend_root / "outputs" / case.category / case.official_output_name
    cli_prompt = render_public_prompt(case)
    for attempt_number in range(start_attempt, max_attempt_number + 1):
        attempt_root = task_root / f"attempt_{attempt_number:02d}"
        if attempt_root.exists():
            raise RuntimeError(
                "Refusing to overwrite an unrecorded benchmark attempt; "
                "preserve and adjudicate its logs/provider usage before resuming: "
                f"{attempt_root}"
            )
        workspace = stage_public_workspace(case, attempt_root / "workspace")
        tool_bin = _stage_official_tool_bin(case, attempt_root / "tool_bin")
        log_dir = attempt_root / "logs"
        started_at = _now()
        outcome = adapter.run(
            AdapterRequest(
                case=case,
                workspace=workspace,
                tool_bin=tool_bin,
                prompt=None if backend == "our" else cli_prompt,
                log_dir=log_dir,
                model=model,
                base_url=base_url,
                api_key=api_key,
                timeout_sec=timeout_sec,
                context_window=context_window,
                model_call_limit=model_call_limit,
                runtime_env=dict(runtime_env or {}),
            )
        )
        finished_at = _now()
        final_output: str | None = None
        if outcome.status == "completed" and outcome.output_path:
            published_output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(outcome.output_path, published_output)
            final_output = str(published_output)
        metadata = {
            **outcome.metadata,
            "public_prompt_sha256": hashlib.sha256(
                cli_prompt.encode("utf-8")
            ).hexdigest(),
            "prompt_transport": PROMPT_TRANSPORT,
        }
        failure_diagnostics = _failure_diagnostics(outcome)
        if failure_diagnostics is not None:
            metadata["failure_diagnostics"] = failure_diagnostics
        record = AttemptRecord(
            schema_version=RECORD_SCHEMA,
            run_id=run_root.name,
            backend=backend,
            model=model,
            prompt_contract=PROMPT_CONTRACT_VERSION,
            task_uid=case.uid,
            category=case.category,
            source_id=case.source_id,
            opaque_id=case.opaque_id,
            attempt=attempt_number,
            status=outcome.status,
            retryable=outcome.retryable,
            duration_sec=round(outcome.duration_sec, 3),
            output_path=final_output,
            usage=outcome.usage,
            return_code=outcome.return_code,
            error=outcome.error,
            started_at=started_at,
            finished_at=finished_at,
            metadata=metadata,
        )
        _write_json(attempt_root / "record.json", record.to_dict())
        attempts.append(record)
        provider_reason = provider_fatal_reason(outcome.error or "")
        if _should_halt_provider(provider_reason):
            break
        if provider_reason in TRANSIENT_PROVIDER_REASONS and attempt_number < max_attempt_number:
            # Give a gateway reporting server overload a full cooldown before
            # the next paid attempt.  No model call is made during this wait.
            time.sleep(60.0)
        if outcome.status != "infra_failure" or not outcome.retryable:
            break
    return attempts


def _verify_resume_contract(existing: dict[str, Any], current: dict[str, Any]) -> None:
    changed = [
        field
        for field in IDENTITY_FIELDS
        if existing.get(field) != current.get(field)
    ]
    if changed:
        raise ValueError(
            "Cannot resume because the benchmark contract changed: " + ", ".join(changed)
        )


def _generation_implementation(backend: str) -> dict[str, Any]:
    """Fingerprint actual source and behaviour-affecting runtime settings.

    The manifest records hashes, not environment contents/credentials. Old
    manifests lacking this evidence cannot be silently promoted to this run.
    """
    from .sheetcopilot_runner import _selected_sdk_source_digest
    selected_root = selected_processing_source() if backend == "our" else None
    source_root = str(selected_root) if selected_root is not None else ""
    sdk = _selected_sdk_source_digest(selected_root) if backend == "our" and selected_root else None
    if backend == "our" and sdk is None:
        import tableflow.processing
        resolved = Path(tableflow.processing.__file__).resolve().parents[2]
        sdk = _selected_sdk_source_digest(resolved)
    settings = {key: value for key, value in os.environ.items()
                if key.startswith("DF_PROCESSING_") and not any(
                    marker in key for marker in ("API_KEY", "SECRET", "ACCESS_TOKEN", "DEADLINE_MONOTONIC", "TIMING_PATH", "LOG_PATH"))}
    digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    package = Path(__file__).parent
    return {"sdk_source_digest": sdk, "runtime_policy_digest": digest,
            "bench_source": {name: hashlib.sha256((package / name).read_bytes()).hexdigest()
                             for name in ("runner.py", "adapters.py", "our_worker.py", "provider_proxy.py", "contracts.py")}}


def _failure_diagnostics(outcome: AdapterOutcome) -> dict[str, Any] | None:
    if outcome.status == "completed" and not outcome.metadata.get(
        "model_call_limit_reached"
    ):
        return None
    error = str(outcome.error or "")
    lowered_error = error.lower()
    provider_reason = provider_fatal_reason(error)
    operational_status = str(outcome.metadata.get("operational_status") or "")
    if operational_status:
        kind = operational_status
    elif provider_reason:
        kind = "provider_failure"
    elif outcome.metadata.get("model_call_limit_reached"):
        kind = "model_call_limit"
    elif "permissionerror" in lowered_error and "winerror 32" in lowered_error:
        kind = "workspace_file_lock"
    elif "processing done" in lowered_error and "success=false" in lowered_error:
        kind = "sdk_processing_failure"
    elif "timed out" in lowered_error:
        kind = "timeout"
    elif "no readable workbook" in lowered_error:
        kind = "no_readable_workbook"
    elif outcome.status == "agent_failure":
        kind = "agent_execution_failure"
    else:
        kind = "infrastructure_failure"
    paper_category, paper_basis = _paper_failure_mapping(kind)
    if operational_status in {
        "awaiting_recovery", "awaiting_rerun", "awaiting_diagnosis",
        "harness_failure",
    }:
        paper_disposition = "pending_not_scored"
    elif outcome.status == "completed":
        paper_disposition = "score_artifact"
    elif outcome.status == "agent_failure":
        paper_disposition = "score_zero"
    else:
        paper_disposition = "rerun_invalid_attempt"
    return {
        "kind": kind,
        "provider_reason": provider_reason,
        "artifact_produced": bool(outcome.output_path),
        "paper_scoring_disposition": paper_disposition,
        "paper_failure_category_if_unsuccessful": paper_category,
        "paper_failure_category_basis": paper_basis,
        "capability_analysis_candidate": outcome.status == "agent_failure",
        "operational_status": operational_status or None,
        "failure_origin": outcome.metadata.get("failure_origin"),
        "recovery_status": outcome.metadata.get("recovery_status"),
    }


def _paper_failure_mapping(kind: str) -> tuple[str | None, str]:
    if kind == "model_call_limit":
        return "Turn Limit Exceeded", "runtime_deterministic"
    if kind in {"no_readable_workbook", "workspace_file_lock"}:
        return "Format/Output Error", "runtime_deterministic"
    if kind in {"sdk_processing_failure", "agent_execution_failure"}:
        return "Other", "runtime_provisional"
    if kind == "timeout":
        return None, "requires_infrastructure_adjudication"
    return None, "external_interruption_not_in_paper_taxonomy"


def _latest_by_task(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        uid = str(row.get("task_uid") or "")
        if uid:
            latest[uid] = row
    return latest


def _record_key(row: dict[str, Any]) -> tuple[str, int]:
    return str(row.get("task_uid") or ""), int(row.get("attempt") or 0)


def record_provider_failure_reason(
    record: dict[str, Any],
    backend_root: Path,
) -> str | None:
    direct = provider_fatal_reason(str(record.get("error") or ""))
    if direct:
        return direct
    opaque_id = str(record.get("opaque_id") or "")
    attempt = int(record.get("attempt") or 0)
    if not opaque_id or attempt < 1:
        return None
    log_root = backend_root / "work" / opaque_id / f"attempt_{attempt:02d}" / "logs"
    for name in ("stdout.jsonl", "stderr.log", "sdk_result.json"):
        path = log_root / name
        if not path.is_file():
            continue
        try:
            reason = provider_fatal_reason(
                path.read_text(encoding="utf-8", errors="replace")
            )
        except OSError:
            continue
        if reason:
            return reason
    return None


def _api_key_source() -> str:
    for name in (
        "TABLEFLOW_BENCH_API_KEY",
        "DF_LAB_API_KEY",
        "DF_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        if os.getenv(name):
            return name
    return "explicit_argument"


def _stage_official_tool_bin(case: BenchmarkCase, root: Path) -> Path:
    """Expose the released view_xlsx/submit tools on Windows without editing them."""

    official_repo = case.category_root.parent.parent
    view_xlsx = official_repo / "SWE-agent" / "tools" / "view_xlsx" / "bin" / "view_xlsx"
    submit = official_repo / "SWE-agent" / "tools" / "submit" / "bin" / "submit"
    if not view_xlsx.is_file() or not submit.is_file():
        raise FileNotFoundError("Official SpreadsheetBench 2 tool bundle is incomplete")
    root.mkdir(parents=True, exist_ok=False)
    # Preserve the official implementation without exposing the dataset root.
    local_view = root / "view_xlsx_impl.py"
    shutil.copyfile(view_xlsx, local_view)
    cmd_header = "@echo off\r\nchcp 65001 >nul\r\n"
    python_path = str(sys.executable).replace("%", "%%")
    view_path = str(local_view).replace("%", "%%")
    (root / "view_xlsx.cmd").write_text(
        cmd_header + f'"{python_path}" "{view_path}" %*\r\n',
        encoding="utf-8",
    )
    (root / "submit.cmd").write_text(
        cmd_header + "echo ^<^<SWE_AGENT_SUBMISSION^>^>\r\n",
        encoding="utf-8",
    )
    (root / "python3.cmd").write_text(
        cmd_header + f'"{python_path}" %*\r\n',
        encoding="utf-8",
    )
    for name, script in {
        "view_xlsx": f'exec {shlex.quote(Path(sys.executable).as_posix())} {shlex.quote(local_view.as_posix())} "$@"\n',
        "python3": f'exec {shlex.quote(Path(sys.executable).as_posix())} "$@"\n',
        "submit": submit.read_text(encoding="utf-8"),
    }.items():
        target = root / name
        target.write_text("#!/bin/sh\n" + script, encoding="utf-8", newline="\n")
        target.chmod(0o755)
    bash_root = root.resolve().as_posix()
    if os.name == "nt" and len(bash_root) > 2 and bash_root[1] == ":":
        bash_root = "/" + bash_root[0].lower() + bash_root[2:]
    quoted_root = shlex.quote(bash_root)
    (root / "bash_env.sh").write_text(
        f'case ":$PATH:" in *:{quoted_root}:*) ;; *) export PATH={quoted_root}:"$PATH" ;; esac\n',
        encoding="utf-8", newline="\n",
    )
    return root


def _prompt_set_digest(cases: Iterable[BenchmarkCase]) -> str:
    payload = [
        {
            "task_uid": case.uid,
            "prompt_sha256": hashlib.sha256(
                render_public_prompt(case).encode("utf-8")
            ).hexdigest(),
        }
        for case in cases
    ]
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _prompt_source_hashes(cases: Iterable[BenchmarkCase]) -> dict[str, str]:
    selected = list(cases)
    result: dict[str, str] = {}
    for case in selected:
        name = (
            "visualisation.yaml"
            if case.category == "Visualization"
            else "spreadsheet.yaml"
        )
        if name in result:
            continue
        path = case.category_root.parent.parent / "SWE-agent" / "config" / name
        result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _official_tool_hashes(case: BenchmarkCase) -> dict[str, str]:
    root = case.category_root.parent.parent / "SWE-agent" / "tools"
    return {
        name: hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in {
            "view_xlsx": root / "view_xlsx" / "bin" / "view_xlsx",
            "submit": root / "submit" / "bin" / "submit",
        }.items()
    }


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
