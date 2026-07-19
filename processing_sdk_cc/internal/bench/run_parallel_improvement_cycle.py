from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import uuid


DEFAULT_MODEL = "openai/gpt-oss-120b"
MAX_PROVIDER_RPM = 200
STATE_SCHEMA_VERSION = "dataflow.parallel_improvement_cycle.state.v2"
SUMMARY_SCHEMA_VERSION = "dataflow.parallel_improvement_cycle.v2"

# These options define the clean-run contract, provider budget, task scope, or
# secret transport. Allowing extra_args to override them would make the cycle
# summary untrustworthy.
PROTECTED_EXTRA_ARGS = {
    "--api-key",
    "--base-url",
    "--dataset",
    "--dataset-root",
    "--fresh-online",
    "--limit",
    "--model",
    "--output-root",
    "--provider-rpm-limit",
    "--public-finalizer-mode",
    "--script-replay",
    "--script-replay-only",
    "--task-retries",
    "--tasks",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"expected an object in {path}")
    return data


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        temporary_path.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _append_jsonl(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _option_name(value: object) -> str:
    return str(value).split("=", 1)[0].strip()


def validate_manifest(manifest: dict[str, Any]) -> None:
    rpm_limit = int(manifest.get("provider_rpm_limit", 180))
    if not 1 <= rpm_limit <= MAX_PROVIDER_RPM:
        raise ValueError(f"provider_rpm_limit must be between 1 and {MAX_PROVIDER_RPM}")
    max_retries = int(manifest.get("max_infrastructure_retries", 10))
    if max_retries < 0:
        raise ValueError("max_infrastructure_retries must be non-negative")
    jobs = manifest.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("manifest.jobs must be a non-empty list")
    names: set[str] = set()
    for job in jobs:
        if not isinstance(job, dict):
            raise ValueError("each job must be an object")
        name = str(job.get("name") or "").strip()
        if not name or name in names:
            raise ValueError("each job needs a unique non-empty name")
        names.add(name)
        if not str(job.get("dataset") or "").strip():
            raise ValueError(f"job {name} is missing dataset")
        if not str(job.get("dataset_root") or "").strip():
            raise ValueError(f"job {name} is missing dataset_root")
        if not str(job.get("output_root") or "").strip():
            raise ValueError(f"job {name} is missing output_root")
        if "api_key" in job:
            raise ValueError(f"job {name} must receive API credentials from the environment")
        if int(job.get("task_retries", 0)) != 0:
            raise ValueError(f"job {name} task_retries must be 0; the cycle owns infrastructure retries")
        job_retries = int(job.get("max_infrastructure_retries", max_retries))
        if job_retries < 0:
            raise ValueError(f"job {name} max_infrastructure_retries must be non-negative")
        if int(job.get("max_workers", 50)) < 1 or int(job.get("sdk_concurrency", job.get("max_workers", 50))) < 1:
            raise ValueError(f"job {name} concurrency must be positive")
        extra_args = job.get("extra_args") or []
        if not isinstance(extra_args, list):
            raise ValueError(f"job {name} extra_args must be a list")
        protected = sorted(
            {
                _option_name(item)
                for item in extra_args
                if _option_name(item) in PROTECTED_EXTRA_ARGS
            }
        )
        if protected:
            raise ValueError(f"job {name} extra_args cannot override protected options: {', '.join(protected)}")


def build_benchmark_command(
    job: dict[str, Any],
    *,
    provider_rpm_limit: int,
    retry_tasks: list[str] | None = None,
    retry_output_root: str | None = None,
) -> list[str]:
    if not 1 <= int(provider_rpm_limit) <= MAX_PROVIDER_RPM:
        raise ValueError(f"provider_rpm_limit must be between 1 and {MAX_PROVIDER_RPM}")
    model = str(job.get("model") or DEFAULT_MODEL)
    command = [
        sys.executable,
        "-m",
        "processing_sdk_cc.internal.bench.run_benchmark_smoke",
        "--dataset",
        str(job["dataset"]),
        "--dataset-root",
        str(job["dataset_root"]),
        "--output-root",
        str(retry_output_root or job["output_root"]),
        "--model",
        model,
        "--analysis-model",
        model,
        "--fast-model",
        model,
        "--no-node-model-routing",
        "--base-url",
        os.getenv("DF_LAB_API_URL", ""),
        "--fresh-online",
        "--public-finalizer-mode",
        "contract_only",
        "--semantic-gate",
        "--repair-rounds",
        str(int(job.get("repair_rounds", 1))),
        "--no-explicit-subagent-prepass",
        "--incremental-execution",
        str(job.get("incremental_execution", "auto")),
        "--incremental-step-repairs",
        str(int(job.get("incremental_step_repairs", 2))),
        "--incremental-provider-retries",
        str(int(job.get("incremental_provider_retries", 9))),
        "--no-incremental-fast-steps",
        "--max-workers",
        str(int(job.get("max_workers", 50))),
        "--sdk-concurrency",
        str(int(job.get("sdk_concurrency", job.get("max_workers", 50)))),
        "--provider-rpm-limit",
        str(provider_rpm_limit),
        "--provider-timeout-sec",
        str(int(job.get("provider_timeout_sec", 180))),
        "--provider-task-timeout-sec",
        str(int(job.get("provider_task_timeout_sec", 1800))),
        "--provider-retries",
        str(int(job.get("provider_retries", 9))),
        "--provider-error-extra-attempts",
        str(int(job.get("provider_error_extra_attempts", 9))),
        "--task-retries",
        "0",
    ]
    if retry_tasks is not None:
        command.extend(["--tasks", *retry_tasks])
    elif job.get("tasks"):
        command.extend(["--tasks", *[str(item) for item in job["tasks"]]])
    elif int(job.get("limit", 0)) > 0:
        command.extend(["--limit", str(int(job["limit"]))])
    command.extend([str(item) for item in job.get("extra_args") or []])
    return command


def unresolved_infrastructure_tasks(summary: dict[str, Any]) -> list[str]:
    tasks = summary.get("unresolved_infrastructure_tasks") or []
    return sorted({str(item) for item in tasks if str(item).strip()})


def select_scoreable_cohort(job: dict[str, Any], *, workdir: Path) -> list[str] | None:
    cohort = job.get("cohort")
    if not isinstance(cohort, dict):
        return None
    dataset_root = Path(str(job["dataset_root"]))
    if not dataset_root.is_absolute():
        dataset_root = workdir / dataset_root
    require_raw = bool(cohort.get("require_raw_inputs", False))
    offline_files = [str(item) for item in cohort.get("require_offline_files") or []]
    selected: list[str] = []
    if not dataset_root.is_dir():
        raise FileNotFoundError(f"dataset root does not exist: {dataset_root}")
    for task_dir in sorted((item for item in dataset_root.iterdir() if item.is_dir()), key=lambda item: item.name):
        if require_raw:
            raw_dir = task_dir / "raw"
            if not raw_dir.is_dir() or not any(item.is_file() for item in raw_dir.rglob("*")):
                continue
        if any(not (task_dir / relative_path).is_file() for relative_path in offline_files):
            continue
        selected.append(task_dir.name)
    return selected


def _summary_path(job: dict[str, Any], output_root: str | Path) -> Path:
    return Path(output_root) / str(job["dataset"]) / "summary.json"


def _clean_contract_ok(summary: dict[str, Any]) -> bool:
    return all(
        [
            summary.get("generation_mode") == "fresh_online",
            summary.get("script_replay_enabled") is False,
            summary.get("script_replay_only") is False,
            summary.get("public_finalizer_mode") == "contract_only",
        ]
    )


def _summary_task_ids(summary: dict[str, Any]) -> list[str] | None:
    rows = summary.get("rows")
    if not isinstance(rows, list):
        return None
    task_ids = [str(row.get("task_id")) for row in rows if isinstance(row, dict) and row.get("task_id")]
    return sorted(set(task_ids))


def _summary_is_resumable(
    summary: dict[str, Any],
    *,
    dataset: str,
    expected_tasks: list[str] | None,
    expected_count: int | None,
) -> bool:
    if not _clean_contract_ok(summary) or str(summary.get("dataset") or "") != dataset:
        return False
    if expected_tasks is not None:
        expected = sorted(set(expected_tasks))
        task_ids = _summary_task_ids(summary)
        if task_ids is not None:
            return task_ids == expected
        return int(summary.get("task_count", -1)) == len(expected)
    if expected_count is not None:
        return int(summary.get("task_count", -1)) == expected_count
    return True


def _job_key(name: str) -> str:
    readable = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-.") or "job"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]
    return f"{readable[:64]}-{digest}"


def _load_job_state(path: Path, *, job: dict[str, Any], max_retries: int) -> dict[str, Any]:
    if path.exists():
        state = _read_json(path)
        if state.get("schema_version") == STATE_SCHEMA_VERSION and state.get("job_name") == job["name"]:
            if not isinstance(state.get("attempts"), list):
                state["attempts"] = []
            return state
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "job_name": job["name"],
        "dataset": job["dataset"],
        "max_infrastructure_retries": max_retries,
        "status": "pending",
        "current_attempt": None,
        "attempts": [],
        "updated_at": _utc_now(),
    }


