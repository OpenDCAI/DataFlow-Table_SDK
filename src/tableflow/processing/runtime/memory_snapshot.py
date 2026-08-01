from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .evidence_normalization import public_evidence_alias_manifest
from ..memory.experience_replay import experience_replay_manifest
from .guardrail_registry import build_guardrail_catalog
from .hygiene_memory import enabled_hygiene_memory_manifest
from .internalized_principles import internalized_principles_manifest
from .knowledge_inventory import build_knowledge_inventory
from .lesson_bank import lesson_bank_manifest, load_lesson_bank
from .lesson_recall import lesson_recall_manifest
from ..memory.lesson_registry import lesson_registry_manifest
from .reflection_router import reflection_manifest
from .skill_registry import skill_registry_manifest


_TRACKED_ENV_VARS = (
    "DF_PROCESSING_SDK_DISABLE_INTERNALIZED_PRINCIPLES",
    "DF_PROCESSING_SDK_DISABLE_SKILLS",
    "DF_PROCESSING_SDK_DISABLE_LESSON_BANK",
    "DF_PROCESSING_SDK_DISABLE_EXPERIENCE_REPLAY",
    "DF_PROCESSING_SDK_DISABLE_LESSONS",
    "DF_PROCESSING_SDK_ENABLE_ONLY_LESSONS",
    "DF_PROCESSING_SDK_INITIAL_SKILL_MATCHES",
    "DF_PROCESSING_SDK_INITIAL_LESSON_MATCHES",
    "DF_PROCESSING_SDK_WORKER_LESSON_RESERVED_MATCHES",
    "DF_PROCESSING_SDK_REPLAY_LESSON_BUDGET",
    "DF_PROCESSING_SDK_REPLAY_CHECKLIST_BUDGET",
    "DF_PROCESSING_SDK_REPLAY_REPAIR_BIAS_BUDGET",
    "DF_PROCESSING_SDK_MEMORY_PROFILE",
    "DF_PROCESSING_SDK_SHORT_CONTEXT",
    "DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT",
    "DF_PROCESSING_SDK_HYGIENE_MEMORY_PROFILE",
    "DF_PROCESSING_SDK_HYGIENE_MEMORY_RULES",
    "DF_PROCESSING_SDK_DISABLE_HYGIENE_MEMORY_RULES",
    "DF_PROCESSING_SDK_HYGIENE_MEMORY_CONFIG",
    "DF_PROCESSING_SDK_SEMANTIC_GATE",
)


def build_memory_manifests(*, reload_lessons: bool = False) -> dict[str, dict[str, Any]]:
    if reload_lessons:
        load_lesson_bank(reload=True)
    return {
        "internalized_principles": internalized_principles_manifest(),
        "skill_registry": skill_registry_manifest(),
        "lesson_bank": lesson_bank_manifest(),
        "lesson_recall": lesson_recall_manifest(),
        "builtin_lesson_registry": lesson_registry_manifest(),
        "hygiene_memory": enabled_hygiene_memory_manifest(),
        "experience_replay": experience_replay_manifest(),
        "public_evidence_aliases": public_evidence_alias_manifest(),
        "reflection_router": reflection_manifest(),
        "guardrail_catalog": build_guardrail_catalog(),
        "knowledge_inventory": build_knowledge_inventory(),
    }


def build_memory_snapshot(*, reload_lessons: bool = False) -> dict[str, Any]:
    manifests = build_memory_manifests(reload_lessons=reload_lessons)
    component_hashes = {
        name: _hash_payload(payload)
        for name, payload in sorted(manifests.items())
    }
    counts = {
        "internalized_principles": int(manifests["internalized_principles"].get("principle_count") or 0),
        "skills": int(manifests["skill_registry"].get("skill_count") or 0),
        "lesson_bank_lessons": int(manifests["lesson_bank"].get("lesson_count") or 0),
        "lesson_recall_family_aliases": len(manifests["lesson_recall"].get("family_aliases", {}) or {}),
        "builtin_lessons": int(manifests["builtin_lesson_registry"].get("lesson_count") or 0),
        "hygiene_rules": len(manifests["hygiene_memory"].get("enabled_rule_codes", []) or []),
        "experience_replay_groups": int(
            manifests["experience_replay"].get("legacy_compact_replay_group_count") or 0
        ),
        "public_evidence_canonical_labels": int(manifests["public_evidence_aliases"].get("canonical_count") or 0),
        "public_evidence_aliases": int(manifests["public_evidence_aliases"].get("alias_count") or 0),
        "guardrails": int(manifests["guardrail_catalog"].get("guardrail_count") or 0),
        "reflection_families": len(manifests["reflection_router"].get("known_failure_families", []) or []),
    }
    tracked_env = {
        name: os.getenv(name, "")
        for name in _TRACKED_ENV_VARS
        if os.getenv(name, "") != ""
    }
    identity_payload = {
        "component_hashes": component_hashes,
        "counts": counts,
        "tracked_env": tracked_env,
    }
    return {
        "schema_version": "dataflow.sdk_memory_snapshot.v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "combined_hash": _hash_payload(identity_payload),
        "component_hashes": component_hashes,
        "counts": counts,
        "tracked_env": tracked_env,
        "policy": [
            "hash all runtime memory components that can affect lesson, skill, hygiene, or evidence-gate behavior",
            "track only non-secret memory-related environment switches",
            "record this snapshot in benchmark summaries so result changes can be attributed to memory/config changes",
        ],
    }


def write_memory_snapshot(path: str | Path, *, reload_lessons: bool = False) -> dict[str, Any]:
    snapshot = build_memory_snapshot(reload_lessons=reload_lessons)
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    return snapshot


def _hash_payload(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
