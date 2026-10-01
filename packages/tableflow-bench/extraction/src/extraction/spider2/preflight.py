"""No-model preflight for Spider 2.0-Lite public resources and evaluators."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .models import SpiderTask
from .sampling import dataset_sha256, load_tasks


@dataclass
class SpiderPreflightReport:
    """Structured readiness report; false status blocks costly model calls."""

    passed: bool
    data_path: str
    dataset_sha256: str
    selected_task_count: int
    dialect_counts: dict[str, int]
    checks: dict[str, bool] = field(default_factory=dict)
    missing_resources: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _manifest_ids(manifest_path: str | Path) -> list[str]:
    payload = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    task_ids = [str(item) for item in payload.get("task_ids") or []]
    if not task_ids:
        raise ValueError("Spider manifest does not contain task_ids.")
    if len(task_ids) != len(set(task_ids)):
        raise ValueError("Spider manifest has duplicate task IDs.")
    return task_ids


def _knowledge_files(task: SpiderTask, documents_root: Path) -> list[Path]:
    raw = str(task.external_knowledge or "").strip()
    if not raw:
        return []
    names = [item.strip() for item in raw.replace(";", ",").split(",") if item.strip()]
    paths: list[Path] = []
    for name in names:
        candidates = list(documents_root.rglob(Path(name).name))
        if not candidates:
            raise FileNotFoundError(f"{task.instance_id}: public knowledge file {name!r} is missing")
        paths.append(candidates[0])
    return paths


def _database_resource_root(task: SpiderTask, resource_root: Path) -> Path:
    dialect_root = resource_root / "databases" / task.dialect
    path = dialect_root / task.database
    if not path.is_dir():
        # The public task metadata and public resource directory occasionally
        # differ only in casing, punctuation, or underscores (for example,
        # ``Db-IMDB`` versus ``DB_IMDB``). Resolve that transport-level naming
        # variation without changing the task's database identity.
        normalized = re.sub(r"[^a-z0-9]", "", task.database.lower())
        matches = [
            candidate
            for candidate in dialect_root.iterdir()
            if candidate.is_dir()
            and re.sub(r"[^a-z0-9]", "", candidate.name.lower()) == normalized
        ] if dialect_root.is_dir() else []
        if len(matches) == 1:
            path = matches[0]
    if not path.is_dir():
        raise FileNotFoundError(
            f"{task.instance_id}: public {task.dialect} metadata directory is missing: {path}"
        )
    if not any(path.rglob("DDL.csv")):
        raise FileNotFoundError(f"{task.instance_id}: no DDL.csv under {path}")
    return path


def _official_evaluator_supports_snowflake(evaluator_path: Path) -> bool:
    text = evaluator_path.read_text(encoding="utf-8", errors="replace").lower()
    return "snowflake.connector" in text or "get_snowflake_sql_result" in text


def _official_evaluator_scores_csv_results(evaluator_path: Path) -> bool:
    text = evaluator_path.read_text(encoding="utf-8", errors="replace").lower()
    return "exec_result" in text and "evaluate_single_exec_result_instance" in text


def run_preflight(
    *,
    data_path: str | Path,
    manifest_path: str | Path,
    spider_root: str | Path,
    bigquery_credential: str | Path | None = None,
    snowflake_credential: str | Path | None = None,
) -> SpiderPreflightReport:
    """Verify all public resources without loading GT SQL or invoking a model."""

    data = Path(data_path)
    root = Path(spider_root)
    resource_root = root / "resource"
    documents_root = resource_root / "documents"
    evaluator = root / "evaluation_suite" / "evaluate.py"
    ids = _manifest_ids(manifest_path)
    by_id = {task.instance_id: task for task in load_tasks(data)}
    missing_ids = [task_id for task_id in ids if task_id not in by_id]
    if missing_ids:
        raise ValueError(f"Manifest IDs missing from public Spider data: {missing_ids[:5]}")
    selected = [by_id[task_id] for task_id in ids]
    report = SpiderPreflightReport(
        passed=False,
        data_path=str(data),
        dataset_sha256=dataset_sha256(data),
        selected_task_count=len(selected),
        dialect_counts=dict(sorted(Counter(task.dialect for task in selected).items())),
    )
    report.checks["official_evaluator_present"] = evaluator.is_file()
    report.checks["public_resource_root_present"] = resource_root.is_dir()
    report.checks["manifest_contains_unique_task_ids"] = len(ids) == len(set(ids))
    report.checks["no_gold_paths_required_for_preflight"] = True
    if not evaluator.is_file():
        report.missing_resources.append(f"Official evaluator missing: {evaluator}")
    if not resource_root.is_dir():
        report.missing_resources.append(f"Public Spider resource root missing: {resource_root}")

    for task in selected:
        try:
            _database_resource_root(task, resource_root)
            _knowledge_files(task, documents_root)
        except FileNotFoundError as exc:
            report.missing_resources.append(str(exc))
    report.checks["selected_public_schema_and_knowledge_present"] = not report.missing_resources

    local_tasks = [task for task in selected if task.dialect == "sqlite"]
    sqlite_root = resource_root / "databases" / "spider2-localdb"
    missing_local = [
        task.instance_id
        for task in local_tasks
        if not (sqlite_root / f"{task.database}.sqlite").is_file()
    ]
    report.checks["sqlite_database_pack_present"] = not missing_local
    if missing_local:
        report.missing_resources.append(
            "SQLite database pack is incomplete under "
            f"{sqlite_root}; missing {len(missing_local)} selected database file(s), e.g. {missing_local[:5]}"
        )

    bigquery_tasks = [task for task in selected if task.dialect == "bigquery"]
    bq_credential = Path(bigquery_credential) if bigquery_credential else None
    report.checks["bigquery_credential_present"] = not bigquery_tasks or bool(
        bq_credential and bq_credential.is_file()
    )
    if bigquery_tasks and not report.checks["bigquery_credential_present"]:
        report.missing_resources.append("BigQuery credential JSON is required for selected BigQuery tasks.")

    snowflake_tasks = [task for task in selected if task.dialect == "snowflake"]
    sf_credential = Path(snowflake_credential) if snowflake_credential else None
    report.checks["snowflake_credential_present"] = not snowflake_tasks or bool(
        sf_credential and sf_credential.is_file()
    )
    if snowflake_tasks and not report.checks["snowflake_credential_present"]:
        report.missing_resources.append("Snowflake credential JSON is required for selected Snowflake tasks.")
    report.checks["official_evaluator_scores_csv_results"] = evaluator.is_file() and _official_evaluator_scores_csv_results(evaluator) if evaluator.is_file() else False
    if not report.checks["official_evaluator_scores_csv_results"]:
        report.missing_resources.append(
            "The official evaluator does not expose exec_result CSV scoring."
        )
    # Direct Snowflake execution is informative, not a hard gate: the generic
    # local executor writes CSV results and the official evaluator scores those
    # exact files in exec_result mode.
    report.checks["official_evaluator_executes_snowflake_sql"] = (
        not snowflake_tasks
        or (evaluator.is_file() and _official_evaluator_supports_snowflake(evaluator))
    )
    if snowflake_tasks and not report.checks["official_evaluator_executes_snowflake_sql"]:
        report.warnings.append(
            "The bundled official evaluate.py has no Snowflake execution branch. "
            "Use the generic credentialed executor to produce CSV files, then score them with "
            "the official evaluator in exec_result mode."
        )

    required_checks = {
        name: value
        for name, value in report.checks.items()
        if name != "official_evaluator_executes_snowflake_sql"
    }
    report.passed = all(required_checks.values()) and not report.missing_resources
    return report


def write_preflight(report: SpiderPreflightReport, output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