def _write_cycle_state(cycle_root: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = _utc_now()
    _write_json(cycle_root / "cycle_state.json", state)


def _record_event(event_log: Path, *, run_id: str, event: str, **values: Any) -> None:
    _append_jsonl(
        event_log,
        {
            "schema_version": STATE_SCHEMA_VERSION,
            "timestamp": _utc_now(),
            "run_id": run_id,
            "event": event,
            **values,
        },
    )


def _attempt_scope(
    effective_job: dict[str, Any],
    *,
    retry_tasks: list[str] | None,
) -> tuple[list[str] | None, int | None]:
    if retry_tasks is not None:
        tasks = sorted(set(retry_tasks))
        return tasks, len(tasks)
    if effective_job.get("tasks"):
        tasks = sorted({str(item) for item in effective_job["tasks"]})
        return tasks, len(tasks)
    limit = int(effective_job.get("limit", 0))
    return (None, limit) if limit > 0 else (None, None)


def _read_attempt_summary(
    summary_path: Path,
    *,
    dataset: str,
    expected_tasks: list[str] | None,
    expected_count: int | None,
) -> tuple[dict[str, Any], bool]:
    if not summary_path.is_file():
        return {}, False
    try:
        summary = _read_json(summary_path)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}, False
    return summary, _summary_is_resumable(
        summary,
        dataset=dataset,
        expected_tasks=expected_tasks,
        expected_count=expected_count,
    )


