from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from openpyxl import load_workbook

from .contracts import PROMPT_TRANSPORT
from .sheetcopilot_dataset import (
    SHEETCOPILOT_PROMPT_CONTRACT,
    SheetCopilotCase,
    render_sheetcopilot_cli_prompt,
    render_sheetcopilot_objective,
    sha256_file,
    sheetcopilot_public_digest,
)
from .sheetcopilot_runner import (
    SheetCopilotRunError,
    read_sheetcopilot_records,
)


IMPORT_SCHEMA = "tableflow.processing.sheetcopilot-frozen-import.v1"
_COMPATIBLE_MANIFEST_FIELDS = (
    "backend",
    "model",
    "base_url",
    "prompt_contract",
    "prompt_transport",
    "backend_input_contract",
    "provider_extra_body",
    "model_call_limit",
    "context_window",
    "sdk_variant",
    "sdk_runtime_env",
    "oracle_files_staged",
    "atomic_actions_passed_to_generation",
    "runtime_task_paths_are_opaque",
)


def import_frozen_sheetcopilot_attempts(
    cases: Iterable[SheetCopilotCase],
    *,
    source_condition_roots: Iterable[str | Path],
    target_condition_root: str | Path,
    source_case_catalog: Iterable[SheetCopilotCase] | None = None,
    allow_incomplete_sources: bool = False,
    correct_model_alias_false_failures: bool = False,
    allow_source_base_url_mismatch: bool = False,
) -> dict[str, Any]:
    """Copy compatible repeat-1 attempts into a larger immutable run ledger."""

    selected = list(cases)
    by_uid = {case.uid: case for case in selected}
    if len(by_uid) != len(selected):
        raise SheetCopilotRunError("Target SheetCopilot case ids are not unique")
    target = Path(target_condition_root).expanduser().resolve()
    target_manifest = _read_json(target / "manifest.json")
    if not target_manifest:
        raise FileNotFoundError(f"Target manifest not found: {target}")
    if int(target_manifest.get("repeats") or 0) != 1:
        raise SheetCopilotRunError("Frozen pilot import requires a one-repeat target")
    if set(target_manifest.get("task_uids") or []) != set(by_uid):
        raise SheetCopilotRunError("Target manifest and import case set differ")
    catalog = list(source_case_catalog) if source_case_catalog is not None else selected
    catalog_by_uid = {case.uid: case for case in catalog}
    if len(catalog_by_uid) != len(catalog):
        raise SheetCopilotRunError("Source SheetCopilot case ids are not unique")

    source_rows = [
        _validate_source(
            Path(value).expanduser().resolve(),
            target_manifest,
            by_uid,
            catalog_by_uid,
            allow_incomplete=allow_incomplete_sources,
            correct_model_alias_false_failures=(
                correct_model_alias_false_failures
            ),
            allow_source_base_url_mismatch=allow_source_base_url_mismatch,
        )
        for value in source_condition_roots
    ]
    source_uids: set[str] = set()
    for source in source_rows:
        overlap = source_uids.intersection(source["task_uids"])
        if overlap:
            raise SheetCopilotRunError(
                "Frozen import sources contain duplicate tasks: "
                + ", ".join(sorted(overlap))
            )
        source_uids.update(source["task_uids"])

    existing = read_sheetcopilot_records(target)
    existing_terminal = _terminal_by_task(existing)
    imported = 0
    already_present = 0
    import_rows: list[dict[str, Any]] = []
    for source in source_rows:
        source_root = Path(source["condition_root"])
        records_by_task: dict[str, list[dict[str, Any]]] = {}
        for record in source["records"]:
            records_by_task.setdefault(str(record["task_uid"]), []).append(record)
        for uid in source["task_uids"]:
            case = by_uid[uid]
            task_records = sorted(
                records_by_task[uid],
                key=lambda row: int(row.get("infra_attempt") or 0),
            )
            terminal = next(row for row in task_records if row.get("valid_repeat"))
            source_attempt = _attempt_path(source_root, terminal)
            source_attempt_digest = sha256_file(source_attempt)
            current = existing_terminal.get(uid)
            if current is not None:
                provenance = (current.get("metadata") or {}).get("imported_from") or {}
                if provenance.get("source_attempt_sha256") != source_attempt_digest:
                    raise SheetCopilotRunError(
                        f"Target already has a different valid outcome for {uid}"
                    )
                already_present += 1
                import_rows.append(
                    _import_row(uid, source, source_attempt_digest, "already_present")
                )
                continue

            for record in task_records:
                _copy_attempt(
                    source_root=source_root,
                    target_root=target,
                    source_manifest=source["manifest"],
                    target_manifest=target_manifest,
                    record=record,
                )
            terminal_target = _target_record(
                terminal,
                target_manifest=target_manifest,
                source_root=source_root,
                source_manifest=source["manifest"],
                source_attempt_sha256=source_attempt_digest,
            )
            if terminal_target.get("status") == "completed":
                artifact = target / str(terminal_target["artifact_path"])
                output = target / str(terminal_target["published_output_path"])
                _copy_file_atomic(artifact, output, str(terminal_target["artifact_sha256"]))
            existing_terminal[uid] = terminal_target
            imported += 1
            import_rows.append(_import_row(uid, source, source_attempt_digest, "imported"))

    records = read_sheetcopilot_records(target)
    _write_jsonl_atomic(target / "records.jsonl", records)
    report = {
        "schema_version": IMPORT_SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "paid_model_calls_started": False,
        "target_condition_root": str(target),
        "target_backend": target_manifest.get("backend"),
        "target_model": target_manifest.get("model"),
        "imported_task_count": imported,
        "already_present_task_count": already_present,
        "total_reused_task_count": len(import_rows),
        "copy_policy": {
            "frozen_artifact_and_task_logs": "copied",
            "codex_home_system_skills": "omitted_from_copy; preserved in source",
        },
        "compatibility_overrides": {
            "source_base_url_mismatch": bool(allow_source_base_url_mismatch),
        },
        "sources": [
            {
                key: value
                for key, value in source.items()
                if key not in {"manifest", "records"}
            }
            for source in source_rows
        ],
        "tasks": import_rows,
    }
    _write_json_atomic(target / "imports" / "import_manifest.json", report)
    return report


