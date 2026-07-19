from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any


DEFAULT_MODEL = "openai/gpt-oss-120b"
MAX_PROVIDER_RPM = 200


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"expected an object in {path}")
    return data


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def validate_manifest(manifest: dict[str, Any]) -> None:
    rpm_limit = int(manifest.get("provider_rpm_limit", 180))
    if not 1 <= rpm_limit <= MAX_PROVIDER_RPM:
        raise ValueError(f"provider_rpm_limit must be between 1 and {MAX_PROVIDER_RPM}")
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


def build_benchmark_command(
    job: dict[str, Any],
    *,
    provider_rpm_limit: int,
    retry_tasks: list[str] | None = None,
    retry_output_root: str | None = None,
) -> list[str]:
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
        "--api-key",
        os.getenv("DF_LAB_API_KEY", ""),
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
        str(int(job.get("task_retries", 0))),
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


def run_cycle(manifest_path: Path) -> dict[str, Any]:
    manifest = _read_json(manifest_path)
    validate_manifest(manifest)
    if not os.getenv("DF_LAB_API_URL") or not os.getenv("DF_LAB_API_KEY"):
        raise RuntimeError("DF_LAB_API_URL and DF_LAB_API_KEY must be configured in the process environment")
    rpm_limit = int(manifest.get("provider_rpm_limit", 180))
    max_infra_retries = max(0, int(manifest.get("max_infrastructure_retries", 10)))
    cycle_root = Path(str(manifest.get("cycle_root") or manifest_path.parent))
    results: list[dict[str, Any]] = []

    # Provider jobs are deliberately serialized. Each job can saturate the
    # shared gateway through its own worker pool without multiplying RPM caps.
    for job in manifest["jobs"]:
        workdir = Path(str(job.get("workdir") or Path.cwd()))
        effective_job = dict(job)
        selected_tasks = select_scoreable_cohort(job, workdir=workdir)
        if selected_tasks is not None:
            if not selected_tasks:
                raise RuntimeError(f"job {job['name']} cohort selected no tasks")
            effective_job["tasks"] = selected_tasks
            effective_job.pop("limit", None)
        output_root = str(job["output_root"])
        command = build_benchmark_command(effective_job, provider_rpm_limit=rpm_limit)
        completed = subprocess.run(command, cwd=workdir, check=False)
        summary_path = workdir / _summary_path(job, output_root)
        summary = _read_json(summary_path) if summary_path.exists() else {}
        unresolved = unresolved_infrastructure_tasks(summary)
        retry_runs: list[dict[str, Any]] = []

        for retry_index in range(1, max_infra_retries + 1):
            if not unresolved:
                break
            retry_root = f"{output_root}_infra_retry_{retry_index:02d}"
            retry_command = build_benchmark_command(
                job,
                provider_rpm_limit=rpm_limit,
                retry_tasks=unresolved,
                retry_output_root=retry_root,
            )
            retry_completed = subprocess.run(retry_command, cwd=workdir, check=False)
            retry_summary_path = workdir / _summary_path(job, retry_root)
            retry_summary = _read_json(retry_summary_path) if retry_summary_path.exists() else {}
            unresolved = unresolved_infrastructure_tasks(retry_summary)
            retry_runs.append(
                {
                    "index": retry_index,
                    "returncode": retry_completed.returncode,
                    "output_root": retry_root,
                    "unresolved_infrastructure_tasks": unresolved,
                }
            )

        results.append(
            {
                "name": job["name"],
                "dataset": job["dataset"],
                "selected_task_count": len(selected_tasks) if selected_tasks is not None else None,
                "workdir": str(workdir),
                "output_root": output_root,
                "returncode": completed.returncode,
                "clean_contract_ok": _clean_contract_ok(summary),
                "offline_success": summary.get("offline_success"),
                "scored_task_count": summary.get("scored_task_count"),
                "unscored_task_count": summary.get("unscored_task_count"),
                "initial_unresolved_infrastructure_tasks": unresolved_infrastructure_tasks(summary),
                "final_unresolved_infrastructure_tasks": unresolved,
                "infrastructure_retry_runs": retry_runs,
            }
        )

    cycle_summary = {
        "schema_version": "dataflow.parallel_improvement_cycle.v1",
        "manifest": str(manifest_path),
        "provider_rpm_limit": rpm_limit,
        "provider_jobs_serialized": True,
        "runtime_oracle_policy": "public evidence only; Gold/evaluators are offline scorers",
        "jobs": results,
    }
    _write_json(cycle_root / "cycle_summary.json", cycle_summary)
    return cycle_summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run branch benchmark queues under one provider budget.")
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run_cycle(args.manifest), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
