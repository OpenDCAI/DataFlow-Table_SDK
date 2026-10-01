"""No-model preflight checks for local Spider 2.0 DBT resources."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .models import Spider2DbtTask


@dataclass
class Spider2DbtPreflightReport:
    """Auditable checks run before any model receives a DBT task."""

    root: str
    task_count: int
    checks: dict[str, bool]
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    local_task_ids: list[str] = field(default_factory=list)
    parsed_tasks: list[str] = field(default_factory=list)
    baseline_parse_failures: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(self.checks.values()) and not self.failures

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["passed"] = self.passed
        return payload


def load_tasks(path: str | Path) -> list[Spider2DbtTask]:
    """Load public DBT task metadata without opening evaluator gold files."""

    tasks: list[Spider2DbtTask] = []
    for line_number, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            tasks.append(Spider2DbtTask.from_mapping(json.loads(raw)))
        except (ValueError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid Spider2-DBT task at line {line_number}: {exc}") from exc
    if not tasks:
        raise ValueError("Spider2-DBT task file is empty.")
    if len({task.instance_id for task in tasks}) != len(tasks):
        raise ValueError("Spider2-DBT task file contains duplicate instance IDs.")
    return tasks


def _project_issues(root: Path, tasks: Iterable[Spider2DbtTask]) -> tuple[list[str], set[str]]:
    issues: list[str] = []
    missing_databases: set[str] = set()
    for task in tasks:
        project = root / "examples" / task.instance_id
        missing = [
            name
            for name in ("dbt_project.yml", "profiles.yml")
            if not (project / name).is_file()
        ]
        if missing:
            issues.append(f"{task.instance_id}: missing {', '.join(missing)}")
            continue
        if not any(project.rglob("*.duckdb")):
            missing_databases.add(task.instance_id)
    return issues, missing_databases


def _parse_project(dbt_executable: str, project: Path) -> None:
    """Run dbt parse in a temporary target directory, never mutating the task."""

    with tempfile.TemporaryDirectory(prefix="tableflow-spider2-dbt-") as target:
        completed = subprocess.run(
            [
                dbt_executable,
                "parse",
                "--project-dir",
                str(project),
                "--profiles-dir",
                str(project),
                "--target-path",
                target,
                "--no-partial-parse",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    if completed.returncode:
        detail = ((completed.stderr or "") + "\n" + (completed.stdout or ""))[-2000:]
        raise RuntimeError(detail.strip() or "dbt parse failed without output")


def run_preflight(
    *,
    spider2_dbt_root: str | Path,
    dbt_executable: str = "dbt",
    parse_count: int = 0,
    require_local_database: bool = False,
) -> Spider2DbtPreflightReport:
    """Validate public resources and optionally parse a deterministic task prefix."""

    root = Path(spider2_dbt_root).expanduser().resolve()
    task_path = root / "examples" / "spider2-dbt.jsonl"
    checks = {
        "task_metadata_present": task_path.is_file(),
        "official_evaluator_present": (root / "evaluation_suite" / "evaluate.py").is_file(),
        # This asserts scorer availability but deliberately does not read its contents.
        "scorer_gold_present": (root / "evaluation_suite" / "gold" / "spider2_eval.jsonl").is_file(),
        "dbt_available": bool(shutil.which(dbt_executable) or Path(dbt_executable).is_file()),
    }
    failures: list[str] = []
    warnings: list[str] = []
    tasks: list[Spider2DbtTask] = []
    local_tasks: list[Spider2DbtTask] = []
    if checks["task_metadata_present"]:
        try:
            tasks = load_tasks(task_path)
            project_issues, missing_databases = _project_issues(root, tasks)
            failures.extend(project_issues)
            local_tasks = [task for task in tasks if task.instance_id not in missing_databases]
            if missing_databases:
                message = (
                    "Tasks without a local DuckDB source database: "
                    + ", ".join(sorted(missing_databases))
                )
                if require_local_database:
                    failures.append(message)
                else:
                    warnings.append(message)
        except ValueError as exc:
            failures.append(str(exc))
    else:
        failures.append(f"Missing public task metadata: {task_path}")

    parsed_tasks: list[str] = []
    baseline_parse_failures: list[str] = []
    if parse_count:
        if parse_count < 0:
            failures.append("parse_count must be non-negative")
        elif not checks["dbt_available"]:
            failures.append(f"dbt executable is unavailable: {dbt_executable}")
        elif not failures:
            for task in local_tasks[:parse_count]:
                try:
                    _parse_project(dbt_executable, root / "examples" / task.instance_id)
                    parsed_tasks.append(task.instance_id)
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    # DBT benchmark tasks intentionally contain incomplete or
                    # broken projects. This is useful baseline diagnosis, not
                    # an environment failure before an agent edits the project.
                    baseline_parse_failures.append(f"{task.instance_id}: {exc}")

    return Spider2DbtPreflightReport(
        root=str(root),
        task_count=len(tasks),
        checks=checks,
        failures=failures,
        warnings=warnings,
        local_task_ids=[task.instance_id for task in local_tasks],
        parsed_tasks=parsed_tasks,
        baseline_parse_failures=baseline_parse_failures,
    )


def write_preflight(report: Spider2DbtPreflightReport, output: str | Path) -> None:
    path = Path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
