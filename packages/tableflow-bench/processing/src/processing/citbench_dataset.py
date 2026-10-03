from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from .contracts import PublicWorkspace


CITBENCH_PAPER = "arXiv:2608.00018v1"
CITBENCH_INSTANCE_COUNT = 1296
CITBENCH_TEMPERATURE = 1.0
CITBENCH_MAX_OUTPUT_TOKENS = 8192
CITBENCH_OFFLINE_SAMPLE_FRACTION = 0.50
CITBENCH_ONLINE_SAMPLE_FRACTION = 0.25
CITBENCH_PROMPT_CONTRACT = "citbench.frozen-target-en.v1"

_INPUT_NAME = re.compile(r"^input(?:\d+)?\.csv$", re.IGNORECASE)
_GT_NAME = re.compile(r"^gt(?:\d+)?\.csv$", re.IGNORECASE)


class CITBenchDatasetError(ValueError):
    pass


@dataclass(frozen=True)
class CITBenchCase:
    category: str
    template: str
    instance_name: str
    instruction: str
    task_dir: Path
    input_paths: tuple[Path, ...]
    gold_paths: tuple[Path, ...]

    @property
    def uid(self) -> str:
        return f"{self.category}/{self.template}/{self.instance_name}"

    @property
    def opaque_id(self) -> str:
        digest = hashlib.sha256(self.uid.encode("utf-8")).hexdigest()[:24]
        return f"task-{digest}"


@dataclass(frozen=True)
class CITBenchPublicCase:
    """Generation-time view: the official instruction, with no oracle paths."""

    instruction: str
    opaque_id: str


def resolve_citbench_task_root(value: str | Path) -> Path:
    root = Path(value).expanduser().resolve()
    if not root.is_dir():
        raise CITBenchDatasetError(f"CITBench root does not exist: {root}")
    candidates = (root / "output" / "task", root / "task", root)
    for candidate in candidates:
        if candidate.is_dir() and any(
            _looks_like_frozen_task(path) for path in candidate.rglob("task.json")
        ):
            return candidate.resolve()
    raise CITBenchDatasetError(
        "No frozen CITBench task instances were found. The public source checkout "
        "contains the task-construction pipeline, not the paper's locked 1,296-task release."
    )


def load_citbench_offline_cases(value: str | Path) -> list[CITBenchCase]:
    task_root = resolve_citbench_task_root(value)
    cases = [
        _load_offline_case(task_root, path)
        for path in sorted(task_root.rglob("task.json"))
        if _looks_like_frozen_task(path)
    ]
    seen: set[str] = set()
    for case in cases:
        if case.uid in seen:
            raise CITBenchDatasetError(f"Duplicate CITBench task id: {case.uid}")
        seen.add(case.uid)
    if not cases:
        raise CITBenchDatasetError("The frozen CITBench task selection is empty")
    return cases


def select_citbench_cases(
    cases: Sequence[CITBenchCase],
    *,
    task_uids: Iterable[str] | None = None,
    limit: int | None = None,
) -> list[CITBenchCase]:
    selected = list(cases)
    if task_uids:
        by_id = {identifier: case for case in cases for identifier in (case.uid, case.opaque_id)}
        selected = []
        for requested in dict.fromkeys(str(value) for value in task_uids):
            case = by_id.get(requested)
            if case is None:
                raise CITBenchDatasetError(f"Unknown frozen CITBench task: {requested}")
            selected.append(case)
    if limit is not None:
        if limit < 1:
            raise CITBenchDatasetError("limit must be positive")
        selected = selected[:limit]
    if not selected:
        raise CITBenchDatasetError("Task selection is empty")
    return selected


