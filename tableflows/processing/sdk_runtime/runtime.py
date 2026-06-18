from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from tableagent.code_executor import exec_eval_function, safe_exec_code
from tableagent.logger import get_logger

from tableflows.executors.stable_python_sandbox import run_stable_python_script
from tableflows.processing.state import TableState
from tableflows.processing.validators import file_sha256, validate_processing_outputs

from .code_hygiene import review_generated_script
from .config import SDKProcessingConfig
from .csv_public_finalizer import finalize_public_csv_output
from .models import SDKProcessingPayload
from .orchestrator import SDKProcessingArtifacts, run_processing_orchestrator
from .semantic_risk import ARTIFACT_FAILURE_CODES, review_semantic_risk
from .workbook_public_finalizer import finalize_public_workbook_output

logger = get_logger(__name__)


def _normalize_sdk_base_url(url: str) -> str:
    normalized = (url or "").strip().rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1/messages", "/v1"):
        if normalized.endswith(suffix):
            return normalized[: -len(suffix)]
    return normalized


def _sanitize_public_feedback_for_semantic_repair(public_feedback: dict[str, Any]) -> dict[str, Any]:
    """Keep public validators from steering semantic repair with advisory noise."""
    failure_codes = list(public_feedback.get("failure_codes", []) or [])
    artifact_failures = [
        failure
        for failure in failure_codes
        if str(failure.get("code", "")) in ARTIFACT_FAILURE_CODES
    ]
    sanitized = {
        "source": public_feedback.get("source", "public_validator"),
        "valid": not artifact_failures,
        "failure_codes": artifact_failures,
        "repair_note": (
            "Non-artifact public validator failures were omitted from semantic repair context "
            "because they are advisory and can conflict with precise semantic blockers."
        ),
        "omitted_advisory_failure_count": max(0, len(failure_codes) - len(artifact_failures)),
    }
    return sanitized


def _try_semantic_projection_patch(
    script_path: Path,
    semantic_review: dict[str, Any],
    patched_script_path: Path,
) -> dict[str, Any]:
    """Apply narrow deterministic patches backed by public semantic blockers."""
    blocking_issues = list(semantic_review.get("blocking_issues", []) or [])
    for issue in blocking_issues:
        if issue.get("code") != "carried_field_before_intervening_merge_payload":
            continue
        evidence = str(issue.get("evidence", ""))
        match = re.search(
            r"field `(?P<field>[^`]+)` appears before merge payload columns (?P<payloads>\[[^\]]+\])",
            evidence,
        )
        if not match:
            continue
        field = match.group("field")
        try:
            payload_cols = json.loads(match.group("payloads").replace("'", '"'))
        except Exception:
            payload_cols = []
        if not payload_cols:
            continue
        original = script_path.read_text(encoding="utf-8", errors="ignore")
        patched = _patch_string_list_projection_order(original, field=field, payload_cols=payload_cols)
        if patched == original:
            continue
        patched_script_path.write_text(patched, encoding="utf-8")
        return {
            "patched": True,
            "patch_type": "final_projection_reorder",
            "trigger_issue": issue,
            "field": field,
            "payload_cols": payload_cols,
            "patched_script_path": str(patched_script_path),
        }
    return {"patched": False}


def _patch_string_list_projection_order(script_text: str, *, field: str, payload_cols: list[str]) -> str:
    assignment_pattern = re.compile(
        r"(?P<prefix>\b(?:final_columns|final_cols|output_columns|ordered_columns)\s*=\s*)"
        r"(?P<columns>\[[^\]]+\])",
        flags=re.DOTALL,
    )

    def replace(match: re.Match[str]) -> str:
        columns_expr = match.group("columns")
        try:
            columns = json.loads(columns_expr.replace("'", '"'))
        except Exception:
            return match.group(0)
        if not isinstance(columns, list) or not all(isinstance(item, str) for item in columns):
            return match.group(0)
        if field not in columns or any(payload not in columns for payload in payload_cols):
            return match.group(0)
        field_pos = columns.index(field)
        payload_positions = [columns.index(payload) for payload in payload_cols]
        if all(pos < field_pos for pos in payload_positions):
            return match.group(0)
        without_field = [column for column in columns if column != field]
        insert_after = max(without_field.index(payload) for payload in payload_cols)
        reordered = without_field[: insert_after + 1] + [field] + without_field[insert_after + 1 :]
        return match.group("prefix") + repr(reordered)

    return assignment_pattern.sub(replace, script_text, count=1)


