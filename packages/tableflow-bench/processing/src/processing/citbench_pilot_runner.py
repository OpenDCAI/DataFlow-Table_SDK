from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

import pandas as pd

from .adapters import AgentAdapter, make_adapter, provider_fatal_reason
from .citbench_dataset import (
    CITBENCH_PROMPT_CONTRACT,
    CITBenchCase,
    adapter_task_case,
    citbench_public_digest,
    stage_citbench_workspace,
)
from .contracts import AdapterRequest, BACKENDS, sdk_variant_contract
from .sheetcopilot_dataset import provider_extra_body_for_model
from .sheetcopilot_runner import sheetcopilot_backend_cli_version


RUN_SCHEMA = "tableflow.processing.citbench-pilot-run.v1"
ATTEMPT_SCHEMA = "tableflow.processing.citbench-pilot-attempt.v1"
PROMPT_CONTRACT = f"{CITBENCH_PROMPT_CONTRACT}+workspace-transport.v1"
IDENTITY_FIELDS = (
    "schema_version",
    "backend",
    "model",
    "base_url",
    "task_uids",
    "dataset_public_digest",
    "prompt_set_digest",
    "model_call_limit",
    "context_window",
    "timeout_sec",
    "provider_extra_body",
    "processing_source_digest",
    "cli_version",
    "sdk_variant",
    "sdk_runtime_env",
)


class CITBenchPilotRunError(RuntimeError):
    pass


def condition_root(run_root: str | Path, backend: str, model: str) -> Path:
    return Path(run_root).expanduser().resolve() / backend / _slug(model)


def plan_citbench_pilot_condition(
    cases: Iterable[CITBenchCase],
    *,
    backend: str,
    model: str,
    run_root: str | Path,
    sdk_variant: str = "original",
) -> dict[str, Any]:
    selected = list(cases)
    resolved_variant, _runtime_env = sdk_variant_contract(backend, sdk_variant)
    root = condition_root(run_root, backend, model)
    terminal = _terminal_attempts(root)
    pending = [case.uid for case in selected if case.uid not in terminal]
    return {
        "condition_root": str(root),
        "backend": backend,
        "model": model,
        "sdk_variant": resolved_variant,
        "task_count": len(selected),
        "completed_tasks": len(selected) - len(pending),
        "pending_tasks": pending,
        "paid_calls_started": False,
    }