def inspect_citbench_release(value: str | Path) -> dict[str, Any]:
    root = Path(value).expanduser().resolve()
    report: dict[str, Any] = {
        "dataset_root": str(root),
        "paper": CITBENCH_PAPER,
        "paper_protocol": {
            "locked_instance_count": CITBENCH_INSTANCE_COUNT,
            "temperature": CITBENCH_TEMPERATURE,
            "max_output_tokens": CITBENCH_MAX_OUTPUT_TOKENS,
            "offline_balanced_sample_fraction": CITBENCH_OFFLINE_SAMPLE_FRACTION,
            "online_uniform_sample_fraction": CITBENCH_ONLINE_SAMPLE_FRACTION,
            "metrics": ["Average Performance", "Unreliability", "Average Task Completion"],
            "per_trial_score": "Level-Accuracy",
            "structure_mismatch_score": 0,
        },
        "paid_calls_started": False,
    }
    try:
        cases = load_citbench_offline_cases(root)
    except CITBenchDatasetError as exc:
        report.update(
            {
                "status": "blocked_missing_frozen_release",
                "frozen_offline_tasks": 0,
                "official_scoring_ready": False,
                "blocked_reasons": [
                    str(exc),
                    "The repository does not ship the paper's Level-Accuracy evaluator.",
                ],
            }
        )
        return report
    categories = Counter(case.category for case in cases)
    templates = Counter(case.template for case in cases)
    report.update(
        {
            "status": "blocked_missing_official_scorer",
            "task_root": str(resolve_citbench_task_root(root)),
            "frozen_offline_tasks": len(cases),
            "categories": dict(sorted(categories.items())),
            "templates": dict(sorted(templates.items())),
            "public_digest": citbench_public_digest(cases),
            "official_scoring_ready": False,
            "blocked_reasons": [
                "An author-released Level-Accuracy evaluator is required before generation."
            ],
        }
    )
    return report


def stage_citbench_workspace(case: CITBenchCase, root: Path) -> PublicWorkspace:
    if root.exists():
        raise FileExistsError(f"Workspace already exists: {root}")
    input_dir = root / "input"
    output_dir = root / "output"
    input_dir.mkdir(parents=True)
    output_dir.mkdir()
    staged: list[Path] = []
    for source in case.input_paths:
        target = input_dir / source.name
        shutil.copy2(source, target)
        staged.append(target)
    output_path = output_dir / "gt.csv"
    actual = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file()
    }
    expected = {f"input/{path.name}" for path in case.input_paths}
    if actual != expected:
        raise CITBenchDatasetError(f"Unexpected files in staged workspace: {sorted(actual)}")
    return PublicWorkspace(
        root=root,
        input_path=staged[0],
        output_path=output_path,
        input_paths=tuple(staged),
    )


def adapter_task_case(case: CITBenchCase) -> CITBenchPublicCase:
    return CITBenchPublicCase(instruction=case.instruction, opaque_id=case.opaque_id)


def citbench_public_digest(cases: Iterable[CITBenchCase]) -> str:
    payload = [
        {
            "uid": case.uid,
            "instruction": case.instruction,
            "inputs": [
                {"name": path.name, "sha256": _sha256_file(path)}
                for path in case.input_paths
            ],
        }
        for case in cases
    ]
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _load_offline_case(task_root: Path, task_json: Path) -> CITBenchCase:
    task_dir = task_json.parent.resolve()
    try:
        relative = task_dir.relative_to(task_root)
    except ValueError as exc:
        raise CITBenchDatasetError(f"Task escapes frozen release: {task_dir}") from exc
    if len(relative.parts) < 3:
        raise CITBenchDatasetError(
            f"Expected category/template/instance below task root: {task_dir}"
        )
    try:
        payload = json.loads(task_json.read_text(encoding="utf-8"))
        instruction = str(payload["task"]["target_en"]).strip()
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise CITBenchDatasetError(f"Invalid official task.json {task_json}: {exc}") from exc
    if not instruction:
        raise CITBenchDatasetError(f"Empty task.target_en: {task_json}")
    src = task_dir / "src"
    inputs = tuple(
        path.resolve() for path in sorted(src.glob("*.csv")) if _INPUT_NAME.fullmatch(path.name)
    )
    gold = tuple(
        path.resolve() for path in sorted(src.glob("*.csv")) if _GT_NAME.fullmatch(path.name)
    )
    if not inputs:
        raise CITBenchDatasetError(f"No official input*.csv files: {src}")
    if not gold:
        raise CITBenchDatasetError(f"No locked gt*.csv files: {src}")
    return CITBenchCase(
        category=relative.parts[-3],
        template=relative.parts[-2],
        instance_name=relative.parts[-1],
        instruction=instruction,
        task_dir=task_dir,
        input_paths=inputs,
        gold_paths=gold,
    )


def _looks_like_frozen_task(task_json: Path) -> bool:
    src = task_json.parent / "src"
    if not src.is_dir():
        return False
    names = [path.name for path in src.glob("*.csv")]
    return any(_INPUT_NAME.fullmatch(name) for name in names) and any(
        _GT_NAME.fullmatch(name) for name in names
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
