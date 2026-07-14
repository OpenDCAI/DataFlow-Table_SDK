from __future__ import annotations

import hashlib
import json
import logging
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from tableflow.core.config import claude_setting_sources, find_claude_settings_path

from ..config import ProcessingClaudeSDKConfig
from ..sandbox.python_runner import PythonExecutionResult, run_solution_script
from ..hygiene.code_sanitizer import review_generated_script
from .config import SDKProcessingConfig
from ..finalizers.csv_finalizer import finalize_public_csv_output
from .models import SDKProcessingPayload
from ..agents.orchestrator import SDKProcessingArtifacts, run_processing_orchestrator
from ..memory.script_replay import find_script_replay
from ..finalizers.workbook_finalizer import finalize_public_workbook_output

logger = logging.getLogger(__name__)


@dataclass
class AttemptResult:
    attempt_index: int
    payload_summary: str
    script_path: str
    hygiene_report: dict[str, Any]
    execution_result: dict[str, Any]
    finalizer_reports: list[dict[str, Any]] = field(default_factory=list)
    artifact_hashes: dict[str, str] = field(default_factory=dict)
    accepted_for_runtime: bool = False


@dataclass
class StandaloneRunResult:
    task_id: str
    run_dir: str
    attempts: list[AttemptResult]
    success: bool
    selected_attempt: int | None
    sdk_usage: dict[str, Any]
    transcript_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "run_dir": self.run_dir,
            "attempts": [asdict(attempt) for attempt in self.attempts],
            "success": self.success,
            "selected_attempt": self.selected_attempt,
            "sdk_usage": self.sdk_usage,
            "transcript_path": self.transcript_path,
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_inputs(input_paths: list[Path], workspace_dir: Path) -> list[dict[str, Any]]:
    workspace_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, Any]] = []
    for index, source in enumerate(input_paths, start=1):
        source_path = Path(source)
        local_name = source_path.name
        target = workspace_dir / local_name
        if target.exists():
            target = workspace_dir / f"input{index}{source_path.suffix}"
            local_name = target.name
        shutil.copy2(source_path, target)
        manifest.append(
            {
                "input_index": index,
                "source_path": str(source_path),
                "workspace_path": str(target),
                "local_name": local_name,
                "suffix": source_path.suffix.lower(),
                "sha256": _sha256_file(target),
            }
        )
    return manifest


def _profile_csv(path: Path) -> dict[str, Any]:
    try:
        df = pd.read_csv(path)
    except Exception as exc:
        return {"path": str(path), "read_error": repr(exc)}
    return {
        "path": str(path),
        "shape": [int(df.shape[0]), int(df.shape[1])],
        "columns": [str(column) for column in df.columns],
        "dtypes": {str(column): str(dtype) for column, dtype in df.dtypes.items()},
        "head": df.head(8).astype(object).where(pd.notna(df.head(8)), None).to_dict(orient="records"),
        "null_counts": {str(column): int(value) for column, value in df.isna().sum().items()},
        "unique_counts": {str(column): int(df[column].nunique(dropna=True)) for column in df.columns},
    }


def _build_public_profile(manifest: list[dict[str, Any]]) -> dict[str, Any]:
    profiles = []
    for item in manifest:
        path = Path(item["workspace_path"])
        if path.suffix.lower() == ".csv":
            profiles.append(_profile_csv(path))
        else:
            profiles.append({"path": str(path), "suffix": path.suffix.lower(), "profile": "workbook_or_binary"})
    return {"inputs": profiles}


def _find_artifacts(output_dir: Path) -> list[Path]:
    return [path for path in output_dir.rglob("*") if path.is_file()]


def _artifact_hashes(output_dir: Path) -> dict[str, str]:
    return {str(path): _sha256_file(path) for path in _find_artifacts(output_dir)}


def _runtime_accepts(execution: PythonExecutionResult, output_dir: Path) -> bool:
    if not execution.ok:
        return False
    artifacts = _find_artifacts(output_dir)
    # Accept any produced tabular output. (Historically this required the
    # benchmark's fixed name "gt.csv"; that rejected valid runs whenever the
    # user asked for a different output filename.)
    return any(
        path.suffix.lower() in {".csv", ".tsv", ".xlsx", ".xlsm", ".xls"}
        for path in artifacts
    )


def _sdk_config(config: ProcessingClaudeSDKConfig) -> SDKProcessingConfig:
    return SDKProcessingConfig(
        model_name=config.model_name,
        fallback_model=config.fallback_model,
        max_turns=config.max_turns,
        subagent_max_turns=config.subagent_max_turns,
        repair_rounds=config.repair_rounds,
        effort=config.effort,
        thinking_enabled=config.thinking_enabled,
        max_thinking_tokens=config.max_thinking_tokens,
        execution_timeout_sec=config.execution_timeout_sec,
    )


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _repair_context_from_attempt(attempt: AttemptResult) -> dict[str, Any]:
    return {
        "execution_error": attempt.execution_result.get("stderr", ""),
        "public_feedback": {
            "accepted_for_runtime": attempt.accepted_for_runtime,
            "hygiene_report": attempt.hygiene_report,
            "finalizer_reports": attempt.finalizer_reports,
        },
        "previous_payload": {
            "script_path": attempt.script_path,
            "payload_summary": attempt.payload_summary,
        },
    }