def run_citbench_pilot_condition(
    cases: Iterable[CITBenchCase],
    *,
    backend: str,
    model: str,
    base_url: str,
    api_key: str,
    run_root: str | Path,
    workers: int = 1,
    timeout_sec: int = 1200,
    model_call_limit: int = 50,
    context_window: int = 200000,
    max_new_tasks: int | None = None,
    sdk_variant: str = "original",
    retry_infrastructure: bool = False,
    adapter: AgentAdapter | None = None,
) -> dict[str, Any]:
    selected = list(cases)
    if not selected or backend not in BACKENDS:
        raise ValueError("A valid backend and a non-empty task selection are required")
    if min(workers, timeout_sec, model_call_limit, context_window) < 1:
        raise ValueError("workers, timeout, call limit, and context window must be positive")
    if max_new_tasks is not None and max_new_tasks < 1:
        raise ValueError("max_new_tasks must be positive")
    resolved_variant, runtime_env = sdk_variant_contract(backend, sdk_variant)
    if adapter is None and backend == "our" and not model.casefold().startswith("claude"):
        raise CITBenchPilotRunError(
            "Original Our Processing uses Claude Agent SDK for its main orchestrator; "
            "a non-Claude model is not a valid original-SDK capability condition."
        )
    root = condition_root(run_root, backend, model)
    root.mkdir(parents=True, exist_ok=True)
    manifest = _build_manifest(
        selected,
        backend=backend,
        model=model,
        base_url=base_url,
        run_root=Path(run_root).expanduser().resolve(),
        timeout_sec=timeout_sec,
        model_call_limit=model_call_limit,
        context_window=context_window,
        sdk_variant=resolved_variant,
        runtime_env=runtime_env,
    )
    manifest_path = root / "manifest.json"
    existing = _read_json(manifest_path) if manifest_path.is_file() else None
    if existing:
        changed = [name for name in IDENTITY_FIELDS if existing.get(name) != manifest.get(name)]
        if changed:
            raise CITBenchPilotRunError(
                "Cannot resume because the generation contract changed: " + ", ".join(changed)
            )
        manifest["created_at"] = existing.get("created_at")
        manifest["resumed_at"] = _now()
    elif any(root.iterdir()):
        raise CITBenchPilotRunError(f"Condition has files without a manifest: {root}")
    _write_json(manifest_path, manifest)
    _assert_no_uncommitted_attempts(root)

    attempts = _read_attempts(root)
    terminal = _terminal_attempts(root)
    infrastructure = {
        str(row["task_uid"])
        for row in attempts
        if row.get("status") == "infra_failure" and str(row["task_uid"]) not in terminal
    }
    if infrastructure and not retry_infrastructure:
        raise CITBenchPilotRunError(
            "Previous infrastructure failures require explicit retry_infrastructure=True: "
            + ", ".join(sorted(infrastructure))
        )
    pending = [case for case in selected if case.uid not in terminal]
    if max_new_tasks is not None:
        pending = pending[:max_new_tasks]
    execution_adapter = adapter or make_adapter(backend)
    halt = threading.Event()

    def execute(case: CITBenchCase) -> None:
        if halt.is_set():
            return
        previous = [row for row in _read_attempts(root) if row.get("task_uid") == case.uid]
        number = max((int(row.get("attempt") or 0) for row in previous), default=0) + 1
        attempt_root = root / "work" / case.opaque_id / f"attempt_{number:02d}"
        workspace = stage_citbench_workspace(case, attempt_root / "workspace")
        prompt = render_citbench_cli_prompt(case, workspace)
        started = _now()
        outcome = execution_adapter.run(
            AdapterRequest(
                case=adapter_task_case(case),
                workspace=workspace,
                tool_bin=None,
                prompt=prompt,
                log_dir=attempt_root / "adapter_logs",
                model=model,
                base_url=base_url,
                api_key=api_key,
                timeout_sec=timeout_sec,
                context_window=context_window,
                model_call_limit=model_call_limit,
                module_objective=case.instruction,
                module_objective_contract="citbench_exact_frozen_target_en",
                prompt_contract=PROMPT_CONTRACT,
                provider_extra_body=provider_extra_body_for_model(model),
                artifact_kind="csv",
                runtime_env=runtime_env,
            )
        )
        artifact: Path | None = None
        artifact_digest: str | None = None
        if outcome.status == "completed":
            candidate = Path(str(outcome.output_path or ""))
            if not _readable_csv(candidate):
                outcome.status = "agent_failure"
                outcome.output_path = None
                outcome.retryable = False
                outcome.error = "Adapter reported completion without a readable gt.csv"
            else:
                artifact = attempt_root / "artifact" / "gt.csv"
                artifact.parent.mkdir()
                shutil.copy2(candidate, artifact)
                artifact_digest = _sha256_file(artifact)
                published = root / "results" / case.uid / "gt.csv"
                published.parent.mkdir(parents=True, exist_ok=True)
                temporary = published.with_name(f".{published.name}.{uuid.uuid4().hex}.tmp")
                shutil.copy2(artifact, temporary)
                os.replace(temporary, published)
        record = {
            "schema_version": ATTEMPT_SCHEMA,
            "run_id": Path(run_root).name,
            "backend": backend,
            "model": model,
            "sdk_variant": resolved_variant,
            "task_uid": case.uid,
            "opaque_id": case.opaque_id,
            "attempt": number,
            "status": outcome.status,
            "retryable": outcome.retryable,
            "duration_sec": round(outcome.duration_sec, 3),
            "return_code": outcome.return_code,
            "error": outcome.error,
            "usage": asdict(outcome.usage),
            "artifact_path": str(artifact.relative_to(root)) if artifact else None,
            "artifact_sha256": artifact_digest,
            "prompt_sha256": _sha256_text(prompt),
            "objective_sha256": _sha256_text(case.instruction),
            "started_at": started,
            "finished_at": _now(),
            "metadata": outcome.metadata,
        }
        _write_json(attempt_root / "attempt.json", record)
        # One task-local diagnostic is not a provider-wide outage. Preserve
        # the failed attempt and continue independent cases; only a proven
        # fatal provider condition stops the paid batch.
        if outcome.status == "infra_failure" and provider_fatal_reason(
            str(outcome.error or "")
        ):
            halt.set()

    if workers == 1:
        for case in pending:
            execute(case)
            if halt.is_set():
                break
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(execute, case) for case in pending]
            for future in as_completed(futures):
                future.result()
                if halt.is_set():
                    for other in futures:
                        other.cancel()
                    break

    attempts = _read_attempts(root)
    terminal = _terminal_attempts(root)
    relevant = [row for row in attempts if row.get("task_uid") in {case.uid for case in selected}]
    usage = {
        key: sum(int((row.get("usage") or {}).get(key) or 0) for row in relevant)
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    }
    costs = [
        float((row.get("usage") or {}).get("reported_cost_usd"))
        for row in relevant
        if (row.get("usage") or {}).get("reported_cost_usd") is not None
    ]
    summary = {
        "schema_version": "tableflow.processing.citbench-pilot-summary.v1",
        "run_id": Path(run_root).name,
        "backend": backend,
        "model": model,
        "sdk_variant": resolved_variant,
        "task_count": len(selected),
        "scheduled_tasks": len(pending),
        "terminal_task_count": len(terminal),
        "pending_task_count": len(selected) - len(terminal),
        "terminal_status_counts": dict(Counter(row["status"] for row in terminal.values())),
        "attempt_count": len(relevant),
        "usage": usage,
        "reported_cost_usd": sum(costs) if costs else None,
        "halted_on_infrastructure_failure": halt.is_set(),
        "finished_at": _now(),
    }
    _write_json(root / "summary.json", summary)
    return summary


