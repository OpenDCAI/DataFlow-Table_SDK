from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class HygieneMemoryRule:
    code: str
    family: str
    source: str
    description: str
    risk_level: str = "low"
    enabled_profiles: tuple[str, ...] = ("sdk_memory_v1",)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


HYGIENE_MEMORY_RULES: dict[str, HygieneMemoryRule] = {
    "string_array_where_with_mapped_nonstring_fill": HygieneMemoryRule(
        code="string_array_where_with_mapped_nonstring_fill",
        family="pandas_dtype_compat",
        source="offline_replay:T086",
        description=(
            "Cast temporary pandas StringDtype series to object before filling from mapped numeric/mixed values."
        ),
    ),
    "mapping_payload_join_uses_source_key_after_transform": HygieneMemoryRule(
        code="mapping_payload_join_uses_source_key_after_transform",
        family="mapping_lifecycle",
        source="offline_replay:T086",
        description=(
            "When a mapping table transforms a current column into target codes, later payload joins against "
            "the same mapping table should use the transformed target/code key."
        ),
    ),
    "merge_overlap_payload_used_as_unsuffixed_later_key": HygieneMemoryRule(
        code="merge_overlap_payload_used_as_unsuffixed_later_key",
        family="pandas_merge_suffix",
        source="offline_replay:T015",
        description=(
            "If a merge suffixes an overlapping payload column and later code uses the disappeared base name "
            "as a key, restore the base column explicitly from the suffixed columns."
        ),
    ),
    "multi_metric_groupby_pivot_drops_non_pivot_metrics": HygieneMemoryRule(
        code="multi_metric_groupby_pivot_drops_non_pivot_metrics",
        family="groupby_pivot_semantics",
        source="offline_replay:T034",
        description=(
            "When a multi-metric groupby is followed by a pivot of one metric, preserve the other requested "
            "aggregate metrics as index/output columns instead of collapsing the result to a single pivot row."
        ),
    ),
    "mapping_merge_on_left_key_missing_from_right": HygieneMemoryRule(
        code="mapping_merge_on_left_key_missing_from_right",
        family="schema_linking",
        source="online_replay:T034",
        description=(
            "When a merge uses on=<left key> but the right mapping table exposes an equivalent differently named "
            "key, rewrite the call to explicit left_on/right_on."
        ),
    ),
    "public_composite_entity_match_full_key": HygieneMemoryRule(
        code="public_composite_entity_match_full_key",
        family="entity_matching",
        source="offline_replay:T082",
        description=(
            "When public text says matched same-entity rows are based on multiple columns, require the full "
            "composite key instead of merging on only the first obvious identifier."
        ),
    ),
    "public_entity_match_inner_join_default": HygieneMemoryRule(
        code="public_entity_match_inner_join_default",
        family="entity_matching",
        source="offline_replay:T082",
        description=(
            "Treat public matched-entity merge results as inner joins unless the task explicitly preserves "
            "unmatched left rows."
        ),
    ),
    "aggregate_average_alias_public_schema": HygieneMemoryRule(
        code="aggregate_average_alias_public_schema",
        family="schema_binding",
        source="offline_replay:T083",
        description=(
            "Bind natural-language average aliases such as average_abv back to public source-column schema names "
            "such as abv_avg when the task asks for average/mean of raw columns."
        ),
    ),
    "formatted_missing_component_literals": HygieneMemoryRule(
        code="formatted_missing_component_literals",
        family="string_formatting",
        source="offline_replay:T085",
        description=(
            "Clear formatted output strings that embed literal missing components such as '(nan)' when the public "
            "format requires all components and no fallback text is provided."
        ),
    ),
    "public_rounded_numeric_output_columns": HygieneMemoryRule(
        code="public_rounded_numeric_output_columns",
        family="numeric_formatting",
        source="online_replay:T082",
        description=(
            "When public task text explicitly says an output numeric column is rounded to a fixed number of decimal "
            "places, round that named output column in the final artifact."
        ),
    ),
    "append_rows_preserve_derived_group_key": HygieneMemoryRule(
        code="append_rows_preserve_derived_group_key",
        family="append_groupby_lifecycle",
        source="online_replay:T043",
        description=(
            "When public rules derive a grouping key before appending new rows, fill that derived key on appended "
            "rows before the later groupby/count step and keep the newly added count column at the lifecycle tail."
        ),
    ),
    "groupby_count_preserve_later_columns": HygieneMemoryRule(
        code="groupby_count_preserve_later_columns",
        family="groupby_lifecycle",
        source="online_replay:T043",
        description=(
            "When a public workflow groups only to compute a count but later sorts or outputs non-key columns, "
            "preserve first-value payload columns during the count aggregation instead of returning a count-only table."
        ),
    ),
}


def enabled_hygiene_memory_rule_codes() -> set[str]:
    """Return enabled memory-backed hygiene rules for this run.

    This intentionally reads environment variables at call time so experiments can
    toggle memory rules without rebuilding the Agent or changing prompts.
    """

    profile = os.getenv("DF_PROCESSING_SDK_HYGIENE_MEMORY_PROFILE", "sdk_memory_v1").strip()
    if profile.lower() in {"0", "off", "false", "disabled", "none"}:
        enabled: set[str] = set()
    elif profile.lower() in {"all", "*"}:
        enabled = set(HYGIENE_MEMORY_RULES)
    else:
        enabled = {
            code
            for code, rule in HYGIENE_MEMORY_RULES.items()
            if profile in rule.enabled_profiles
        }

    explicit = os.getenv("DF_PROCESSING_SDK_HYGIENE_MEMORY_RULES", "").strip()
    if explicit:
        enabled = {item.strip() for item in explicit.split(",") if item.strip()}

    disabled = os.getenv("DF_PROCESSING_SDK_DISABLE_HYGIENE_MEMORY_RULES", "").strip()
    if disabled:
        enabled -= {item.strip() for item in disabled.split(",") if item.strip()}

    config_path = os.getenv("DF_PROCESSING_SDK_HYGIENE_MEMORY_CONFIG", "").strip()
    if config_path:
        try:
            data = json.loads(Path(config_path).read_text(encoding="utf-8"))
        except Exception:
            data = {}
        config_enabled = data.get("enabled_rule_codes")
        if isinstance(config_enabled, list):
            enabled = {str(item).strip() for item in config_enabled if str(item).strip()}
        config_disabled = data.get("disabled_rule_codes")
        if isinstance(config_disabled, list):
            enabled -= {str(item).strip() for item in config_disabled if str(item).strip()}

    return {code for code in enabled if code in HYGIENE_MEMORY_RULES}


def is_hygiene_memory_rule_enabled(code: str) -> bool:
    return code in enabled_hygiene_memory_rule_codes()


def hygiene_memory_rule_metadata(code: str) -> dict[str, Any]:
    rule = HYGIENE_MEMORY_RULES.get(code)
    return rule.to_dict() if rule else {}


def enabled_hygiene_memory_manifest() -> dict[str, Any]:
    enabled = enabled_hygiene_memory_rule_codes()
    return {
        "schema_version": "tableflow.sdk_hygiene_memory.v1",
        "profile": os.getenv("DF_PROCESSING_SDK_HYGIENE_MEMORY_PROFILE", "sdk_memory_v1"),
        "enabled_rule_codes": sorted(enabled),
        "enabled_rules": [
            HYGIENE_MEMORY_RULES[code].to_dict()
            for code in sorted(enabled)
        ],
    }


def write_enabled_hygiene_memory_manifest(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(enabled_hygiene_memory_manifest(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
