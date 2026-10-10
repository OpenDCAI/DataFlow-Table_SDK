from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .config import ProcessingClaudeSDKConfig
from .runtime.results import StandaloneRunResult
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


def _unlinked_path(path: Path) -> Path:
    """Reject links before resolving a caller-owned delivery destination."""
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, 'is_junction', lambda: False)():
            raise ValueError('Artifact delivery cannot traverse links')
    return path.resolve()


def _file_hash(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _deliver_submission(result: StandaloneRunResult, task: ProcessingTask) -> None:
    """Publish only an explicit sealed submission, not the mutable workspace.

    The existing Web/downstream contract discovers files below output/. Keep
    private evidence in the controller run directory, outside this delivery tree.
    A whole directory is published at once, so readers never see partial copies.
    """
    if not result.success:
        return
    outcome = result.task_outcome
    if outcome.get('recovered_submission'):
        # Preserve the caller's optional recovery API, but never advertise a
        # recovered file as a model-confirmed public delivery.
        result.artifact_delivery = {'status': 'not_published', 'reason': 'recovered_not_explicit'}
        return
    if not outcome.get('cleanup_complete') or outcome.get('failure') or outcome.get('recovered_submission'):
        raise ValueError('Delivery requires a clean, explicit model submission')
    root = _unlinked_path(Path(result.run_dir))
    receipt = json.loads((root / 'private' / 'submission.json').read_text(encoding='utf8'))
    if receipt.get('explicit') is not True or receipt.get('recovered_submission'):
        raise ValueError('Delivery requires explicit submission evidence')
    sources = [_unlinked_path(Path(raw)) for raw in receipt['paths']]
    if not sources or [str(p) for p in sources] != [str(Path(p).resolve()) for p in result.selected_artifacts]:
        raise ValueError('Selected artifacts differ from the sealed submission')
    seal_root = root / 'private' / 'submissions'
    names = [p.name for p in sources]
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError('Submitted artifact names collide')
    hashes = receipt['sha256']
    for path in sources:
        if not path.is_file() or not path.is_relative_to(seal_root) or _file_hash(path) != hashes.get(path.name):
            raise ValueError('Sealed submission changed; refusing delivery')
    parent = _unlinked_path(Path(task.output_dir))
    # A session-owned private workspace would expose mutable output/ copies to
    # the existing Web scanner. Keep operator output_root outside delivery.
    if root.is_relative_to(parent) or parent.is_relative_to(root):
        raise ValueError('Private run and public delivery directories must be separate')
    parent.mkdir(parents=True, exist_ok=True)
    public = _unlinked_path(parent / 'output')
    public.mkdir(exist_ok=True)
    destination = _unlinked_path(public / root.name)
    if destination.exists():
        if not destination.is_dir() or {p.name for p in destination.iterdir()} != set(names):
            raise ValueError('Existing delivery differs; refusing overwrite')
        for name in names:
            path = _unlinked_path(destination / name)
            if not path.is_file() or _file_hash(path) != hashes[name]:
                raise ValueError('Existing delivery changed; refusing overwrite')
    else:
        staging = Path(tempfile.mkdtemp(prefix='.processing-delivery-', dir=parent))
        try:
            for source in sources:
                target = staging / source.name
                shutil.copyfile(source, target)
                if _file_hash(target) != hashes[source.name] or _file_hash(source) != hashes[source.name]:
                    raise ValueError('Artifact changed while delivering')
            staging.rename(destination)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    result.artifact_delivery = {'status': 'delivered', 'sealed_artifacts': [str(p) for p in sources],
                                'sha256': {name: hashes[name] for name in names}}
    result.selected_artifacts = [str(destination / name) for name in names]
    result.selected_output_dir = str(destination)


class OutputArtifactKind(str, Enum):
    AUTO = "auto"
    CSV = "csv"
    WORKBOOK = "workbook"
    ANY = "any"


@dataclass(frozen=True)
class OutputArtifactContract:
    """Caller-owned delivery contract; model output cannot widen it."""

    kind: OutputArtifactKind = OutputArtifactKind.AUTO
    required_names: tuple[str, ...] = ()
    minimum_count: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", OutputArtifactKind(self.kind))
        if not isinstance(self.required_names, (list, tuple)) or any(
            not isinstance(name, str) or not name.strip() or name in {".", ".."}
            or "/" in name or "\\" in name or Path(name).name != name
            for name in self.required_names
        ):
            raise ValueError("required output names must be basenames")
        names = tuple(dict.fromkeys(self.required_names))
        if type(self.minimum_count) is not int or self.minimum_count < 1:
            raise ValueError("minimum_count must be a positive integer")
        object.__setattr__(self, "required_names", names)
        object.__setattr__(self, "minimum_count", int(self.minimum_count))


@dataclass
class ProcessingTask:
    task_objective: str
    input_paths: list[Path]
    output_dir: Path
    task_id: str = "task"
    score_rule: str = ""
    workbook_task_contract: dict[str, Any] = field(default_factory=dict)
    data_profiling: dict[str, Any] = field(default_factory=dict)
    # Advisory filename when the public task does not request one. A Bench
    # needing a fixed filename must declare it in OutputArtifactContract;
    # product callers may supply a different suggestion without forcing format.
    default_output_name: str = "gt.csv"
    output_artifact_contract: OutputArtifactContract = field(
        default_factory=OutputArtifactContract
    )


class ProcessingClaudeSDKEntry:
    def __init__(self, config: ProcessingClaudeSDKConfig | None = None) -> None:
        setup_logging()
        self.config = config or ProcessingClaudeSDKConfig()

    def run_task(self, task: ProcessingTask) -> StandaloneRunResult:
        logger.info(
            "processing start: task_id=%s, model=%s, inputs=%d, objective=%r",
            task.task_id,
            self.config.model_name,
            len(task.input_paths),
            (task.task_objective or "")[:120],
        )
        if self.config.processing_controller == 'swe':
            private_root = _unlinked_path(Path(self.config.output_root))
            delivery_root = _unlinked_path(Path(task.output_dir))
            if private_root.is_relative_to(delivery_root):
                raise ValueError('Private run root must be outside the public delivery directory')
            from .agents.swe_controller import run_swe_task
            result = run_swe_task(task, self.config)
            delivery_started = time.monotonic()
            _deliver_submission(result, task)
            delivery_seconds = time.monotonic() - delivery_started
            result.latency_breakdown['artifact_delivery_seconds'] = delivery_seconds
            for name in ('delivery_seconds', 'local_seconds'):
                if name in result.latency_breakdown:
                    result.latency_breakdown[name] += delivery_seconds
            # Keep the caller result and persisted public result in agreement;
            # sealed controller evidence is unchanged.
            report = Path(result.run_dir) / 'result.json'
            temporary = report.with_suffix('.tmp')
            temporary.write_text(json.dumps(result.to_dict(), indent=2), encoding='utf8')
            temporary.replace(report)
        elif self.config.processing_controller == 'standalone':
            from .runtime.standalone_runner import run_processing_task
            result = asyncio.run(run_processing_task(task=task, config=self.config))
        else:
            raise ValueError('Unknown processing controller: ' + self.config.processing_controller)
        logger.info(
            "processing done: task_id=%s, success=%s, selected_attempt=%s, attempts=%d",
            task.task_id,
            result.success,
            result.selected_attempt,
            len(result.attempts),
        )
        return result
