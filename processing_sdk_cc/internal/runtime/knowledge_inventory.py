from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .guardrail_registry import build_guardrail_catalog
from .hygiene_memory import enabled_hygiene_memory_manifest
from .internalized_principles import internalized_principles_manifest
from .lesson_bank import lesson_bank_manifest
from .skill_registry import skill_registry_manifest


def build_knowledge_inventory() -> dict[str, Any]:
    guardrails = build_guardrail_catalog()
    deterministic = [
        item
        for item in guardrails.get("guardrails", [])
        if isinstance(item, dict)
        and str(item.get("stage")) in {"deterministic_finalizer", "code_hygiene"}
    ]
    lessons = lesson_bank_manifest()
    skills = skill_registry_manifest()
    principles = internalized_principles_manifest()
    hygiene = enabled_hygiene_memory_manifest()
    return {
        "schema_version": "dataflow.sdk_knowledge_inventory.v1",
        "categories": {
            "internalized_principles": {
                "description": "Small general workflow behavior injected into the SDK route.",
                "count": principles.get("principle_count", 0),
                "items": principles.get("principles", []),
            },
            "external_lessons": {
                "description": "Sparse reusable failure experience with public evidence and deny gates.",
                "count": lessons.get("lesson_count", 0),
                "items": lessons.get("lessons", []),
            },
            "reusable_skills": {
                "description": "Reusable table methods selected before sparse lessons.",
                "count": skills.get("skill_count", 0),
                "items": skills.get("skills", []),
            },
            "deterministic_operators": {
                "description": "Python hygiene/finalizer operators that execute deterministic checks or artifact cleanup.",
                "count": len(deterministic),
                "items": deterministic,
            },
            "hygiene_memory": {
                "description": "Toggleable deterministic memory-backed hygiene rule metadata.",
                "count": len(hygiene.get("enabled_rule_codes", [])),
                "items": hygiene.get("enabled_rules", []),
            },
            "retired_rules": {
                "description": "Rules excluded from runtime when they require task ids, expected values, hidden answers, or unverifiable dataset-specific branches.",
                "count": 0,
                "items": [],
            },
        },
        "runtime_policy": [
            "promote only compact general behavior into internalized principles",
            "represent sparse experience as YAML lessons with evidence/deny gates",
            "keep deterministic Python focused on matching, sanitizing, finalizing, and reporting",
            "retire rules that cannot be expressed without task-id or expected-value dependence",
        ],
    }


def write_knowledge_inventory(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(build_knowledge_inventory(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
