"""Task-scoped public resource views for Spider 2.0-Lite agents.

Spider publishes metadata and documentation beside its local evaluator.  This
module builds a clean task workspace from only the public resource tree, so
headless coding agents cannot discover ``evaluation_suite/gold`` by traversing
their working directory.  It also creates a deterministic compact context for
the product's API-based extraction route, which cannot browse a filesystem.
"""

from __future__ import annotations

import csv
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .models import SpiderTask


_TOKEN_PATTERN = re.compile(r"[a-z][a-z0-9_]{1,}", re.IGNORECASE)


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def database_metadata_root(task: SpiderTask, spider_root: str | Path) -> Path:
    """Find the public metadata directory despite harmless name punctuation."""

    root = Path(spider_root) / "resource" / "databases" / task.dialect
    direct = root / task.database
    if direct.is_dir():
        return direct
    expected = _normalize_name(task.database)
    matches = [
        child for child in root.iterdir()
        if child.is_dir() and _normalize_name(child.name) == expected
    ] if root.is_dir() else []
    if len(matches) == 1:
        return matches[0]
    raise FileNotFoundError(
        f"No unambiguous public {task.dialect} metadata directory for {task.instance_id}: {task.database}"
    )


def task_knowledge_paths(task: SpiderTask, spider_root: str | Path) -> list[Path]:
    """Resolve only task-referenced public knowledge files."""

    documents_root = Path(spider_root) / "resource" / "documents"
    raw_names = [
        value.strip() for value in str(task.external_knowledge or "").replace(";", ",").split(",")
        if value.strip()
    ]
    paths: list[Path] = []
    for raw_name in raw_names:
        candidates = list(documents_root.rglob(Path(raw_name).name))
        if not candidates:
            raise FileNotFoundError(
                f"Public knowledge {raw_name!r} for {task.instance_id} is missing from {documents_root}"
            )
        paths.append(candidates[0])
    return paths


def _hardlink_or_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def materialize_public_workspace(
    task: SpiderTask, *, spider_root: str | Path, workspace: str | Path
) -> Path:
    """Materialize a task-only public workspace with hard links when possible."""

    root = Path(spider_root)
    target_root = Path(workspace)
    if target_root.exists():
        shutil.rmtree(target_root)
    target_root.mkdir(parents=True)
    metadata_root = database_metadata_root(task, root)
    resources_root = root / "resource"
    for source in metadata_root.rglob("*"):
        if source.is_file():
            _hardlink_or_copy(source, target_root / "schema" / source.relative_to(metadata_root))
    for source in task_knowledge_paths(task, root):
        _hardlink_or_copy(source, target_root / "knowledge" / source.name)
    # Dialect documentation is public and may be important for vendor-specific
    # functions. It is linked, not copied, to keep repeated runs inexpensive.
    documentation = resources_root / "documentation"
    documentation_names = [f"{task.dialect}_documentation", f"{task.dialect}_function"]
    if task.dialect == "snowflake":
        documentation_names.append("snowflake_functions")
    for name in documentation_names:
        source_dir = documentation / name
        if not source_dir.is_dir():
            continue
        for source in source_dir.rglob("*"):
            if source.is_file():
                _hardlink_or_copy(
                    source,
                    target_root / "dialect_documentation" / name / source.relative_to(source_dir),
                )
    (target_root / "TASK.md").write_text(
        "# Spider 2.0-Lite Task\n\n"
        f"Task ID: `{task.instance_id}`\n\n"
        f"SQL dialect: `{task.dialect}`\n\n"
        f"Database: `{task.database}`\n\n"
        "## User question\n\n"
        f"{task.question}\n\n"
        "Use only the public files in this workspace. Return one executable SQL statement and no explanation.\n",
        encoding="utf-8",
    )
    return target_root


def _tokens(value: str) -> set[str]:
    return {item.lower() for item in _TOKEN_PATTERN.findall(value)}


def _read_ddl_rows(metadata_root: Path) -> Iterable[tuple[str, str]]:
    for ddl_path in metadata_root.rglob("DDL.csv"):
        with ddl_path.open(encoding="utf-8", errors="replace", newline="") as handle:
            for row in csv.DictReader(handle):
                table_name = str(row.get("table_name") or "").strip()
                ddl = str(row.get("ddl") or "").strip()
                if table_name and ddl:
                    yield table_name, ddl


def build_compact_context(
    task: SpiderTask,
    *,
    spider_root: str | Path,
    table_limit: int = 12,
    character_limit: int = 100_000,
) -> str:
    """Build deterministic public schema context for a non-filesystem agent.

    Ranking uses only token overlap between the question/knowledge filename and
    published table DDL. Every agent still receives the full task workspace;
    this compact form is the equivalent transport for the product API route.
    """

    metadata_root = database_metadata_root(task, spider_root)
    query_tokens = _tokens(task.question + " " + task.external_knowledge)
    ranked: list[tuple[int, str, str]] = []
    all_tables: list[str] = []
    for table_name, ddl in _read_ddl_rows(metadata_root):
        all_tables.append(table_name)
        overlap = len(query_tokens.intersection(_tokens(table_name + " " + ddl)))
        ranked.append((overlap, table_name, ddl))
    ranked.sort(key=lambda item: (-item[0], item[1].lower()))
    chunks = [
        "Spider 2.0-Lite public task context",
        f"Dialect: {task.dialect}",
        f"Database: {task.database}",
        f"Question: {task.question}",
        "All public table names: " + ", ".join(sorted(dict.fromkeys(all_tables))),
        "Top public DDL candidates:",
    ]
    used = sum(len(chunk) for chunk in chunks)
    for _score, table_name, ddl in ranked[:table_limit]:
        chunk = f"\n-- {table_name}\n{ddl}\n"
        if used + len(chunk) > character_limit:
            break
        chunks.append(chunk)
        used += len(chunk)
    knowledge = []
    for path in task_knowledge_paths(task, spider_root):
        text = path.read_text(encoding="utf-8", errors="replace")
        knowledge.append(f"\n## Public knowledge: {path.name}\n{text}")
    for chunk in knowledge:
        if used + len(chunk) > character_limit:
            break
        chunks.append(chunk)
        used += len(chunk)
    return "\n".join(chunks)