def _validate_source(
    source_root: Path,
    target_manifest: dict[str, Any],
    target_cases: dict[str, SheetCopilotCase],
    source_cases: dict[str, SheetCopilotCase],
    *,
    allow_incomplete: bool,
    correct_model_alias_false_failures: bool,
    allow_source_base_url_mismatch: bool,
) -> dict[str, Any]:
    manifest_path = source_root / "manifest.json"
    manifest = _read_json(manifest_path)
    if not manifest:
        raise FileNotFoundError(f"Source manifest not found: {source_root}")
    changed = [
        field
        for field in _COMPATIBLE_MANIFEST_FIELDS
        if manifest.get(field) != target_manifest.get(field)
    ]
    if allow_source_base_url_mismatch and "base_url" in changed:
        changed.remove("base_url")
    source_cli = (manifest.get("cli_version") or {}).get("version")
    target_cli = (target_manifest.get("cli_version") or {}).get("version")
    if source_cli != target_cli:
        changed.append("cli_version.version")
    if changed:
        raise SheetCopilotRunError(
            f"Frozen source is incompatible with target ({source_root}): "
            + ", ".join(changed)
        )

    manifest_task_uids = [
        str(value) for value in manifest.get("task_uids") or []
    ]
    if not manifest_task_uids or len(manifest_task_uids) != len(
        set(manifest_task_uids)
    ):
        raise SheetCopilotRunError(f"Invalid source task list: {source_root}")
    missing = [uid for uid in manifest_task_uids if uid not in source_cases]
    if missing:
        raise SheetCopilotRunError(
            f"Source tasks are absent from the target dataset: {', '.join(missing)}"
        )
    manifest_cases = [source_cases[uid] for uid in manifest_task_uids]
    expected_contract = {
        "dataset_public_digest": sheetcopilot_public_digest(manifest_cases),
        "prompt_set_digest": _string_set_digest(
            [render_sheetcopilot_cli_prompt(case) for case in manifest_cases]
        ),
        "module_objective_set_digest": _string_set_digest(
            [render_sheetcopilot_objective(case) for case in manifest_cases]
        ),
    }
    contract_changes = [
        key for key, value in expected_contract.items() if manifest.get(key) != value
    ]
    if contract_changes:
        raise SheetCopilotRunError(
            f"Source data or prompts changed ({source_root}): "
            + ", ".join(contract_changes)
        )

    records = read_sheetcopilot_records(source_root)
    if any(int(record.get("repeat") or 0) != 1 for record in records):
        raise SheetCopilotRunError(
            f"Only repeat-1 source attempts may be imported: {source_root}"
        )
    for record in records:
        uid = str(record.get("task_uid") or "")
        if uid not in manifest_task_uids:
            raise SheetCopilotRunError(f"Source record is outside its manifest: {uid}")
        _validate_record(
            source_root,
            record,
            source_cases[uid],
            manifest,
            allow_model_alias_false_failure=correct_model_alias_false_failures,
        )

    corrected_records = [
        _correct_model_alias_false_failure(source_root, record)
        if correct_model_alias_false_failures
        and _is_model_alias_false_failure(record, manifest)
        else record
        for record in records
    ]
    terminals = _terminal_by_task(corrected_records)
    if not allow_incomplete and set(terminals) != set(manifest_task_uids):
        raise SheetCopilotRunError(
            f"Source does not have one valid repeat-1 outcome per task: {source_root}"
        )
    if allow_incomplete and not terminals:
        raise SheetCopilotRunError(
            f"Incomplete source has no valid repeat-1 outcomes: {source_root}"
        )
    outside_manifest = set(terminals).difference(manifest_task_uids)
    if outside_manifest:
        raise SheetCopilotRunError(
            "Source valid outcomes are outside its manifest: "
            + ", ".join(sorted(outside_manifest))
        )
    task_uids = [
        uid for uid in manifest_task_uids if uid in target_cases and uid in terminals
    ]
    if not task_uids:
        raise SheetCopilotRunError(
            f"Source has no valid outcomes selected by the target: {source_root}"
        )
    selected_records = [
        record
        for record in corrected_records
        if str(record.get("task_uid") or "") in terminals
    ]

    return {
        "condition_root": str(source_root),
        "manifest_sha256": sha256_file(manifest_path),
        "processing_source_digest": manifest.get("processing_source_digest"),
        "source_manifest_task_count": len(manifest_task_uids),
        "source_was_incomplete": set(terminals) != set(manifest_task_uids),
        "source_base_url": manifest.get("base_url"),
        "target_base_url": target_manifest.get("base_url"),
        "base_url_mismatch_allowed": bool(
            allow_source_base_url_mismatch
            and manifest.get("base_url") != target_manifest.get("base_url")
        ),
        "task_count": len(task_uids),
        "task_uids": task_uids,
        "manifest": manifest,
        "records": selected_records,
    }


