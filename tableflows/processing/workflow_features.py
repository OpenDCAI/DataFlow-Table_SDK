from __future__ import annotations

import os
import hashlib
from pathlib import Path
from typing import Any

import yaml


DEFAULT_WORKFLOW_FEATURES: dict[str, bool] = {
    "agent_runtime_contract": True,
    "grounding": True,
    "plan_ir": True,
    "public_validators": True,
    "operator_skills": True,
}


def load_workflow_features(
    *,
    preset: str | None = None,
    overrides: dict[str, bool | None] | None = None,
    variants_path: str | Path | None = None,
) -> dict[str, Any]:
    """Load auditable workflow feature switches for ablation runs."""

    preset_name = preset or os.getenv("DF_PROCESSING_WORKFLOW_PRESET", "trusted_full")
    source_path = _default_variants_path() if variants_path is None else Path(variants_path)
    variant_config = _load_variant_config(source_path)
    variants = variant_config.get("workflow_presets", {})
    preset_features = variants.get(preset_name, {})
    if not isinstance(preset_features, dict):
        raise ValueError(f"Workflow preset must map to a dict: {preset_name}")

    features = dict(DEFAULT_WORKFLOW_FEATURES)
    for key, value in preset_features.items():
        if key in features:
            features[key] = bool(value)

    for key, value in (overrides or {}).items():
        if key not in features or value is None:
            continue
        features[key] = bool(value)

    if not features["grounding"]:
        features["plan_ir"] = False
        features["operator_skills"] = False
    if not features["plan_ir"]:
        features["operator_skills"] = False

    feature_provenance = variant_config.get("feature_provenance", {})
    enabled_feature_provenance = {
        name: value
        for name, value in feature_provenance.items()
        if features.get(name) and isinstance(value, dict)
    }
    preset_metadata = {
        key: value
        for key, value in preset_features.items()
        if key not in DEFAULT_WORKFLOW_FEATURES
    }

    return {
        "schema_version": "p5.workflow_features.v1",
        "preset": preset_name,
        "features": features,
        "preset_metadata": preset_metadata,
        "feature_provenance": feature_provenance,
        "enabled_feature_provenance": enabled_feature_provenance,
        "ablation_ladder": variant_config.get("ablation_ladder", []),
        "source": str(source_path),
        "source_sha256": _file_sha256(source_path),
    }


def _load_variant_config(variants_path: str | Path | None) -> dict[str, Any]:
    path = _default_variants_path() if variants_path is None else Path(variants_path)
    if not path.is_file():
        return {"workflow_presets": {}}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return {"workflow_presets": {}}
    if "workflow_presets" in data:
        presets = data.get("workflow_presets")
        return {
            **data,
            "workflow_presets": presets if isinstance(presets, dict) else {},
        }
    return {"workflow_presets": data}


def _load_variants(variants_path: str | Path | None) -> dict[str, Any]:
    return _load_variant_config(variants_path).get("workflow_presets", {})


def _default_variants_path() -> Path:
    return Path(__file__).with_name("workflow_variants.yaml")


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