def _run_or_resume_attempt(
    context: dict[str, Any],
    *,
    run_id: str,
    event_log: Path,
    provider_rpm_limit: int,
    attempt_index: int,
    retry_tasks: list[str] | None,
) -> dict[str, Any]:
    job = context["job"]
    effective_job = context["effective_job"]
    workdir = context["workdir"]
    output_root = str(job["output_root"])
    kind = "initial" if attempt_index == 0 else "infrastructure_retry"
    if attempt_index > 0:
        output_root = f"{output_root}_infra_retry_{attempt_index:02d}"
    summary_path = workdir / _summary_path(job, output_root)
    expected_tasks, expected_count = _attempt_scope(effective_job, retry_tasks=retry_tasks)
    summary, resumable = _read_attempt_summary(
        summary_path,
        dataset=str(job["dataset"]),
        expected_tasks=expected_tasks,
        expected_count=expected_count,
    )
    started_at = _utc_now()
    attempt = {
        "run_id": run_id,
        "attempt_index": attempt_index,
        "kind": kind,
        "status": "skipped_existing_clean_summary" if resumable else "running",
        "started_at": started_at,
        "finished_at": started_at if resumable else None,
        "output_root": output_root,
        "summary_path": str(summary_path),
        "requested_tasks": expected_tasks,
        "requested_task_count": expected_count,
        "returncode": None,
        "summary_resumable": resumable,
        "clean_contract_ok": _clean_contract_ok(summary),
        "unresolved_infrastructure_tasks": unresolved_infrastructure_tasks(summary) if resumable else None,
    }
    state = context["state"]
    state["status"] = "running"
    state["current_attempt"] = None if resumable else dict(attempt)
    state["attempts"].append(attempt)
    state["updated_at"] = _utc_now()
    _write_json(context["state_path"], state)
    _record_event(
        event_log,
        run_id=run_id,
        event="attempt_skipped" if resumable else "attempt_started",
        job_name=job["name"],
        attempt_index=attempt_index,
        kind=kind,
        output_root=output_root,
        requested_tasks=expected_tasks,
        requested_task_count=expected_count,
        reason="existing_clean_summary" if resumable else None,
    )
    if resumable:
        return {"summary": summary, "attempt": attempt, "provider_invoked": False}

    command = build_benchmark_command(
        effective_job,
        provider_rpm_limit=provider_rpm_limit,
        retry_tasks=retry_tasks,
        retry_output_root=output_root,
    )
    returncode: int | None = None
    error_type: str | None = None
    try:
        completed = subprocess.run(command, cwd=workdir, check=False)
        returncode = completed.returncode
    except KeyboardInterrupt:
        finished_at = _utc_now()
        attempt.update(status="interrupted", finished_at=finished_at)
        state["status"] = "interrupted"
        state["current_attempt"] = None
        state["updated_at"] = finished_at
        _write_json(context["state_path"], state)
        _record_event(
            event_log,
            run_id=run_id,
            event="attempt_interrupted",
            job_name=job["name"],
            attempt_index=attempt_index,
            kind=kind,
            output_root=output_root,
        )
        raise
    except OSError as exc:
        error_type = type(exc).__name__

    summary, resumable = _read_attempt_summary(
        summary_path,
        dataset=str(job["dataset"]),
        expected_tasks=expected_tasks,
        expected_count=expected_count,
    )
    unresolved = unresolved_infrastructure_tasks(summary) if resumable else None
    finished_at = _utc_now()
    attempt.update(
        status="completed" if resumable else "infrastructure_failed",
        finished_at=finished_at,
        returncode=returncode,
        error_type=error_type,
        summary_resumable=resumable,
        clean_contract_ok=_clean_contract_ok(summary),
        unresolved_infrastructure_tasks=unresolved,
    )
    state["status"] = "running" if resumable else "infrastructure_failed"
    state["current_attempt"] = None
    state["updated_at"] = finished_at
    _write_json(context["state_path"], state)
    _record_event(
        event_log,
        run_id=run_id,
        event="attempt_finished",
        job_name=job["name"],
        attempt_index=attempt_index,
        kind=kind,
        output_root=output_root,
        status=attempt["status"],
        returncode=returncode,
        error_type=error_type,
        summary_resumable=resumable,
        clean_contract_ok=attempt["clean_contract_ok"],
        unresolved_infrastructure_tasks=unresolved,
    )
    return {"summary": summary, "attempt": attempt, "provider_invoked": True}


