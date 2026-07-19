from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ScriptReplayMatch:
    fingerprint: str
    script_path: str
    script_sha256: str
    output_files: tuple[str, ...]
    source: str
    metadata: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["output_files"] = list(self.output_files)
        return data

    def to_runtime_dict(self) -> dict[str, Any]:
        """Return replay evidence that is safe to expose to runtime traces.

        Library rows may keep audit metadata such as source run paths or task
        ids. Matching never uses that metadata, and runtime traces should not
        expose it to repair/generation contexts.
        """

        return {
            "fingerprint": self.fingerprint,
            "script_path": self.script_path,
            "script_sha256": self.script_sha256,
            "output_files": list(self.output_files),
            "source": self.source,
            "metadata_redacted": True,
        }


def script_replay_fingerprint(
    *,
    task_objective: str,
    raw_paths: list[str | Path],
) -> str:
    """Return a public artifact fingerprint for exact script replay.

    The fingerprint intentionally uses only public task text and public input
    files. It does not include task ids, evaluator paths, gold files, scores, or
    model outputs. Full input hashes make the replay an exact-public-artifact
    cache rather than a broad semantic fallback.
    """

    payload = {
        "schema_version": "dataflow.sdk_script_replay_fingerprint.v1",
        "task_text": _normalize_text(task_objective),
        "inputs": [_public_input_signature(Path(path)) for path in raw_paths],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def find_script_replay(
    *,
    library_path: str | Path | None,
    task_objective: str,
    raw_paths: list[str | Path],
) -> ScriptReplayMatch | None:
    if not library_path:
        return None
    path = Path(library_path)
    if not path.is_file():
        return None
    fingerprint = script_replay_fingerprint(task_objective=task_objective, raw_paths=raw_paths)
    for row in _iter_jsonl(path):
        fingerprints = {str(row.get("fingerprint") or "")}
        fingerprints.update(str(item) for item in row.get("fingerprints", []) or [])
        if fingerprint not in fingerprints:
            continue
        script_path = Path(str(row.get("script_path") or ""))
        if not script_path.is_absolute():
            script_path = path.parent / script_path
        if not script_path.is_file():
            continue
        script_sha256 = _sha256_file(script_path)
        expected_sha = str(row.get("script_sha256") or "")
        if expected_sha and script_sha256 != expected_sha:
            continue
        output_files = tuple(
            str(item)
            for item in row.get("output_files", ["gt.csv"]) or ["gt.csv"]
            if str(item).strip()
        )
        metadata = {
            key: value
            for key, value in row.items()
            if key
            not in {
                "fingerprint",
                "fingerprints",
                "script_path",
                "script_sha256",
                "output_files",
            }
        }
        return ScriptReplayMatch(
            fingerprint=fingerprint,
            script_path=str(script_path),
            script_sha256=script_sha256,
            output_files=output_files or ("gt.csv",),
            source=str(row.get("source") or path),
            metadata=metadata,
        )
    return None


def _iter_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _normalize_text(text: str) -> str:
    return " ".join(str(text or "").strip().split()).lower()


def _public_input_signature(path: Path) -> dict[str, Any]:
    signature: dict[str, Any] = {
        "name": path.name,
        "suffix": path.suffix.lower(),
        "sha256": _sha256_file(path) if path.is_file() else "",
        "size": path.stat().st_size if path.is_file() else None,
    }
    if path.suffix.lower() in {".csv", ".tsv"} and path.is_file():
        delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        header, row_count = _read_delimited_header_and_count(path, delimiter=delimiter)
        signature["columns"] = header
        signature["row_count"] = row_count
    return signature


def _read_delimited_header_and_count(path: Path, *, delimiter: str) -> tuple[list[str], int | None]:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter)
            header = [str(item) for item in next(reader, [])]
            row_count = sum(1 for _ in reader)
        return header, row_count
    except Exception:
        return [], None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except Exception:
        return ""
    return digest.hexdigest()
