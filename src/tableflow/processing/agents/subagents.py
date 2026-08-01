from __future__ import annotations

from claude_agent_sdk import AgentDefinition

from ..runtime.config import SDKProcessingConfig
from ..prompts.system_prompts import (
    ARTIFACT_FINALIZER_SYSTEM,
    CODE_GENERATOR_SYSTEM,
    CSV_NUMERIC_ORDER_REVIEWER_SYSTEM,
    CSV_RULE_BINDER_SYSTEM,
    CSV_SCHEMA_PROJECTOR_SYSTEM,
    INTENT_PROFILER_SYSTEM,
    PLAN_DECOMPOSER_SYSTEM,
    TABULAR_OPTIMIZER_SYSTEM,
    WORKBOOK_EDITOR_SYSTEM,
)


SUBAGENT_TOOLSET = [
    "mcp__table_processing__list_input_files",
    "mcp__table_processing__describe_tabular_input",
    "mcp__table_processing__preview_rows",
    "mcp__table_processing__column_stats",
    "mcp__table_processing__value_counts",
    "mcp__table_processing__infer_join_keys",
    "mcp__table_processing__inspect_workbook",
    "mcp__table_processing__inspect_sheet",
    "mcp__table_processing__formula_cells",
]


def build_subagents(cfg: SDKProcessingConfig) -> dict[str, AgentDefinition]:
    return {
        "intent_profiler": AgentDefinition(
            description=(
                "Intent-understanding plus data-profiling specialist for one table-processing task. "
                "Extracts public task contract, required columns, and ambiguity notes."
            ),
            prompt=INTENT_PROFILER_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("intent_profiler"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
        "plan_decomposer": AgentDefinition(
            description=(
                "Execution-planning specialist that converts public evidence into a compact operation plan."
            ),
            prompt=PLAN_DECOMPOSER_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("plan_decomposer"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
        "tabular_optimizer": AgentDefinition(
            description=(
                "Correctness-first tabular optimizer. Reviews typed IR, public profiles, join "
                "cardinality, logical equivalence, physical lowering, and resource guards."
            ),
            prompt=TABULAR_OPTIMIZER_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("tabular_optimizer"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
        "csv_rule_binder": AgentDefinition(
            description=(
                "CSV numbered-rule binding specialist. Produces a rule ledger, column lifecycle, "
                "join/groupby grain, and final projection contract before code generation."
            ),
            prompt=CSV_RULE_BINDER_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("csv_rule_binder"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
        "csv_schema_projector": AgentDefinition(
            description=(
                "CSV schema-projection specialist. Reviews column lifecycle, deleted/replaced "
                "source columns, helper cleanup, pivot row-index placement, and final projection."
            ),
            prompt=CSV_SCHEMA_PROJECTOR_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("csv_schema_projector"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
        "csv_numeric_order_reviewer": AgentDefinition(
            description=(
                "CSV numeric and ordering specialist. Reviews join type, fill populations, "
                "rounding, z-score/min-max, pivot orientation, and stable tie ordering."
            ),
            prompt=CSV_NUMERIC_ORDER_REVIEWER_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("csv_numeric_order_reviewer"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
        "workbook_editor": AgentDefinition(
            description=(
                "Workbook route specialist. Chooses formula/value/style/range edit strategy and "
                "binds target sheets/ranges while preserving workbook structure."
            ),
            prompt=WORKBOOK_EDITOR_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("workbook_editor"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
        "code_generator": AgentDefinition(
            description=(
                "Deterministic table-processing code generator that writes the final Python CLI script "
                "from inspected public evidence and the operation plan."
            ),
            prompt=CODE_GENERATOR_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("code_generator"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
        "artifact_finalizer": AgentDefinition(
            description=(
                "Output artifact finalizer. Reviews final script discipline for CSV/workbook output "
                "files, helper cleanup, final projection/range, and write location."
            ),
            prompt=ARTIFACT_FINALIZER_SYSTEM,
            tools=SUBAGENT_TOOLSET,
            model=cfg.subagent_model_for_node("artifact_finalizer"),
            maxTurns=cfg.subagent_max_turns,
            effort=cfg.effort,
        ),
    }