def _semantic_blocker_signature(semantic_review: dict[str, Any]) -> str:
    blocking_issues = list(semantic_review.get("blocking_issues", []) or [])
    parts = []
    for issue in blocking_issues:
        parts.append(f"{issue.get('code', '')}|{issue.get('evidence', '')}")
    return "\n".join(sorted(parts))


def _apply_public_csv_finalizer(
    *,
    task_objective: str,
    processed_files: list[str],
    raw_paths: list[Path],
) -> dict[str, Any]:
    return finalize_public_csv_output(
        task_objective=task_objective,
        processed_files=processed_files,
        raw_paths=raw_paths,
    )


def _apply_public_workbook_finalizer(
    *,
    task_objective: str,
    processed_files: list[str],
    raw_paths: list[Path],
    workbook_task_contract: dict[str, Any],
) -> dict[str, Any]:
    return finalize_public_workbook_output(
        task_objective=task_objective,
        processed_files=processed_files,
        raw_paths=raw_paths,
        workbook_task_contract=workbook_task_contract,
    )


def _sdk_env_from_state(state: TableState, cfg: SDKProcessingConfig) -> dict[str, str]:
    request = state.get("request", {})
    chat_api_url = (
        (request.get("chat_api_url") if isinstance(request, dict) else getattr(request, "chat_api_url", ""))
        or os.getenv("DF_API_URL")
        or os.getenv("QDF_API_URL")
        or ""
    )
    api_key = (
        (request.get("api_key") if isinstance(request, dict) else getattr(request, "api_key", ""))
        or (request.get("chat_api_key") if isinstance(request, dict) else getattr(request, "chat_api_key", ""))
        or os.getenv("DF_API_KEY")
        or os.getenv("QDF_API_KEY")
        or ""
    )
    env: dict[str, str] = {
        "PYTHONWARNINGS": os.getenv("PYTHONWARNINGS", "ignore"),
        "PYTHONIOENCODING": os.getenv("PYTHONIOENCODING", "utf-8"),
    }
    base_url = _normalize_sdk_base_url(chat_api_url)
    if base_url:
        env["ANTHROPIC_BASE_URL"] = base_url
    if api_key:
        env["ANTHROPIC_AUTH_TOKEN"] = api_key
        env["ANTHROPIC_API_KEY"] = api_key
    env.update(cfg.extra_env or {})
    return env