def _validate_record(
    source_root: Path,
    record: dict[str, Any],
    case: SheetCopilotCase,
    manifest: dict[str, Any],
    *,
    allow_model_alias_false_failure: bool = False,
) -> None:
    metadata = record.get("metadata") or {}
    expected = {
        "prompt_sha256": _sha256_text(render_sheetcopilot_cli_prompt(case)),
        "module_objective_sha256": _sha256_text(render_sheetcopilot_objective(case)),
        "prompt_transport": PROMPT_TRANSPORT,
        "generation_case_fields": ["instruction", "opaque_id"],
        "oracle_fields_passed_to_generation": False,
    }
    changed = [key for key, value in expected.items() if metadata.get(key) != value]
    if record.get("prompt_contract") != SHEETCOPILOT_PROMPT_CONTRACT:
        changed.append("record.prompt_contract")
    if record.get("backend") != manifest.get("backend"):
        changed.append("record.backend")
    if record.get("model") != manifest.get("model"):
        changed.append("record.model")
    if manifest.get("backend") in {"claude_code", "codex"}:
        alias_false_failure = (
            allow_model_alias_false_failure
            and _is_model_alias_false_failure(record, manifest)
        )
        if record.get("valid_repeat") or alias_false_failure:
            if metadata.get("model_audit") != "verified" and not alias_false_failure:
                changed.append("metadata.model_audit")
            response_models = metadata.get("response_models") or []
            expected_model = str(manifest.get("model") or "").strip().casefold()
            if not response_models or any(
                str(value).strip().casefold() != expected_model
                for value in response_models
            ):
                changed.append("metadata.response_models")
    if changed:
        raise SheetCopilotRunError(
            f"Frozen attempt contract changed for {case.uid}: " + ", ".join(changed)
        )

    attempt_path = _attempt_path(source_root, record)
    stored = _read_json(attempt_path)
    if stored != record:
        raise SheetCopilotRunError(f"Attempt record changed while importing: {attempt_path}")
    status = str(record.get("status") or "")
    if status == "completed":
        artifact = source_root / str(record.get("artifact_path") or "")
        expected_digest = str(record.get("artifact_sha256") or "")
        if not artifact.is_file() or sha256_file(artifact) != expected_digest:
            raise SheetCopilotRunError(f"Frozen artifact is missing or changed: {artifact}")
        if not _readable_workbook(artifact):
            raise SheetCopilotRunError(f"Frozen artifact is not a readable workbook: {artifact}")
    elif status != "agent_failure":
        if record.get("valid_repeat"):
            raise SheetCopilotRunError(f"Unexpected valid source status: {status}")


