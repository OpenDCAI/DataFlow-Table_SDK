from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import math
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from openpyxl import load_workbook

if __package__:
    from .sdk_source import selected_processing_source, verify_loaded_processing_source
else:  # The adapter intentionally launches this file by path, not as a package.
    from sdk_source import selected_processing_source, verify_loaded_processing_source


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run one isolated Our Processing task")
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--objective-file", type=Path, required=True)
    parser.add_argument("--input", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--result-json", type=Path, required=True)
    parser.add_argument("--artifact-kind", choices=("workbook", "csv"), default="workbook")
    parser.add_argument("--required-chart-count", type=int, default=0)
    parser.add_argument("--resume-session-id")
    parser.add_argument("--resume-private-runtime-root", type=Path)
    return parser.parse_args()


def _configure_task_timeouts() -> dict[str, Any]:
    """Keep the model/task deadline independent of one script's timeout."""
    outer = float(os.getenv("TABLEFLOW_BENCH_TASK_TIMEOUT_SEC", "1800"))
    if not math.isfinite(outer):
        raise ValueError("Task timeout must be finite")
    if outer <= 30:
        raise ValueError("Task timeout must leave more than 30 seconds for cleanup")
    now = time.monotonic()
    raw_deadline = os.getenv("TABLEFLOW_BENCH_TASK_DEADLINE_MONOTONIC", "").strip()
    outer_deadline = float(raw_deadline) if raw_deadline else now + outer
    if not math.isfinite(outer_deadline):
        raise ValueError("Task deadline must be finite")
    deadline = min(outer_deadline, now + outer) - 30
    available = math.floor(deadline - now)
    if available <= 0:
        raise TimeoutError("Task budget exhausted during worker startup; no model request started")
    for key in (
        "DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC",
        "DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC",
    ):
        raw = os.getenv(key, "").strip()
        limit = int(raw) if raw else available
        os.environ[key] = str(min(limit, available) if limit > 0 else available)
    effective_total = int(os.environ["DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC"])
    os.environ["DF_PROCESSING_SDK_TASK_DEADLINE_MONOTONIC"] = str(min(deadline, now + effective_total))
    return {"outer_timeout_seconds": outer, "cleanup_reserve_seconds": 30,
            "remaining_seconds_at_worker": available, "task_total_seconds": effective_total,
            "task_deadline_monotonic": float(os.environ["DF_PROCESSING_SDK_TASK_DEADLINE_MONOTONIC"])}


def main() -> int:
    args = parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.result_json.parent.mkdir(parents=True, exist_ok=True)
    base_url = os.getenv("TABLEFLOW_BENCH_BASE_URL", "").strip()
    api_key = os.getenv("TABLEFLOW_BENCH_API_KEY", "").strip()
    if not base_url or not api_key:
        raise SystemExit("TABLEFLOW_BENCH_BASE_URL and TABLEFLOW_BENCH_API_KEY are required")

    os.environ["DF_MODEL"] = args.model
    os.environ["DF_PROCESSING_SDK_MODEL"] = args.model
    os.environ["DF_PROCESSING_SDK_ANALYSIS_MODEL"] = args.model
    os.environ["DF_PROCESSING_SDK_FAST_MODEL"] = args.model
    os.environ["DF_PROCESSING_SDK_NODE_MODEL_ROUTING"] = "0"
    os.environ["DF_PROCESSING_SDK_SCRIPT_REPLAY"] = "0"
    os.environ["DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE"] = "contract_only"
    effort = os.getenv("DF_PROCESSING_SDK_EFFORT", "medium").strip().casefold()
    if effort not in {"low", "medium", "high", "max"}:
        raise SystemExit(f"Unsupported DF_PROCESSING_SDK_EFFORT: {effort!r}")
    os.environ["DF_PROCESSING_SDK_THINKING"] = "1"
    os.environ["DF_PROCESSING_SDK_MAX_THINKING_TOKENS"] = "4096"
    os.environ["DF_PROCESSING_SDK_EFFORT"] = effort
    os.environ["DF_CLAUDE_SETTING_SOURCES"] = "none"
    try:
        _validate_runtime_resume(args.resume_session_id, args.resume_private_runtime_root)
        budget = _configure_task_timeouts()
        args.result_json.with_name("task_budget.json").write_text(
            json.dumps(budget, indent=2), encoding="utf-8")
        _install_sdk_source_override()
        _install_requested_ablation()
        from tableflow.processing.config import ProcessingClaudeSDKConfig
        from tableflow.processing.entry import ProcessingClaudeSDKEntry, ProcessingTask
        
        try:
            from tableflow.processing.entry import OutputArtifactContract
        except ImportError:
            # Frozen pre-contract SDK baselines expose the same public entry and
            # task types but predate OutputArtifactContract.  The benchmark
            # adapter must be able to replay those baselines without changing
            # their Processing implementation.
            OutputArtifactContract = None  # type: ignore[assignment,misc]

        task_objective = args.objective_file.read_text(encoding="utf-8")
        if not task_objective.strip():
            raise ValueError("The public dataset instruction is empty")
        # Published results keep descriptive dataset/model/version paths, while
        # deeply nested SDK state uses a stable short physical root.  The
        # semantic attempt directory stores an explicit pointer for audit and
        # cross-attempt committed-checkpoint recovery.
        runtime_root = _private_runtime_root(args, task_objective)
        config = ProcessingClaudeSDKConfig(
            model_name=args.model,
            fallback_model=None,
            analysis_model=args.model,
            fast_model=args.model,
            node_model_routing=False,
            api_key=api_key,
            base_url=base_url,
            output_root=runtime_root,
            script_replay_enabled=False,
            script_replay_library=None,
            script_replay_accept_after_exec=False,
            script_replay_only=False,
            public_finalizer_mode="contract_only",
            thinking_enabled=True,
            max_thinking_tokens=4096,
            effort=effort,
        )
        task_kwargs: dict[str, Any] = {
            "task_id": args.task_key,
            "task_objective": task_objective,
            "input_paths": [path.resolve() for path in args.input],
            "output_dir": runtime_root,
            "default_output_name": args.output.name,
        }
        if args.required_chart_count > 0:
            task_kwargs["workbook_task_contract"] = {
                "required_objects": {"charts": int(args.required_chart_count)}
            }
        if OutputArtifactContract is not None:
            task_kwargs["output_artifact_contract"] = OutputArtifactContract(
                kind=args.artifact_kind,
                required_names=(args.output.name,) if args.artifact_kind == "csv" else (),
            )
        task = ProcessingTask(
            **task_kwargs,
        )
        result = ProcessingClaudeSDKEntry(config).run_task(task)
        payload = result.to_dict()
        if not _readable(args.output, args.artifact_kind):
            candidate = _selected_output(payload, args.artifact_kind)
            if candidate is not None:
                shutil.copy2(candidate, args.output)
        args.result_json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        return 0
    except Exception as exc:
        args.result_json.write_text(
            json.dumps(
                _failure_payload(exc),
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        traceback.print_exc()
        return 1


def _failure_payload(exc: Exception) -> dict[str, Any]:
    """Serialize a worker failure without reclassifying it from prose."""

    payload: dict[str, Any] = {
        "success": False,
        "error_type": type(exc).__name__,
        "error": str(exc),
    }
    control_event = getattr(exc, "control_event", None)
    if not isinstance(control_event, dict):
        return payload
    decision = str(control_event.get("decision") or "")
    operational_status = {
        "recover_locally": "awaiting_recovery",
        "fail_harness": "harness_failure",
        "pause_external": "awaiting_recovery",
        "pause_diagnosis": "awaiting_diagnosis",
        "stop_resource_limit": "resource_limit",
    }.get(decision)
    payload["runtime_control_event"] = dict(control_event)
    payload["operational_status"] = operational_status
    for key in ("sdk_usage", "transcript", "candidate_probe_report"):
        if key in control_event:
            payload[key] = control_event[key]
    return payload


def _install_sdk_source_override() -> None:
    """Load Processing from an explicitly selected child-package snapshot."""

    source_root = selected_processing_source()
    if source_root is None:
        return
    package_root = source_root / "tableflow"
    processing_root = package_root / "processing"
    if not processing_root.is_dir():
        raise ValueError(
            "TABLEFLOW_PROCESSING_SDK_SOURCE_ROOT must contain "
            f"tableflow/processing: {source_root}"
        )
    import tableflow

    package_path = str(package_root)
    current_paths = list(tableflow.__path__)
    tableflow.__path__[:] = [
        package_path,
        *(item for item in current_paths if Path(item).resolve() != package_root),
    ]
    for name in tuple(sys.modules):
        if name == "tableflow.processing" or name.startswith("tableflow.processing."):
            del sys.modules[name]
    verify_loaded_processing_source(source_root)


def _private_runtime_root(args: argparse.Namespace, task_objective: str) -> Path:
    """Return a short, stable SDK workspace without shortening public results."""

    result_path = args.result_json.expanduser().resolve()
    resumed_runtime = getattr(args, "resume_private_runtime_root", None)
    if resumed_runtime is not None:
        runtime_root = resumed_runtime.expanduser().resolve()
        expected_parent = runtime_root.parent.parent
        if (
            runtime_root.name != "r"
            or expected_parent.name != ".processing-private"
            or not runtime_root.is_dir()
        ):
            raise ValueError(
                "--resume-private-runtime-root must name an existing "
                "runs/.processing-private/<id>/r directory"
            )
        pointer = {
            "schema_version": "tableflow.processing.private-runtime-pointer.v1",
            "private_execution_id": runtime_root.parent.name,
            "private_runtime_root": str(runtime_root),
            "semantic_attempt_root": str(result_path.parent.parent),
            "path_policy": (
                "descriptive public results plus short persistent private SDK state"
            ),
            "recovery_policy": "reuse_provider_interrupted_private_runtime",
        }
        args.result_json.parent.mkdir(parents=True, exist_ok=True)
        (args.result_json.parent / "private_runtime.json").write_text(
            json.dumps(pointer, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return runtime_root
    configured = os.getenv("TABLEFLOW_BENCH_PRIVATE_ROOT", "").strip()
    if configured:
        private_base = Path(configured).expanduser().resolve()
    else:
        runs_root = next(
            (parent for parent in result_path.parents if parent.name.casefold() == "runs"),
            None,
        )
        private_base = (
            runs_root / ".processing-private"
            if runs_root is not None
            else Path(tempfile.gettempdir()).resolve() / "tableflow-processing-private"
        )
    identity = {
        "schema_version": "tableflow.processing.private-runtime-identity.v1",
        "semantic_attempt_root": str(result_path.parent.parent),
        "task_key": str(args.task_key),
        "objective_sha256": hashlib.sha256(
            task_objective.encode("utf-8")
        ).hexdigest(),
        "model": str(args.model),
        "artifact_kind": str(args.artifact_kind),
    }
    encoded = json.dumps(
        identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    private_id = hashlib.sha256(encoded).hexdigest()[:16]
    private_attempt_root = private_base / private_id
    identity_path = private_attempt_root / "identity.json"
    if identity_path.is_file():
        observed = json.loads(identity_path.read_text(encoding="utf-8"))
        if observed != identity:
            raise RuntimeError(
                "Private Processing runtime identity mismatch; refusing stale workspace reuse"
            )
    else:
        private_attempt_root.mkdir(parents=True, exist_ok=True)
        temporary = identity_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(identity, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(identity_path)
    runtime_root = private_attempt_root / "r"
    pointer = {
        "schema_version": "tableflow.processing.private-runtime-pointer.v1",
        "private_execution_id": private_id,
        "private_runtime_root": str(runtime_root),
        "semantic_attempt_root": identity["semantic_attempt_root"],
        "path_policy": (
            "descriptive public results plus short persistent private SDK state"
        ),
    }
    args.result_json.parent.mkdir(parents=True, exist_ok=True)
    (args.result_json.parent / "private_runtime.json").write_text(
        json.dumps(pointer, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return runtime_root


class ResumeCheckpointUnavailable(RuntimeError):
    control_event = {
        "decision": "pause_diagnosis", "origin": "harness", "stage": "resume_admission",
        "code": "resume_checkpoint_unavailable", "model_actionable": False,
        "side_effects": "none", "safe_to_retry": False,
    }


def _validate_runtime_resume(session_id, private_runtime_root) -> None:
    if str(session_id or "").strip() or str(private_runtime_root or "").strip():
        raise ResumeCheckpointUnavailable(
            "Session ID/private directory alone cannot restore candidate state, "
            "pending tools and consumed request/token budgets. No provider request started. "
            "Recover a proven committed artifact, or adjudicate the saved trajectory; "
            "do not silently restart this task."
        )


def _install_interrupted_session_resume(session_id: str | None) -> None:
    # Keep the legacy entry recognizable, but do not monkeypatch a session ID
    # into a newly initialized runtime and call that exact checkpoint recovery.
    _validate_runtime_resume(session_id, None)


def _interrupted_session_resume_prompt() -> str:
    """Return a state-neutral continuation prompt for provider interruptions."""

    return (
        "Infrastructure recovery: the previous local runner stopped during the "
        "same public workbook task. Continue from the existing conversation and "
        "persistent workspace. Treat the latest visible tool result and durable "
        "candidate state as facts; do not assume that any candidate is verified "
        "or correct. If a verified, blocker-free candidate exists, you may submit "
        "it unchanged. Otherwise continue the normal inspect, execute, revise, or "
        "submit flow. Do not repeat completed inspection unless the remaining "
        "decision requires it, and return output in the normal Processing format."
    )


def _install_requested_ablation() -> None:
    policy = os.getenv("TABLEFLOW_PROCESSING_ABLATION", "none").strip().casefold()
    if policy in {"", "none"}:
        return
    if policy != "legacy_semantic_advisory":
        raise ValueError(f"Unsupported Processing ablation policy: {policy}")

    # Evaluation-only intervention for a frozen legacy SDK.  Uncertain
    # linguistic/semantic checks are removed while syntax, sandbox execution,
    # path safety and artifact checks remain in the original runner.
    from tableflow.processing.runtime import standalone_runner as legacy_runner

    def neutral_ir(**_kwargs: Any) -> dict[str, Any]:
        return {
            "schema_version": "tableflow.processing.ablation.no_semantic_ir.v1",
            "modality": "unknown",
            "nodes": [],
            "inputs": [],
            "outputs": [],
            "hard_constraints": [],
            "unresolved_ambiguities": [],
            "policy": {"semantic_authority": "disabled_for_ablation"},
        }

    def neutral_optimizer(**_kwargs: Any) -> dict[str, Any]:
        return {
            "schema_version": "tableflow.processing.ablation.no_optimizer.v1",
            "logical_plan": [],
            "optimizer_passes": [],
            "global_risk": {"requires_replan_before_execution": False},
            "execution_route": {},
            "join_order_plan": {},
            "schema_plan": {},
            "model_plan_requirements": {},
            "pre_execution_gates": [],
            "policy": {"semantic_authority": "disabled_for_ablation"},
        }

    legacy_runner.build_tabular_ir = neutral_ir
    legacy_runner.build_tabular_optimizer_plan = neutral_optimizer
    legacy_runner.review_pre_final_lesson_guard = lambda **_kwargs: {
        "schema_version": "tableflow.processing.ablation.advisory.v1",
        "valid": True,
        "issues": [],
    }
    legacy_runner.review_plan_conformance = lambda **_kwargs: {
        "schema_version": "tableflow.processing.ablation.advisory.v1",
        "valid": True,
        "issues": [],
        "advisories": [],
    }
    legacy_runner.review_generated_script = lambda *_args, **_kwargs: SimpleNamespace(
        to_dict=lambda: {
            "schema_version": "tableflow.processing.ablation.advisory.v1",
            "valid": True,
            "patched": False,
            "issues": [],
        }
    )
    legacy_runner.review_semantic_risk = lambda **_kwargs: SimpleNamespace(
        to_dict=lambda: {
            "schema_version": "tableflow.processing.ablation.advisory.v1",
            "valid": True,
            "blocking_issues": [],
            "advisory_public_failures": [],
        }
    )
    legacy_runner.review_workbook_output_evidence = lambda **_kwargs: {
        "schema_version": "tableflow.processing.ablation.advisory.v1",
        "valid": True,
        "blocking_issues": [],
        "advisories": [],
    }


def _selected_output(payload: dict[str, Any], artifact_kind: str) -> Path | None:
    for raw in payload.get("selected_artifacts") or []:
        candidate = Path(str(raw))
        if _readable(candidate, artifact_kind):
            return candidate
    attempts = payload.get("attempts") if isinstance(payload.get("attempts"), list) else []
    selected = payload.get("selected_attempt")
    ordered: list[dict[str, Any]] = []
    if isinstance(selected, int):
        ordered.extend(
            item
            for item in attempts
            if isinstance(item, dict) and item.get("attempt_index") == selected
        )
    ordered.extend(
        item for item in reversed(attempts) if isinstance(item, dict) and item not in ordered
    )
    for attempt in ordered:
        execution = (
            attempt.get("execution_result")
            if isinstance(attempt.get("execution_result"), dict)
            else {}
        )
        for value in execution.get("output_files") or []:
            candidate = Path(str(value))
            if _readable(candidate, artifact_kind):
                return candidate
        candidate_dir = attempt.get("candidate_output_dir")
        if candidate_dir:
            suffix = "*.xlsx" if artifact_kind == "workbook" else "*.csv"
            for candidate in Path(str(candidate_dir)).glob(suffix):
                if _readable(candidate, artifact_kind):
                    return candidate
    return None


def _readable(path: Path, artifact_kind: str) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    if artifact_kind == "csv":
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                return next(csv.reader(handle), None) is not None
        except (OSError, UnicodeError, csv.Error):
            return False
    try:
        workbook = load_workbook(path, read_only=True, data_only=False)
        workbook.close()
        return True
    except Exception:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