def _needs_infrastructure_retry(context: dict[str, Any]) -> bool:
    outcome = context.get("latest_outcome") or {}
    attempt = outcome.get("attempt") or {}
    if not attempt.get("summary_resumable"):
        return True
    return bool(attempt.get("unresolved_infrastructure_tasks"))


def _apply_outcome(context: dict[str, Any], outcome: dict[str, Any]) -> None:
    context["latest_outcome"] = outcome
    context["provider_invocation_count"] += int(bool(outcome["provider_invoked"]))
    context["resumed_attempt_count"] += int(not outcome["provider_invoked"])
    if outcome["attempt"]["attempt_index"] == 0:
        context["initial_outcome"] = outcome
    else:
        context["retry_outcomes"].append(outcome)


def _make_job_result(context: dict[str, Any]) -> dict[str, Any]:
    job = context["job"]
    initial = context.get("initial_outcome") or {"summary": {}, "attempt": {}}
    latest = context.get("latest_outcome") or initial
    initial_summary = initial.get("summary") or {}
    latest_summary = latest.get("summary") or {}
    latest_attempt = latest.get("attempt") or {}
    initial_attempt = initial.get("attempt") or {}
    final_unresolved = latest_attempt.get("unresolved_infrastructure_tasks")
    infrastructure_complete = bool(latest_attempt.get("summary_resumable")) and not final_unresolved
    scored_count = initial_summary.get("scored_task_count")
    offline_success = initial_summary.get("offline_success")
    semantic_failure_count = None
    if isinstance(scored_count, int) and isinstance(offline_success, int):
        semantic_failure_count = max(0, scored_count - offline_success)
    retries = [dict(item["attempt"]) for item in context["retry_outcomes"]]
    result = {
        "name": job["name"],
        "dataset": job["dataset"],
        "status": "completed" if infrastructure_complete else "infrastructure_retries_exhausted",
        "selected_task_count": (
            len(context["selected_tasks"]) if context["selected_tasks"] is not None else None
        ),
        "workdir": str(context["workdir"]),
        "output_root": str(job["output_root"]),
        "state_path": str(context["state_path"]),
        "initial_attempt": dict(initial_attempt),
        "initial_summary_resumed": not bool(initial.get("provider_invoked")),
        "clean_contract_ok": bool(latest_attempt.get("clean_contract_ok")),
        "offline_success": offline_success,
        "scored_task_count": scored_count,
        "unscored_task_count": initial_summary.get("unscored_task_count"),
        "semantic_failure_count": semantic_failure_count,
        "initial_unresolved_infrastructure_tasks": unresolved_infrastructure_tasks(initial_summary),
        "final_unresolved_infrastructure_tasks": final_unresolved,
        "unresolved_infrastructure_scope_unknown": not bool(latest_attempt.get("summary_resumable")),
        "infrastructure_retry_runs": retries,
        "infrastructure_retries_used": len(retries),
        "max_infrastructure_retries": context["max_retries"],
        "provider_invocation_count": context["provider_invocation_count"],
        "resumed_attempt_count": context["resumed_attempt_count"],
        "latest_summary_path": latest_attempt.get("summary_path"),
        "latest_summary_offline_success": latest_summary.get("offline_success"),
    }
    state = context["state"]
    state.update(
        status=result["status"],
        current_attempt=None,
        final_unresolved_infrastructure_tasks=final_unresolved,
        unresolved_infrastructure_scope_unknown=result["unresolved_infrastructure_scope_unknown"],
        provider_invocation_count=context["provider_invocation_count"],
        resumed_attempt_count=context["resumed_attempt_count"],
        updated_at=_utc_now(),
    )
    _write_json(context["state_path"], state)
    return result


