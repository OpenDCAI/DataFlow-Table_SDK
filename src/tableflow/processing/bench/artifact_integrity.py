from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_path_key(path_text: str) -> str:
    try:
        return str(Path(path_text).expanduser().resolve(strict=False))
    except OSError:
        return str(Path(path_text).expanduser())


def normalize_artifact_hashes(raw_hashes: Any) -> dict[str, str]:
    if not isinstance(raw_hashes, dict):
        return {}
    hashes: dict[str, str] = {}
    for key, value in raw_hashes.items():
        key_text = str(key or "").strip()
        value_text = str(value or "").strip()
        if key_text and value_text:
            hashes[key_text] = value_text
            hashes[normalize_path_key(key_text)] = value_text
    return hashes


def selected_attempt_artifact_hashes(attempt: dict[str, Any]) -> dict[str, str]:
    return normalize_artifact_hashes(attempt.get("artifact_hashes") or {})


def row_artifact_hashes(row: dict[str, Any]) -> dict[str, str]:
    candidates: list[dict[str, Any]] = []
    if isinstance(row.get("artifact_hashes"), dict):
        candidates.append(row["artifact_hashes"])
    runtime_result = row.get("runtime_result") or {}
    if isinstance(runtime_result, dict):
        selected_attempt = runtime_result.get("selected_attempt")
        attempts = runtime_result.get("attempts") or []
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            attempt_index = attempt.get("attempt_index")
            if selected_attempt and attempt_index not in {selected_attempt, str(selected_attempt)}:
                continue
            if isinstance(attempt.get("artifact_hashes"), dict):
                candidates.append(attempt["artifact_hashes"])
    hashes: dict[str, str] = {}
    for candidate in candidates:
        hashes.update(normalize_artifact_hashes(candidate))
    return hashes


def verify_output_file_hashes(
    *,
    output_files: list[str],
    artifact_hashes: dict[str, str],
    task_id: str = "",
) -> dict[str, Any]:
    missing_hashes: list[dict[str, str]] = []
    mismatches: list[dict[str, str]] = []
    for output_file in output_files:
        output_path = Path(output_file)
        if not output_path.is_file():
            continue
        expected_sha = artifact_hashes.get(output_file) or artifact_hashes.get(normalize_path_key(output_file)) or ""
        if not expected_sha:
            missing_hashes.append(_artifact_issue(task_id=task_id, path=output_file))
            continue
        actual_sha = sha256_file(output_path)
        if actual_sha != expected_sha:
            issue = _artifact_issue(task_id=task_id, path=output_file)
            issue.update({"expected_sha256": expected_sha, "actual_sha256": actual_sha})
            mismatches.append(issue)
    return {
        "artifact_hash_ref_count": len(set(artifact_hashes.values())),
        "missing_artifact_hashes": missing_hashes,
        "artifact_hash_mismatches": mismatches,
    }


def _artifact_issue(*, task_id: str, path: str) -> dict[str, str]:
    issue = {"path": path}
    if task_id:
        issue["task_id"] = task_id
    return issue
