"""Task-scoped public workspaces for Spider 2.0 DBT agents."""

from __future__ import annotations

import shutil
from pathlib import Path

from .models import Spider2DbtTask


# ``dbt_packages`` is part of the public benchmark project.  Keeping it gives
# every adapter the same installed dependencies as the official examples.
_IGNORED_DIRECTORIES = {"target", "logs", ".git", "__pycache__"}


def materialize_public_workspace(
    task: Spider2DbtTask, *, spider2_dbt_root: str | Path, workspace: str | Path
) -> Path:
    """Copy one public project into an isolated writable agent workspace.

    The official scorer and its gold directory are siblings of ``examples`` and
    are never traversed.  A fresh copy also prevents state from one task or
    backend affecting another task.
    """

    root = Path(spider2_dbt_root).expanduser().resolve()
    source = root / "examples" / task.instance_id
    if not (source / "dbt_project.yml").is_file():
        raise ValueError(f"Spider2-DBT project is missing dbt_project.yml: {source}")
    destination = Path(workspace).expanduser().resolve()
    if destination.exists():
        raise ValueError(f"Workspace already exists: {destination}")

    def ignore(_: str, names: list[str]) -> set[str]:
        return {name for name in names if name in _IGNORED_DIRECTORIES}

    shutil.copytree(source, destination, ignore=ignore)
    (destination / "TASK.md").write_text(
        "# Spider 2.0 DBT Task\n\n"
        f"Task ID: `{task.instance_id}`\n\n"
        f"{task.instruction}\n\n"
        "Work only in this project directory. You may inspect and edit its dbt files, "
        "then use dbt commands to validate the result. Do not use paths outside this workspace.\n",
        encoding="utf-8",
    )
    return destination
