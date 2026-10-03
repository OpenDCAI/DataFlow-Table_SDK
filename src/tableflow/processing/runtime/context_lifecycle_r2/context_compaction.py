"""Offline-only context lifecycle experiment.

This module deliberately does not know spreadsheet semantics. It can replace a
persisted observation tool result with a reversible handle, but only in shadow
mode and only after explicit eligibility checks. It is not imported by the
production adapter.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from typing import Any, Mapping, MutableMapping, Sequence


@dataclass(frozen=True)
class CompactionDecision:
    eligible: bool
    reason: str
    observation_id: str | None = None
    message_index: int | None = None


@dataclass(frozen=True)
class ArchivedObservation:
    observation_id: str
    source_identity: Mapping[str, Any]
    original_result: Mapping[str, Any]


_NEVER_COMPACT_KEYS = {
    "error",
    "errors",
    "candidate_id",
    "submission",
    "submission_evidence",
    "continuation",
    "version",
}


def _json_object(value: Any) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _tool_result_payload(message: Mapping[str, Any]) -> Mapping[str, Any] | None:
    if message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, Mapping):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        for item in content:
            if isinstance(item, Mapping) and item.get("type") in {"tool_result", "json"}:
                payload = _json_object(item.get("content"))
                if payload is not None:
                    return payload
    return _json_object(content)


def _observation_id(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("observation_id")
    return str(value).strip() if isinstance(value, str) and value.strip() else None


def decide_compaction(
    message: Mapping[str, Any],
    *,
    message_index: int,
    persisted_ids: set[str],
    referenced_ids: set[str],
    archive: Mapping[str, ArchivedObservation],
) -> CompactionDecision:
    payload = _tool_result_payload(message)
    if payload is None:
        return CompactionDecision(False, "not_a_tool_result", message_index=message_index)
    observation_id = _observation_id(payload)
    if observation_id is None:
        return CompactionDecision(False, "missing_observation_id", message_index=message_index)
    if observation_id not in persisted_ids or observation_id not in archive:
        return CompactionDecision(False, "snapshot_not_persisted", observation_id, message_index)
    if observation_id in referenced_ids:
        return CompactionDecision(False, "referenced_by_later_message", observation_id, message_index)
    if payload.get("complete") is not True:
        return CompactionDecision(False, "observation_incomplete", observation_id, message_index)
    if payload.get("truncated") is True or payload.get("continuation"):
        return CompactionDecision(False, "continuation_required", observation_id, message_index)
    if any(key in payload and payload[key] not in (None, [], {}, "") for key in _NEVER_COMPACT_KEYS):
        return CompactionDecision(False, "protected_fact_present", observation_id, message_index)
    return CompactionDecision(True, "exact_snapshot_handle_available", observation_id, message_index)


def _handle_payload(archived: ArchivedObservation) -> dict[str, Any]:
    # This is deliberately an opaque public identity, not an internal digest.
    return {
        "type": "observation_handle",
        "observation_id": archived.observation_id,
        "source_identity": deepcopy(dict(archived.source_identity)),
        "complete": True,
        "rehydrate": "read_observation",
    }


def compact_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    archive: Mapping[str, ArchivedObservation],
    persisted_ids: set[str],
    referenced_ids: set[str] | None = None,
    apply: bool = False,
) -> tuple[list[dict[str, Any]], list[CompactionDecision]]:
    """Return a shadow decision or an exact-handle message copy.

    `apply=False` is the only supported production-safe mode today. The apply
    path exists solely for deterministic offline replay tests and never mutates
    its input list or archive.
    """

    referenced = set(referenced_ids or ())
    result = [deepcopy(dict(message)) for message in messages]
    decisions: list[CompactionDecision] = []
    for index, message in enumerate(messages):
        decision = decide_compaction(
            message,
            message_index=index,
            persisted_ids=set(persisted_ids),
            referenced_ids=referenced,
            archive=archive,
        )
        decisions.append(decision)
        if not apply or not decision.eligible or decision.observation_id is None:
            continue
        archived = archive[decision.observation_id]
        result[index]["content"] = [_handle_payload(archived)]
    return result, decisions


def rehydrate_message(
    message: Mapping[str, Any], *, archive: Mapping[str, ArchivedObservation]
) -> dict[str, Any]:
    """Restore one compacted result exactly from the immutable archive."""

    result = deepcopy(dict(message))
    content = result.get("content")
    handle = None
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        for item in content:
            if isinstance(item, Mapping) and item.get("type") == "observation_handle":
                handle = item
                break
    if handle is None:
        return result
    observation_id = str(handle.get("observation_id") or "").strip()
    archived = archive.get(observation_id)
    if archived is None:
        raise KeyError(f"unknown observation handle: {observation_id}")
    result["content"] = deepcopy(archived.original_result.get("content"))
    return result
