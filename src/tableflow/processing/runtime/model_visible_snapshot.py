"""Model-visible payload snapshots for causal auditing.

Why this exists
---------------
Offline profile audits can only prove what a *function* returns. They cannot
prove what actually reached the provider request, because the assembled request
was never persisted. Without that, an input-side change (a new profile field, a
reordered message, a rewritten system prompt) cannot be causally attributed to
any score change: a fixed task is indistinguishable from sampling noise, and a
regressed task cannot be localised to the prompt, the profile, or the assembly
step.

This module records, at the moment a provider request is about to be sent, a
REDACTED snapshot of:

  * the full system prompt, and
  * the full user message when small enough, plus a structural fingerprint of
    every nested key path with its type, length and byte size.

Redaction is structural rather than value-based: absolute filesystem paths are
reduced to basenames, long strings are truncated to a preview, and every string
also carries a sha256 so a full value can be matched later without storing it.
No provider credentials are ever passed to this module, so none can be
persisted.

Enablement
----------
Set ``DF_PROCESSING_MODEL_VISIBLE_DIR`` to a writable directory. If it is unset
this module derives a directory from ``DF_PROCESSING_RUNTIME_TIMING_DIR`` when
that is available. If neither is set the module is inert (fail-open), so the
absence of a configuration cannot break a run.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "dataflow.processing.model_visible_snapshot.v1"

# Field names whose presence in the model-visible payload is worth asserting
# explicitly, because their arrival is otherwise unprovable from run logs.
TRACKED_FIELDS = (
    "task_coordinate_cards",
    "task_target_anchors",
    "row_label_index",
    "candidate_write_ranges",
    "adjacent_formula_patterns",
    "formula_frontiers",
    "workbook_profile",
    "data_profile",
    "data_profiling",
    "execution_contract",
)

_MAX_FULL_MESSAGE_BYTES = 512 * 1024
_MAX_PREVIEW_CHARS = 240
_MAX_DEPTH = 14
_MAX_ENTRIES_PER_LIST = 6

# Require a drive AND at least one directory separator. Without the "+" on the
# directory group, the JSON escape sequence `w:\n` -- as it appears inside an
# escaped Python snippet like ``as w:\n    print(...)`` -- matched as if it were
# a path and was rewritten to "<path:n>", silently corrupting the payload.
_WINDOWS_PATH = re.compile(r"[A-Za-z]:\\(?:[^\\\s\"']+\\)+[^\\\s\"']*")
# Likewise require real directory depth so a lone leading slash is untouched.
_POSIX_PATH = re.compile(r"/(?:[^/\s\"']+/){2,}[^/\s\"']*")


def _snapshot_dir() -> Path | None:
    explicit = os.getenv("DF_PROCESSING_MODEL_VISIBLE_DIR", "").strip()
    if explicit:
        return Path(explicit)
    timing = os.getenv("DF_PROCESSING_RUNTIME_TIMING_DIR", "").strip()
    if timing:
        try:
            return Path(timing).parent / "model_visible"
        except (OSError, ValueError):
            return None
    return None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def _redact_text(value: str) -> str:
    """Reduce absolute paths to basenames; leave other text alone."""

    def _basename(match: re.Match[str]) -> str:
        raw = match.group(0)
        tail = raw.replace("\\", "/").rstrip("/").split("/")[-1]
        return f"<path:{tail}>" if tail else "<path>"

    return _POSIX_PATH.sub(_basename, _WINDOWS_PATH.sub(_basename, value))


def _fingerprint(value: Any, *, path: str, depth: int, out: dict[str, Any]) -> None:
    if depth > _MAX_DEPTH:
        out[path] = {"type": "truncated_at_depth"}
        return
    if isinstance(value, dict):
        out[path] = {"type": "dict", "keys": len(value), "key_names": sorted(map(str, value))[:40]}
        for key, item in value.items():
            _fingerprint(item, path=f"{path}.{key}", depth=depth + 1, out=out)
        return
    if isinstance(value, (list, tuple)):
        entry: dict[str, Any] = {"type": "list", "len": len(value)}
        sample_keys: list[str] = []
        for item in value[:_MAX_ENTRIES_PER_LIST]:
            if isinstance(item, dict):
                sample_keys.extend(str(k) for k in item)
        if sample_keys:
            entry["sample_item_keys"] = sorted(set(sample_keys))[:40]
        out[path] = entry
        for index, item in enumerate(value[: _MAX_ENTRIES_PER_LIST]):
            _fingerprint(item, path=f"{path}[{index}]", depth=depth + 1, out=out)
        return
    if isinstance(value, str):
        redacted = _redact_text(value)
        out[path] = {
            "type": "str",
            "chars": len(value),
            "sha256": _digest(value),
            "preview": redacted[:_MAX_PREVIEW_CHARS],
        }
        return
    out[path] = {"type": type(value).__name__, "repr": repr(value)[:_MAX_PREVIEW_CHARS]}


def fingerprint(value: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    _fingerprint(value, path="$", depth=0, out=out)
    return out


def _tracked_field_evidence(message_text: str) -> dict[str, Any]:
    """Where each tracked field appears, and how often.

    This is the assertion an offline audit cannot make: it is computed from the
    exact bytes handed to the provider, not from a function's return value.
    """

    evidence: dict[str, Any] = {}
    for field in TRACKED_FIELDS:
        token = f'"{field}"'
        count = message_text.count(token)
        entry: dict[str, Any] = {"occurrences": count, "present": count > 0}
        if count:
            first = message_text.find(token)
            entry["first_offset"] = first
        evidence[field] = entry
    return evidence


def _write(payload: dict[str, Any], directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "model_visible_prompt.json"
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)


def record_model_visible(
    *,
    system_prompt: str | None = None,
    user_message: str | None = None,
    phase: str = "",
    call_index: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record or extend the snapshot. Returns an empty dict when disabled.

    The file is rewritten on every call so it always reflects the requests sent
    so far, and so a crash mid-run still leaves the last request on disk.
    """

    directory = _snapshot_dir()
    if directory is None:
        return {}

    target = directory / "model_visible_prompt.json"
    try:
        existing = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
    except (OSError, ValueError):
        existing = {}

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "system_prompt": existing.get("system_prompt"),
        "calls": existing.get("calls") or [],
    }

    if system_prompt is not None:
        payload["system_prompt"] = {
            "chars": len(system_prompt),
            "sha256": _digest(system_prompt),
            "text": system_prompt,
        }

    if user_message is not None:
        raw = user_message.encode("utf-8", "replace")
        entry: dict[str, Any] = {
            "phase": phase,
            "call_index": call_index if call_index is not None else len(payload["calls"]),
            "chars": len(user_message),
            "utf8_bytes": len(raw),
            "sha256": _digest(user_message),
            "tracked_fields": _tracked_field_evidence(user_message),
        }
        if len(raw) <= _MAX_FULL_MESSAGE_BYTES:
            entry["text"] = _redact_text(user_message)
            entry["text_redacted"] = True
        else:
            entry["text"] = _redact_text(user_message[:20000])
            entry["text_truncated"] = True
            entry["text_redacted"] = True
        # A real request is a short prose preamble followed by the JSON payload,
        # so a plain json.loads never succeeds and the structure fingerprint --
        # the part that actually proves which fields arrived -- was never
        # recorded. Locate the payload braces and parse from there.
        parsed = None
        for opener, closer in (("{", "}"), ("[", "]")):
            start = user_message.find(opener)
            if start == -1:
                continue
            end = user_message.rfind(closer)
            if end <= start:
                continue
            try:
                parsed = json.loads(user_message[start : end + 1])
            except ValueError:
                continue
            if parsed is not None:
                entry["payload_offset"] = start
                break
        if parsed is not None:
            entry["structure"] = fingerprint(parsed)
        payload["calls"].append(entry)

    if extra:
        payload.setdefault("context", {}).update(extra)

    try:
        _write(payload, directory)
    except OSError:
        return {}
    return payload