def _is_model_alias_false_failure(
    record: dict[str, Any],
    manifest: dict[str, Any],
) -> bool:
    if record.get("status") != "infra_failure" or record.get("valid_repeat"):
        return False
    if record.get("return_code") != 0:
        return False
    metadata = record.get("metadata") or {}
    if metadata.get("model_audit") != "mismatch":
        return False
    expected = str(manifest.get("model") or "").strip().casefold()
    observed = metadata.get("response_models") or []
    if not observed or any(
        str(value).strip().casefold() != expected for value in observed
    ):
        return False
    return str(record.get("error") or "").startswith(
        (
            "Claude Code response model mismatch:",
            "Codex upstream response model mismatch:",
        )
    )


def _correct_model_alias_false_failure(
    source_root: Path,
    record: dict[str, Any],
) -> dict[str, Any]:
    source_attempt = _attempt_path(source_root, record)
    output = source_attempt.parent / "workspace" / "output" / "output.xlsx"
    if not output.is_file() or not _readable_workbook(output):
        raise SheetCopilotRunError(
            "Cannot correct a model-alias false failure without a readable output: "
            f"{output}"
        )
    value = copy.deepcopy(record)
    original_error = str(value.get("error") or "")
    value.update(
        {
            "status": "completed",
            "valid_repeat": True,
            "api_failure_excluded": False,
            "failure_class": "completed",
            "retryable": False,
            "error": None,
            "artifact_path": str(output.relative_to(source_root)),
            "artifact_sha256": sha256_file(output),
            "published_output_path": (
                f"results/{value['task_uid']}/{value['task_uid']}_"
                f"{int(value.get('repeat') or 1)}.xlsx"
            ),
        }
    )
    metadata = value.setdefault("metadata", {})
    metadata["model_audit"] = "verified"
    metadata["offline_evaluator_correction"] = {
        "kind": "case_insensitive_provider_model_alias",
        "source_attempt_sha256": sha256_file(source_attempt),
        "original_error": original_error,
        "model_output_was_regenerated": False,
    }
    return value