def run_cycle(manifest_path: Path) -> dict[str, Any]:
    manifest_path = manifest_path.resolve()
    manifest = _read_json(manifest_path)
    validate_manifest(manifest)
    if not os.getenv("DF_LAB_API_URL") or not os.getenv("DF_LAB_API_KEY"):
        raise RuntimeError("DF_LAB_API_URL and DF_LAB_API_KEY must be configured in the process environment")
    rpm_limit = int(manifest.get("provider_rpm_limit", 180))
    default_max_retries = int(manifest.get("max_infrastructure_retries", 10))
    cycle_root = Path(str(manifest.get("cycle_root") or manifest_path.parent))
    if not cycle_root.is_absolute():
        cycle_root = Path.cwd() / cycle_root
    cycle_root.mkdir(parents=True, exist_ok=True)
    event_log = cycle_root / "cycle_state.jsonl"
    run_id = uuid.uuid4().hex
    started_at = _utc_now()
    cycle_state = {
        "schema_version": STATE_SCHEMA_VERSION,
        "run_id": run_id,
        "status": "running",
        "manifest": str(manifest_path),
        "provider_rpm_limit": rpm_limit,
        "provider_jobs_serialized": True,
        "started_at": started_at,
    }
    _write_cycle_state(cycle_root, cycle_state)
    _record_event(
        event_log,
        run_id=run_id,
        event="cycle_started",
        manifest=str(manifest_path),
        provider_rpm_limit=rpm_limit,
        job_count=len(manifest["jobs"]),
    )

    contexts: list[dict[str, Any]] = []
    try:
        for job in manifest["jobs"]:
            workdir = Path(str(job.get("workdir") or Path.cwd())).resolve()
            effective_job = dict(job)
            selected_tasks = select_scoreable_cohort(job, workdir=workdir)
            if selected_tasks is not None:
                if not selected_tasks:
                    raise RuntimeError(f"job {job['name']} cohort selected no tasks")
                effective_job["tasks"] = selected_tasks
                effective_job.pop("limit", None)
            max_retries = int(job.get("max_infrastructure_retries", default_max_retries))
            state_path = cycle_root / "jobs" / _job_key(str(job["name"])) / "state.json"
            state = _load_job_state(state_path, job=job, max_retries=max_retries)
            if state.get("current_attempt"):
                _record_event(
                    event_log,
                    run_id=run_id,
                    event="stale_running_attempt_recovered",
                    job_name=job["name"],
                    previous_attempt=state.get("current_attempt"),
                )
                state["current_attempt"] = None
                state["status"] = "resuming"
                _write_json(state_path, state)
            contexts.append(
                {
                    "job": job,
                    "effective_job": effective_job,
                    "workdir": workdir,
                    "selected_tasks": selected_tasks,
                    "max_retries": max_retries,
                    "state_path": state_path,
                    "state": state,
                    "initial_outcome": None,
                    "latest_outcome": None,
                    "retry_outcomes": [],
                    "provider_invocation_count": 0,
                    "resumed_attempt_count": 0,
                }
            )

        # Initial attempts run once per job. Retry rounds then rotate across all
        # jobs, so one unstable dataset cannot consume the entire retry budget.
        for context in contexts:
            outcome = _run_or_resume_attempt(
                context,
                run_id=run_id,
                event_log=event_log,
                provider_rpm_limit=rpm_limit,
                attempt_index=0,
                retry_tasks=None,
            )
            _apply_outcome(context, outcome)

        for retry_index in range(1, max((item["max_retries"] for item in contexts), default=0) + 1):
            for context in contexts:
                if retry_index > context["max_retries"] or not _needs_infrastructure_retry(context):
                    continue
                latest_attempt = context["latest_outcome"]["attempt"]
                retry_tasks = (
                    list(latest_attempt["unresolved_infrastructure_tasks"])
                    if latest_attempt.get("summary_resumable")
                    else None
                )
                outcome = _run_or_resume_attempt(
                    context,
                    run_id=run_id,
                    event_log=event_log,
                    provider_rpm_limit=rpm_limit,
                    attempt_index=retry_index,
                    retry_tasks=retry_tasks,
                )
                _apply_outcome(context, outcome)

        results = [_make_job_result(context) for context in contexts]
        completed_jobs = sum(1 for result in results if result["status"] == "completed")
        provider_invocations = sum(int(result["provider_invocation_count"]) for result in results)
        resumed_attempts = sum(int(result["resumed_attempt_count"]) for result in results)
        status = "completed" if completed_jobs == len(results) else "completed_with_infrastructure_failures"
        completed_at = _utc_now()
        cycle_summary = {
            "schema_version": SUMMARY_SCHEMA_VERSION,
            "run_id": run_id,
            "status": status,
            "manifest": str(manifest_path),
            "cycle_root": str(cycle_root),
            "state_log": str(event_log),
            "started_at": started_at,
            "completed_at": completed_at,
            "provider_rpm_limit": rpm_limit,
            "provider_jobs_serialized": True,
            "job_internal_concurrency_enabled": True,
            "retry_policy": "round-robin infrastructure-only retries; semantic failures are never retried",
            "runtime_oracle_policy": "public evidence only; Gold/evaluators are offline scorers",
            "job_count": len(results),
            "completed_job_count": completed_jobs,
            "infrastructure_incomplete_job_count": len(results) - completed_jobs,
            "provider_invocation_count": provider_invocations,
            "resumed_attempt_count": resumed_attempts,
            "jobs": results,
        }
        _write_json(cycle_root / "cycle_summary.json", cycle_summary)
        cycle_state.update(status=status, completed_at=completed_at, cycle_summary=str(cycle_root / "cycle_summary.json"))
        _write_cycle_state(cycle_root, cycle_state)
        _record_event(
            event_log,
            run_id=run_id,
            event="cycle_finished",
            status=status,
            completed_job_count=completed_jobs,
            infrastructure_incomplete_job_count=len(results) - completed_jobs,
            provider_invocation_count=provider_invocations,
            resumed_attempt_count=resumed_attempts,
        )
        return cycle_summary
    except KeyboardInterrupt:
        cycle_state.update(status="interrupted", interrupted_at=_utc_now())
        _write_cycle_state(cycle_root, cycle_state)
        _record_event(event_log, run_id=run_id, event="cycle_interrupted")
        raise
    except Exception as exc:
        cycle_state.update(status="failed", failed_at=_utc_now(), error_type=type(exc).__name__)
        _write_cycle_state(cycle_root, cycle_state)
        _record_event(event_log, run_id=run_id, event="cycle_failed", error_type=type(exc).__name__)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Run resumable benchmark queues under one provider budget.")
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run_cycle(args.manifest), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