def render_citbench_cli_prompt(case: CITBenchCase, workspace: Any) -> str:
    mappings = "\n".join(
        f"- {path.name} is available at input/{path.name}."
        for path in workspace.generation_inputs
    )
    return (
        f"{case.instruction}\n\n"
        "Workspace transport (does not change the task):\n"
        f"{mappings}\n"
        "- Save the final table exactly to output/gt.csv.\n"
        "- Do not read files outside this workspace and do not modify the input files.\n"
        "- Finish only after output/gt.csv is a readable CSV file."
    )


def _build_manifest(
    cases: list[CITBenchCase],
    *,
    backend: str,
    model: str,
    base_url: str,
    run_root: Path,
    timeout_sec: int,
    model_call_limit: int,
    context_window: int,
    sdk_variant: str,
    runtime_env: dict[str, str],
) -> dict[str, Any]:
    prompts = [render_citbench_cli_prompt(case, _PromptWorkspace(case)) for case in cases]
    return {
        "schema_version": RUN_SCHEMA,
        "run_id": run_root.name,
        "created_at": _now(),
        "backend": backend,
        "model": model,
        "base_url": _public_base_url(base_url),
        "task_uids": [case.uid for case in cases],
        "task_count": len(cases),
        "dataset_public_digest": citbench_public_digest(cases),
        "prompt_contract": PROMPT_CONTRACT,
        "prompt_set_digest": _sha256_text(json.dumps(prompts, ensure_ascii=False)),
        "model_call_limit": model_call_limit,
        "context_window": context_window,
        "timeout_sec": timeout_sec,
        "provider_extra_body": provider_extra_body_for_model(model),
        "processing_source_digest": _processing_source_digest(),
        "cli_version": sheetcopilot_backend_cli_version(backend),
        "sdk_variant": sdk_variant,
        "sdk_runtime_env": runtime_env,
        "oracle_files_staged": False,
        "official_paper_comparable": False,
    }


class _PromptWorkspace:
    def __init__(self, case: CITBenchCase) -> None:
        self.generation_inputs = tuple(Path(path.name) for path in case.input_paths)


def _terminal_attempts(root: Path) -> dict[str, dict[str, Any]]:
    terminal: dict[str, dict[str, Any]] = {}
    for row in _read_attempts(root):
        if row.get("status") not in {"completed", "agent_failure"}:
            continue
        uid = str(row.get("task_uid") or "")
        if uid in terminal:
            raise CITBenchPilotRunError(f"Multiple terminal outcomes for {uid}")
        terminal[uid] = row
    return terminal


def _read_attempts(root: Path) -> list[dict[str, Any]]:
    rows = []
    for path in sorted((root / "work").glob("*/attempt_*/attempt.json")):
        rows.append(_read_json(path))
    return rows


def _assert_no_uncommitted_attempts(root: Path) -> None:
    work = root / "work"
    if not work.is_dir():
        return
    incomplete = [
        path
        for path in work.glob("*/attempt_*")
        if path.is_dir() and not (path / "attempt.json").is_file()
    ]
    if incomplete:
        raise CITBenchPilotRunError(
            "Interrupted attempt found; refusing an automatic paid rerun: "
            + ", ".join(str(path.relative_to(root)) for path in incomplete[:5])
        )


def _processing_source_digest() -> str:
    project = Path(__file__).resolve().parents[5]
    paths = [
        Path(__file__).resolve(),
        Path(__file__).with_name("citbench_dataset.py"),
        Path(__file__).with_name("citbench_pilot.py"),
        Path(__file__).with_name("adapters.py"),
        Path(__file__).with_name("our_worker.py"),
    ]
    processing = project / "src" / "tableflow" / "processing"
    paths.extend(sorted(processing.rglob("*.py")))
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.relative_to(project).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _readable_csv(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        pd.read_csv(path, nrows=1)
        return True
    except Exception:
        return False


def _public_base_url(value: str) -> str:
    split = urlsplit(value)
    return urlunsplit((split.scheme, split.netloc, split.path.rstrip("/"), "", ""))


def _slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-.")
    if not slug:
        raise ValueError("Model name is empty")
    return slug


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise CITBenchPilotRunError(f"Expected JSON object: {path}")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)