def _copy_attempt(
    *,
    source_root: Path,
    target_root: Path,
    source_manifest: dict[str, Any],
    target_manifest: dict[str, Any],
    record: dict[str, Any],
) -> None:
    source_attempt_path = _attempt_path(source_root, record)
    source_attempt_root = source_attempt_path.parent
    relative_root = source_attempt_root.relative_to(source_root)
    target_attempt_root = target_root / relative_root
    if target_attempt_root.exists():
        raise SheetCopilotRunError(
            f"Refusing to overwrite an existing target attempt: {target_attempt_root}"
        )
    target_attempt_root.parent.mkdir(parents=True, exist_ok=True)
    temporary = target_attempt_root.with_name(f".i-{uuid.uuid4().hex[:8]}")
    try:
        shutil.copytree(
            source_attempt_root,
            temporary,
            copy_function=shutil.copy2,
            ignore=_copy_ignore(source_attempt_root),
        )
        source_attempt_digest = sha256_file(source_attempt_path)
        shutil.copy2(source_attempt_path, temporary / "source_attempt.json")
        target_record = _target_record(
            record,
            target_manifest=target_manifest,
            source_root=source_root,
            source_manifest=source_manifest,
            source_attempt_sha256=source_attempt_digest,
        )
        _write_json_atomic(temporary / "attempt.json", target_record)
        os.replace(temporary, target_attempt_root)
    except Exception:
        if temporary.is_dir():
            shutil.rmtree(temporary)
        raise


def _target_record(
    record: dict[str, Any],
    *,
    target_manifest: dict[str, Any],
    source_root: Path,
    source_manifest: dict[str, Any],
    source_attempt_sha256: str,
) -> dict[str, Any]:
    value = copy.deepcopy(record)
    value["run_id"] = target_manifest.get("run_id")
    metadata = value.setdefault("metadata", {})
    metadata["imported_from"] = {
        "source_condition_root": str(source_root),
        "source_run_id": source_manifest.get("run_id"),
        "source_processing_source_digest": source_manifest.get(
            "processing_source_digest"
        ),
        "source_attempt_sha256": source_attempt_sha256,
    }
    return value


def _terminal_by_task(records: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    terminal: dict[str, dict[str, Any]] = {}
    for record in records:
        if not record.get("valid_repeat"):
            continue
        uid = str(record.get("task_uid") or "")
        if uid in terminal:
            raise SheetCopilotRunError(f"Multiple valid repeat-1 outcomes for {uid}")
        terminal[uid] = record
    return terminal


def _attempt_path(root: Path, record: dict[str, Any]) -> Path:
    return (
        root
        / "work"
        / str(record.get("opaque_id") or "")
        / f"repeat_{int(record.get('repeat') or 0):02d}"
        / f"infra_{int(record.get('infra_attempt') or 0):02d}"
        / "attempt.json"
    )


def _import_row(
    uid: str,
    source: dict[str, Any],
    attempt_digest: str,
    status: str,
) -> dict[str, Any]:
    return {
        "task_uid": uid,
        "status": status,
        "source_condition_root": source["condition_root"],
        "source_manifest_sha256": source["manifest_sha256"],
        "source_attempt_sha256": attempt_digest,
    }


def _copy_ignore(source_attempt_root: Path):
    def ignore(path: str, names: list[str]) -> set[str]:
        relative = Path(path).relative_to(source_attempt_root).as_posix()
        if relative == "adapter_logs/codex_home":
            return {"skills"}.intersection(names)
        return set()

    return ignore


def _readable_workbook(path: Path) -> bool:
    try:
        workbook = load_workbook(path, read_only=True, data_only=False)
        workbook.close()
        return True
    except Exception:
        return False


def _copy_file_atomic(source: Path, target: Path, expected_sha256: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        if sha256_file(target) != expected_sha256:
            raise SheetCopilotRunError(f"Refusing to overwrite changed result: {target}")
        return
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    shutil.copy2(source, temporary)
    if sha256_file(temporary) != expected_sha256:
        temporary.unlink(missing_ok=True)
        raise SheetCopilotRunError(f"Artifact copy verification failed: {target}")
    os.replace(temporary, target)


def _write_jsonl_atomic(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with temporary.open("x", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".t-{uuid.uuid4().hex[:8]}")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SheetCopilotRunError(f"Cannot read JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise SheetCopilotRunError(f"Expected a JSON object: {path}")
    return value


def _string_set_digest(values: list[str]) -> str:
    return _sha256_text(json.dumps(values, ensure_ascii=False, separators=(",", ":")))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