async def run_processing_task(*, task: Any, config: ProcessingClaudeSDKConfig) -> StandaloneRunResult:
    run_dir = Path(task.output_dir).resolve()
    workspace_dir = run_dir / "workspace"
    attempts_dir = run_dir / "attempts"
    manifest = _copy_inputs([Path(path) for path in task.input_paths], workspace_dir)
    profile = task.data_profiling or _build_public_profile(manifest)
    sdk_cfg = _sdk_config(config)
    sdk_env = config.sdk_env()
    attempts: list[AttemptResult] = []
    combined_artifacts = SDKProcessingArtifacts()
    repair_context: dict[str, Any] | None = None
    replay_match = None
    if config.script_replay_enabled:
        replay_match = find_script_replay(
            library_path=config.script_replay_library,
            task_objective=task.task_objective,
            raw_paths=[item["workspace_path"] for item in manifest],
        )
    replay_consumed = False

    max_attempts = config.repair_rounds + 1 + (1 if replay_match is not None else 0)
    for attempt_index in range(max_attempts):
        use_replay = replay_match is not None and not replay_consumed
        logger.info("processing attempt %d/%d: %s", attempt_index + 1, max_attempts, "replaying script" if use_replay else "generating code")
        if use_replay:
            replay_consumed = True
            payload = SDKProcessingPayload(
                summary="Replayed a prior successful script selected by public task/input fingerprint.",
                final_script=Path(replay_match.script_path).read_text(encoding="utf-8", errors="ignore"),
                output_files=list(replay_match.output_files),
                assumptions=[
                    "script_replay_matched_exact_public_fingerprint",
                    f"script_sha256={replay_match.script_sha256}",
                ],
                self_checks=[
                    "replay matching used public task text and public input artifact hashes",
                    "no evaluator, gold, or task id was used for runtime matching",
                ],
            )
            sdk_artifacts = SDKProcessingArtifacts(
                transcript=[
                    {
                        "role": "runtime",
                        "text": "script replay matched public fingerprint; provider call skipped",
                        "script_replay": replay_match.to_dict(),
                    }
                ]
            )
        else:
            payload, sdk_artifacts = await run_processing_orchestrator(
                workspace_root=workspace_dir,
                cfg=sdk_cfg,
                env=sdk_env,
                settings=find_claude_settings_path("PROCESSING"),
                setting_sources=claude_setting_sources("PROCESSING"),
                task_objective=task.task_objective,
                score_rule=task.score_rule,
                workspace_manifest=manifest,
                workbook_task_contract=task.workbook_task_contract,
                data_profiling=profile,
                repair_context=repair_context,
            )
        combined_artifacts.merge(sdk_artifacts)
        attempt_dir = attempts_dir / f"attempt_{attempt_index + 1}"
        output_dir = attempt_dir / "output"
        script_path = attempt_dir / "solution.py"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        script_path.write_text(payload.final_script or "", encoding="utf-8")
        logger.info("processing attempt %d: reviewing code safety", attempt_index + 1)
        hygiene_path = attempt_dir / "solution.hygiene.py"
        hygiene_report = review_generated_script(
            script_path,
            raw_paths=[item["workspace_path"] for item in manifest],
            task_objective=task.task_objective,
            patched_script_path=hygiene_path,
        )
        execution_script = hygiene_path if hygiene_path.exists() else script_path
        logger.info("processing attempt %d: executing script", attempt_index + 1)
        execution = run_solution_script(
            script_path=execution_script,
            input_dir=workspace_dir,
            output_dir=output_dir,
            timeout_sec=config.execution_timeout_sec,
        )
        processed_files = execution.output_files
        finalizer_reports = [
            finalize_public_csv_output(
                task_objective=task.task_objective,
                processed_files=processed_files,
                raw_paths=[Path(item["workspace_path"]) for item in manifest],
            ),
            finalize_public_workbook_output(
                task_objective=task.task_objective,
                processed_files=processed_files,
                raw_paths=[Path(item["workspace_path"]) for item in manifest],
                workbook_task_contract=task.workbook_task_contract,
            ),
        ]
        accepted = _runtime_accepts(execution, output_dir)
        logger.info(
            "processing attempt %d result: accepted=%s, files=%d, errors=%s",
            attempt_index + 1, accepted, len(processed_files),
            "none" if execution.ok else (execution.stderr or "")[:120],
        )
        attempt = AttemptResult(
            attempt_index=attempt_index + 1,
            payload_summary=payload.summary,
            script_path=str(execution_script),
            hygiene_report=hygiene_report.to_dict(),
            execution_result=execution.to_dict(),
            finalizer_reports=finalizer_reports,
            artifact_hashes=_artifact_hashes(output_dir),
            accepted_for_runtime=accepted,
        )
        attempts.append(attempt)
        _write_json(attempt_dir / "attempt.json", asdict(attempt))
        if accepted:
            break
        repair_context = _repair_context_from_attempt(attempt)

    transcript_path = run_dir / "transcript.json"
    _write_json(
        transcript_path,
        {
            "transcript": combined_artifacts.transcript,
            "tool_calls": combined_artifacts.tool_calls,
            "usage": combined_artifacts.usage,
            "cost": combined_artifacts.total_cost_usd,
            "duration_ms": combined_artifacts.duration_ms,
            "num_turns": combined_artifacts.num_turns,
        },
    )
    selected = next((attempt.attempt_index for attempt in attempts if attempt.accepted_for_runtime), None)
    result = StandaloneRunResult(
        task_id=task.task_id,
        run_dir=str(run_dir),
        attempts=attempts,
        success=selected is not None,
        selected_attempt=selected,
        sdk_usage=combined_artifacts.usage,
        transcript_path=str(transcript_path),
    )
    _write_json(run_dir / "run_summary.json", result.to_dict())
    return result