def _prepare_claude_config_dir(runtime_root: Path, env: dict[str, str], enabled: bool) -> Path | None:
    if not enabled:
        return None
    claude_config_dir = runtime_root / "claude_config"
    claude_config_dir.mkdir(parents=True, exist_ok=True)
    settings_path = claude_config_dir / "settings.json"
    if not settings_path.exists():
        settings_path.write_text("{}", encoding="utf-8")
    env["CLAUDE_CONFIG_DIR"] = str(claude_config_dir)
    env.setdefault("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
    return claude_config_dir


def _prepare_workspace_inputs(
    *,
    raw_paths: list[Path],
    workspace_root: Path,
    copy_limit_mb: int,
) -> list[dict[str, Any]]:
    workspace_root.mkdir(parents=True, exist_ok=True)
    limit_bytes = max(1, copy_limit_mb) * 1024 * 1024
    manifest: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for index, source in enumerate(raw_paths, start=1):
        local_name = source.name
        if local_name in seen_names:
            local_name = f"input{index}{source.suffix.lower()}"
        seen_names.add(local_name)
        target = workspace_root / local_name
        if source.is_file() and source.stat().st_size <= limit_bytes:
            shutil.copy2(source, target)
        record = {
            "input_index": index,
            "source_path": str(source),
            "workspace_path": str(target.resolve()),
            "local_name": local_name,
            "suffix": source.suffix.lower(),
        }
        manifest.append(record)
    (workspace_root / "input_manifest.json").write_text(
        json.dumps({"inputs": manifest}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def _is_complete_processing_script(code: str) -> bool:
    if not isinstance(code, str) or not code.strip():
        return False
    lowered = code.lower()
    if "argparse" not in lowered or "--input" not in code or "--output_path_dir" not in code:
        return False
    if "if __name__" not in code:
        return False
    try:
        compile(code, "<sdk_processing_script>", "exec")
    except SyntaxError:
        return False
    return True


def _script_declares_input_list(code: str) -> bool:
    for match in re.finditer(r"add_argument\s*\((?P<body>[^)]*['\"]--input['\"][^)]*)\)", code, flags=re.DOTALL):
        body = match.group("body")
        if "nargs" in body or "action=\"append\"" in body or "action='append'" in body:
            return True
    return False


def _script_reads_named_inputs_from_dir(code: str) -> bool:
    if not re.search(r"['\"]input\d+\.(?:csv|tsv|xlsx|xlsm|xls)['\"]", code, flags=re.IGNORECASE):
        return False
    return bool(
        re.search(r"Path\s*\(\s*(?:args\.input|input_dir|input_root|base)\s*\)", code)
        or re.search(r"\b(?:input_root|input_dir|base)\s*/\s*['\"]input\d+\.", code)
    )


def _execution_input_argument(executable_code: str, raw_paths: list[Path]) -> str | list[str]:
    path_list = [str(path) for path in raw_paths]
    if _script_declares_input_list(executable_code):
        return path_list
    if len(raw_paths) > 1 and _script_reads_named_inputs_from_dir(executable_code):
        parents = {str(path.parent.resolve()) for path in raw_paths if path.is_file()}
        if len(parents) == 1:
            return next(iter(parents))
    if len(raw_paths) == 1:
        return str(raw_paths[0])
    return path_list


def _suggest_output_files(task_contract: dict[str, Any], payload: SDKProcessingPayload) -> list[str]:
    expected_output = task_contract.get("expected_output", {}) if isinstance(task_contract, dict) else {}
    filename_hints = [
        str(item)
        for item in expected_output.get("filename_hints", []) or []
        if str(item).strip()
    ]
    if payload.output_files:
        return [str(item) for item in payload.output_files if str(item).strip()]
    if filename_hints:
        return filename_hints
    suffix = str(expected_output.get("suffix_hint", "") or ".csv")
    if not suffix.startswith("."):
        suffix = "." + suffix
    return [f"gt{suffix}"]


def _resolve_processed_files(
    *,
    res_path: Path,
    expected_names: list[str],
) -> list[str]:
    files: list[Path] = []
    for name in expected_names:
        candidate = (res_path / name).resolve()
        if candidate.is_file():
            files.append(candidate)
    if files:
        return [str(path) for path in files]

    fallback: list[Path] = []
    for item in sorted(res_path.iterdir()):
        if item.is_file() and item.parent == res_path and item.suffix.lower() in {".csv", ".tsv", ".xlsx", ".xlsm", ".xls"}:
            fallback.append(item)
    return [str(path) for path in fallback]


def _benchmark_report(
    *,
    state: TableState,
    processed_files: list[str],
    public_feedback: dict[str, Any],
) -> list[dict[str, Any]]:
    score_func_path = str(state.get("score_func_path", "") or "")
    if score_func_path and Path(score_func_path).is_file():
        try:
            score = float(exec_eval_function(score_func_path, processed_files))
            return [
                {
                    "source": "official_benchmark_evaluator",
                    "score": score,
                    "status": "success",
                    "visible_to_agent": False,
                    "used_for_repair": False,
                    "provider_mode": "oracle",
                }
            ]
        except Exception as exc:
            return [
                {
                    "source": "official_benchmark_evaluator",
                    "score": 0.0,
                    "status": "error",
                    "error": repr(exc),
                    "visible_to_agent": False,
                    "used_for_repair": False,
                    "provider_mode": "oracle",
                }
            ]
    spreadsheet_report = _spreadsheetbench_report(state=state, processed_files=processed_files)
    if spreadsheet_report is not None:
        return [spreadsheet_report]
    return [
        {
            "source": "public_validator_proxy",
            "score": float(public_feedback.get("score", 0.0) or 0.0),
            "status": str(public_feedback.get("status", "unknown")),
            "visible_to_agent": False,
            "used_for_repair": False,
            "provider_mode": "public",
        }
    ]


def _spreadsheetbench_report(
    *,
    state: TableState,
    processed_files: list[str],
) -> dict[str, Any] | None:
    raw_paths = [Path(path) for path in state.get("raw_table_paths", []) or []]
    task_dir: Path | None = None
    for raw_path in raw_paths:
        if raw_path.name.lower() == "input.xlsx" and raw_path.parent.name == "raw":
            candidate = raw_path.parent.parent
            meta_path = candidate / "task_meta.json"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(meta.get("spreadsheetbench_public_meta"), dict):
                    task_dir = candidate
                    break
    if task_dir is None:
        return None
    workbook_outputs = [
        Path(path)
        for path in processed_files
        if Path(path).suffix.lower() in {".xlsx", ".xlsm", ".xls"} and Path(path).is_file()
    ]
    if not workbook_outputs:
        return {
            "source": "spreadsheetbench_offline_scorer",
            "provider_mode": "oracle",
            "visible_to_agent": False,
            "visible_to_runtime": False,
            "used_for_repair": False,
            "status": "error",
            "score": 0.0,
            "error": "missing output workbook",
        }
    output_path = workbook_outputs[0]
    recalc_report: dict[str, Any] | None = None
    if _truthy_env("DF_SPREADSHEET_EXCEL_RECALC", "1"):
        try:
            from experiments.spreadsheet90.run_spreadsheet_direct import recalculate_with_excel_com

            recalc_report = recalculate_with_excel_com(output_path, enabled=True, timeout=90)
        except Exception as exc:
            recalc_report = {"status": "error", "error": repr(exc)}
    try:
        from experiments.spreadsheet90.offline_scorer import SpreadsheetBenchOfflineScorer

        report = SpreadsheetBenchOfflineScorer().score(task_dir, output_path, finalized=True)
        report.update(
            {
                "status": "success" if bool(report.get("success", False)) else "failed",
                "visible_to_agent": False,
                "visible_to_runtime": False,
                "used_for_repair": False,
            }
        )
        if recalc_report is not None:
            report["excel_recalc"] = recalc_report
        return report
    except Exception as exc:
        return {
            "source": "spreadsheetbench_offline_scorer",
            "provider_mode": "oracle",
            "visible_to_agent": False,
            "visible_to_runtime": False,
            "used_for_repair": False,
            "status": "error",
            "score": 0.0,
            "error": repr(exc),
            "output_path": str(output_path),
            "excel_recalc": recalc_report,
        }


def _serialize_artifacts(artifacts: SDKProcessingArtifacts) -> dict[str, Any]:
    return {
        "tool_calls": list(artifacts.tool_calls),
        "tool_call_count": len(artifacts.tool_calls),
        "usage": dict(artifacts.usage),
        "total_cost_usd": float(artifacts.total_cost_usd),
        "duration_ms": int(artifacts.duration_ms),
        "num_turns": int(artifacts.num_turns),
        "repaired": bool(artifacts.repaired),
        "parse_error": artifacts.parse_error,
        "final_text_chars": len(artifacts.final_text or ""),
    }


def _truthy_env(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _compact_table_profile(table: dict[str, Any]) -> dict[str, Any]:
    columns = []
    for column in table.get("columns", []) or []:
        if not isinstance(column, dict):
            continue
        compact_column = {
            "name": column.get("name"),
            "dtype": column.get("dtype"),
            "null_count": column.get("null_count"),
            "unique_count": column.get("unique_count"),
        }
        top_values = column.get("top_values")
        if isinstance(top_values, dict):
            compact_column["top_values"] = dict(list(top_values.items())[:5])
        columns.append({k: v for k, v in compact_column.items() if v is not None})
    return {
        "input_index": table.get("input_index"),
        "filename": table.get("filename"),
        "suffix": table.get("suffix"),
        "num_rows": table.get("num_rows"),
        "num_columns": table.get("num_columns"),
        "columns": columns,
    }


def _compact_workbook_task_contract(contract: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(contract, dict):
        return {}
    compact = {k: v for k, v in contract.items() if k != "workbook_profile"}
    task_contract = dict(compact.get("task_contract") or {})
    # The top-level prompt already contains the full task and score text.
    task_contract.pop("objective", None)
    task_contract.pop("score_rule_public_text", None)
    compact["task_contract"] = task_contract

    profile = contract.get("workbook_profile") or {}
    if isinstance(profile, dict):
        compact["workbook_profile"] = {
            "schema_version": profile.get("schema_version"),
            "input_count": profile.get("input_count"),
            "tables": [
                _compact_table_profile(table)
                for table in profile.get("tables", []) or []
                if isinstance(table, dict)
            ],
        }
    return compact


def _compact_data_profiling(data_profiling: Any) -> Any:
    if not isinstance(data_profiling, dict):
        return data_profiling
    compact: dict[str, Any] = {}
    for key, value in data_profiling.items():
        if key in {"raw_samples", "full_preview", "full_data", "rows"}:
            continue
        if key in {"tables", "sheets"} and isinstance(value, list):
            compact[key] = [
                _compact_table_profile(item) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            compact[key] = value
    return compact


def _persist_runtime_files(
    *,
    runtime_root: Path,
    payload: SDKProcessingPayload,
    artifacts: SDKProcessingArtifacts,
    attempts: list[dict[str, Any]],
) -> None:
    runtime_root.mkdir(parents=True, exist_ok=True)
    (runtime_root / "result.json").write_text(
        payload.model_dump_json(indent=2),
        encoding="utf-8",
    )
    (runtime_root / "transcript.json").write_text(
        json.dumps(
            {
                "transcript": artifacts.transcript,
                "final_text": artifacts.final_text,
                "tool_calls": artifacts.tool_calls,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    (runtime_root / "usage.json").write_text(
        json.dumps(_serialize_artifacts(artifacts), ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    (runtime_root / "attempts.json").write_text(
        json.dumps(attempts, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


async def run_sdk_processing_workflow(state: TableState) -> TableState:
    started = time.time()
    cfg = SDKProcessingConfig.from_state(state)
    raw_paths = [Path(path) for path in state.get("raw_table_paths", []) or []]
    res_path = Path(str(state.get("res_path", "."))).resolve()
    runtime_root = res_path / "sdk_processing"
    workspace_root = runtime_root / "workspace"
    input_hashes_before = {str(path): file_sha256(path) for path in raw_paths if path.is_file()}
    workspace_manifest = _prepare_workspace_inputs(
        raw_paths=raw_paths,
        workspace_root=workspace_root,
        copy_limit_mb=cfg.workspace_copy_limit_mb,
    )
    env = _sdk_env_from_state(state, cfg)
    claude_config_dir = _prepare_claude_config_dir(runtime_root, env, cfg.isolate_claude_config)
    settings = None
    setting_sources = None

    payload = SDKProcessingPayload()
    aggregated_artifacts = SDKProcessingArtifacts()
    attempts: list[dict[str, Any]] = []
    public_feedback: dict[str, Any] = {}
    public_feedback_for_repair: dict[str, Any] = {}
    processed_files: list[str] = []
    execution_error = ""
    script_success = False
    semantic_risk_review: dict[str, Any] = {}
    last_executable_payload: SDKProcessingPayload | None = None
    semantic_blocker_counts: dict[str, int] = {}

    for attempt_index in range(cfg.repair_rounds + 1):
        repair_context = None
        if attempt_index > 0:
            repair_context = {
                "execution_error": execution_error,
                "public_feedback": public_feedback_for_repair or public_feedback,
                "semantic_risk_review": semantic_risk_review,
                "previous_payload": payload.model_dump(),
            }
        workbook_task_contract = state.get("workbook_task_contract", {}) or {}
        data_profiling = state.get("data_profiling", {}) or {}
        if _truthy_env("DF_PROCESSING_SDK_COMPACT_CONTEXT", "0"):
            workbook_task_contract = _compact_workbook_task_contract(workbook_task_contract)
            data_profiling = _compact_data_profiling(data_profiling)

        current_payload, current_artifacts = await run_processing_orchestrator(
            workspace_root=workspace_root,
            cfg=cfg,
            env=env,
            settings=settings,
            setting_sources=setting_sources,
            task_objective=str(state.get("task_objective", "") or ""),
            score_rule=str(state.get("score_rule", "") or ""),
            workspace_manifest=workspace_manifest,
            workbook_task_contract=workbook_task_contract,
            data_profiling=data_profiling,
            repair_context=repair_context,
        )
        aggregated_artifacts.merge(current_artifacts)
        payload = current_payload

        attempt_dir = runtime_root / f"attempt_{attempt_index + 1:02d}"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        script_path = attempt_dir / "solution.py"
        script_path.write_text(payload.final_script or "", encoding="utf-8")

        attempt_record: dict[str, Any] = {
            "attempt": attempt_index + 1,
            "payload_summary": payload.summary,
            "script_path": str(script_path),
            "tool_call_count": len(current_artifacts.tool_calls),
            "num_turns": current_artifacts.num_turns,
            "parse_error": current_artifacts.parse_error,
        }

        executable_script_path = script_path
        hygiene_report = review_generated_script(
            script_path,
            raw_paths=raw_paths,
            task_objective=str(state.get("task_objective", "") or ""),
            patched_script_path=attempt_dir / "solution.hygiene_patched.py",
        )
        attempt_record["code_hygiene"] = hygiene_report.to_dict()
        if hygiene_report.patched_script_path:
            executable_script_path = Path(hygiene_report.patched_script_path)
            attempt_record["executed_script_path"] = str(executable_script_path)
        if not hygiene_report.valid:
            execution_error = "code hygiene reflection found blocking issues:\n" + hygiene_report.repair_context()
            attempt_record["execution_error"] = execution_error
            attempts.append(attempt_record)
            continue

        try:
            executable_code = executable_script_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            executable_code = payload.final_script or ""
        attempt_record["script_complete"] = _is_complete_processing_script(executable_code)
        if not attempt_record["script_complete"]:
            execution_error = "final_script is missing or not a complete argparse CLI processing script"
            attempt_record["execution_error"] = execution_error
            attempts.append(attempt_record)
            continue

        execution_input = _execution_input_argument(executable_code, raw_paths)
        attempt_record["execution_input_argument"] = {
            "kind": "list" if isinstance(execution_input, list) else "scalar",
            "value_count": len(execution_input) if isinstance(execution_input, list) else 1,
        }
        try:
            if cfg.stable_python_sandbox:
                execution_result = run_stable_python_script(
                    executable_script_path,
                    timeout=cfg.execution_timeout_sec,
                    input=execution_input,
                    output_path_dir=str(res_path),
                )
                attempt_record["stable_python_sandbox"] = execution_result.to_dict()
                if execution_result.timed_out:
                    raise RuntimeError(f"Script timed out after {cfg.execution_timeout_sec}s")
                if execution_result.returncode != 0:
                    raise RuntimeError(f"Script failed:\n{execution_result.stderr}")
            else:
                stdout, elapsed = safe_exec_code(
                    executable_script_path,
                    timeout=cfg.execution_timeout_sec,
                    input=execution_input,
                    output_path_dir=str(res_path),
                )
                attempt_record["execution"] = {"stdout": stdout, "elapsed_sec": elapsed}
            script_success = True
            last_executable_payload = payload
            expected_names = _suggest_output_files(state.get("task_contract", {}) or {}, payload)
            processed_files = _resolve_processed_files(res_path=res_path, expected_names=expected_names)
            csv_finalizer = _apply_public_csv_finalizer(
                task_objective=str(state.get("task_objective", "") or ""),
                processed_files=processed_files,
                raw_paths=raw_paths,
            )
            attempt_record["public_csv_finalizer"] = csv_finalizer
            workbook_finalizer = _apply_public_workbook_finalizer(
                task_objective=str(state.get("task_objective", "") or ""),
                processed_files=processed_files,
                raw_paths=raw_paths,
                workbook_task_contract=state.get("workbook_task_contract", {}) or {},
            )
            attempt_record["public_workbook_finalizer"] = workbook_finalizer
            public_feedback = validate_processing_outputs(
                processed_files=processed_files,
                output_dir=res_path,
                task_contract=state.get("task_contract", {}) or {},
                input_files=raw_paths,
                input_hashes_before=input_hashes_before,
            )
            public_feedback_for_repair = public_feedback
            attempt_record["processed_files"] = processed_files
            attempt_record["public_feedback"] = public_feedback
            semantic_report = review_semantic_risk(
                task_objective=str(state.get("task_objective", "") or ""),
                payload=payload,
                executable_script_path=executable_script_path,
                processed_files=processed_files,
                public_feedback=public_feedback,
                data_profiling=state.get("data_profiling", {}) or {},
            )
            semantic_risk_review = semantic_report.to_dict()
            attempt_record["semantic_risk_review"] = semantic_risk_review
            if semantic_report.valid:
                attempts.append(attempt_record)
                break
            semantic_patch = _try_semantic_projection_patch(
                executable_script_path,
                semantic_risk_review,
                attempt_dir / "solution.semantic_patched.py",
            )
            if semantic_patch.get("patched"):
                attempt_record["semantic_patch"] = semantic_patch
                patched_script_path = Path(str(semantic_patch["patched_script_path"]))
                try:
                    if cfg.stable_python_sandbox:
                        patched_execution = run_stable_python_script(
                            patched_script_path,
                            timeout=cfg.execution_timeout_sec,
                            input=execution_input,
                            output_path_dir=str(res_path),
                        )
                        attempt_record["semantic_patch_execution"] = patched_execution.to_dict()
                        if patched_execution.timed_out:
                            raise RuntimeError(f"Semantic patch script timed out after {cfg.execution_timeout_sec}s")
                        if patched_execution.returncode != 0:
                            raise RuntimeError(f"Semantic patch script failed:\n{patched_execution.stderr}")
                    else:
                        stdout, elapsed = safe_exec_code(
                            patched_script_path,
                            timeout=cfg.execution_timeout_sec,
                            input=execution_input,
                            output_path_dir=str(res_path),
                        )
                        attempt_record["semantic_patch_execution"] = {"stdout": stdout, "elapsed_sec": elapsed}
                    payload.final_script = patched_script_path.read_text(encoding="utf-8", errors="ignore")
                    processed_files = _resolve_processed_files(res_path=res_path, expected_names=expected_names)
                    csv_finalizer = _apply_public_csv_finalizer(
                        task_objective=str(state.get("task_objective", "") or ""),
                        processed_files=processed_files,
                        raw_paths=raw_paths,
                    )
                    attempt_record["semantic_patch_public_csv_finalizer"] = csv_finalizer
                    workbook_finalizer = _apply_public_workbook_finalizer(
                        task_objective=str(state.get("task_objective", "") or ""),
                        processed_files=processed_files,
                        raw_paths=raw_paths,
                        workbook_task_contract=state.get("workbook_task_contract", {}) or {},
                    )
                    attempt_record["semantic_patch_public_workbook_finalizer"] = workbook_finalizer
                    public_feedback = validate_processing_outputs(
                        processed_files=processed_files,
                        output_dir=res_path,
                        task_contract=state.get("task_contract", {}) or {},
                        input_files=raw_paths,
                        input_hashes_before=input_hashes_before,
                    )
                    public_feedback_for_repair = public_feedback
                    attempt_record["processed_files"] = processed_files
                    attempt_record["public_feedback"] = public_feedback
                    semantic_report = review_semantic_risk(
                        task_objective=str(state.get("task_objective", "") or ""),
                        payload=payload,
                        executable_script_path=patched_script_path,
                        processed_files=processed_files,
                        public_feedback=public_feedback,
                        data_profiling=state.get("data_profiling", {}) or {},
                    )
                    semantic_risk_review = semantic_report.to_dict()
                    attempt_record["semantic_patch_semantic_risk_review"] = semantic_risk_review
                    attempt_record["semantic_risk_review"] = semantic_risk_review
                    if semantic_report.valid:
                        last_executable_payload = payload
                        attempts.append(attempt_record)
                        break
                except Exception as patch_exc:
                    attempt_record["semantic_patch_error"] = str(patch_exc)
            blocker_signature = _semantic_blocker_signature(semantic_risk_review)
            if blocker_signature:
                semantic_blocker_counts[blocker_signature] = semantic_blocker_counts.get(blocker_signature, 0) + 1
                repeat_count = semantic_blocker_counts[blocker_signature]
                attempt_record["semantic_blocker_repeat_count"] = repeat_count
                if repeat_count > max(0, cfg.max_repeated_semantic_blockers):
                    attempt_record["retry_stopped"] = {
                        "reason": "repeated_semantic_blocker_budget_exhausted",
                        "max_repeated_semantic_blockers": cfg.max_repeated_semantic_blockers,
                        "signature": blocker_signature,
                    }
                    attempts.append(attempt_record)
                    break
            attempts.append(attempt_record)
            execution_error = "semantic risk review found blocking issues:\n" + semantic_report.repair_context()
            public_feedback_for_repair = _sanitize_public_feedback_for_semantic_repair(public_feedback)
        except Exception as exc:
            execution_error = str(exc)
            attempt_record["execution_error"] = execution_error
            attempts.append(attempt_record)

    if last_executable_payload is not None and not _is_complete_processing_script(payload.final_script or ""):
        payload = last_executable_payload

    if script_success and not public_feedback:
        public_feedback = validate_processing_outputs(
            processed_files=processed_files,
            output_dir=res_path,
            task_contract=state.get("task_contract", {}) or {},
            input_files=raw_paths,
            input_hashes_before=input_hashes_before,
        )

    benchmark_reports = _benchmark_report(
        state=state,
        processed_files=processed_files,
        public_feedback=public_feedback,
    )
    benchmark_score = 0.0
    benchmark_success = False
    for report in benchmark_reports:
        if report.get("status") == "success":
            benchmark_score = float(report.get("score", 0.0) or 0.0)
            benchmark_success = benchmark_score >= 0.999
            break

    _persist_runtime_files(
        runtime_root=runtime_root,
        payload=payload,
        artifacts=aggregated_artifacts,
        attempts=attempts,
    )

    state["generated_codes"] = list(state.get("generated_codes", []) or []) + [payload.final_script]
    state["error_logs"] = list(state.get("error_logs", []) or []) + ([execution_error] if execution_error else [])
    state["evaluation_feedbacks"] = list(state.get("evaluation_feedbacks", []) or []) + ([public_feedback] if public_feedback else [])
    state["benchmark_reports"] = list(state.get("benchmark_reports", []) or []) + benchmark_reports
    state["processed_file_paths"] = processed_files
    state["summary"] = payload.summary
    oracle_report = bool(benchmark_reports and benchmark_reports[0].get("provider_mode") == "oracle")
    state["score"] = benchmark_score if oracle_report else float(public_feedback.get("score", 0.0) or 0.0)
    state["submit"] = benchmark_success if oracle_report else bool(public_feedback.get("valid", False))
    state["attempts"] = len(attempts)
    state["execution_time"] = time.time() - started
    state["sdk_processing_artifacts"] = {
        "schema_version": "sdk_processing_runtime.v1",
        "model": cfg.model_name,
        "repair_rounds": cfg.repair_rounds,
        "workspace_root": str(workspace_root),
        "runtime_dir": str(runtime_root),
        "claude_config_dir": str(claude_config_dir) if claude_config_dir else None,
        "workspace_manifest": workspace_manifest,
        "result_path": str(runtime_root / "result.json"),
        "transcript_path": str(runtime_root / "transcript.json"),
        "usage_path": str(runtime_root / "usage.json"),
        "attempts_path": str(runtime_root / "attempts.json"),
        "tool_call_count": len(aggregated_artifacts.tool_calls),
        "num_turns": aggregated_artifacts.num_turns,
        "total_cost_usd": aggregated_artifacts.total_cost_usd,
        "parse_error": aggregated_artifacts.parse_error,
        "repaired": aggregated_artifacts.repaired,
        "attempt_records": attempts,
        "payload": payload.model_dump(),
    }
    return state
