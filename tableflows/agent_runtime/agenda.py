from __future__ import annotations

import json
import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from tableflows.agent_runtime.interactive_state import AgentAction, InteractiveTableAgentState, ToolObservation
from tableflows.contracts import OutputContract, TaskContract


class RuntimeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceStatus(str, Enum):
    MISSING = "missing"
    CANDIDATE = "candidate"
    VERIFIED = "verified"
    BLOCKED = "blocked"
    NOT_APPLICABLE = "not_applicable"


class EvidenceSlot(RuntimeModel):
    slot_id: str
    family: str
    status: EvidenceStatus = EvidenceStatus.MISSING
    required: bool = True
    evidence: dict[str, Any] = Field(default_factory=dict)
    source_tool: str = ""
    confidence: float = 0.0
    blocking_reason: str = ""
    dependencies: list[str] = Field(default_factory=list)


class ActionRecommendation(RuntimeModel):
    action: str
    reason: str = ""
    arguments_hint: dict[str, Any] = Field(default_factory=dict)
    priority: int = 0


class ActionMask(RuntimeModel):
    allowed_actions: list[str] = Field(default_factory=list)
    recommended_actions: list[ActionRecommendation] = Field(default_factory=list)
    forbidden_actions: list[ActionRecommendation] = Field(default_factory=list)
    reason: str = ""
    current_phase: str = ""
    next_missing_evidence: list[str] = Field(default_factory=list)


class ActionTaskStatus(str, Enum):
    PENDING = "pending"
    FILLED = "filled"
    EXECUTED = "executed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


class ArgumentSpec(RuntimeModel):
    name: str
    required: bool = True
    kind: str = "any"
    description: str = ""
    candidate_values: list[Any] = Field(default_factory=list)
    default: Any = None


class ArgumentFillResult(RuntimeModel):
    can_fill: bool = False
    arguments: dict[str, Any] = Field(default_factory=dict)
    ambiguities: list[str] = Field(default_factory=list)
    needed_observation: str = ""
    reason: str = ""


class ActionTask(RuntimeModel):
    task_id: str
    action_family: Literal[
        "inspect_table",
        "infer_join_keys",
        "try_join",
        "diagnose_mapping_coverage",
        "try_groupby",
        "apply_groupwise_mode_fill",
        "try_filter",
        "try_sort",
        "check_final_schema",
        "validate_intermediate",
        "finalize",
        "fail",
        "run_python_cell",
    ]
    target_evidence_slot: str = ""
    required_arguments: list[ArgumentSpec] = Field(default_factory=list)
    candidate_arguments: dict[str, Any] = Field(default_factory=dict)
    forbidden_arguments: dict[str, Any] = Field(default_factory=dict)
    source_contract_fields: dict[str, Any] = Field(default_factory=dict)
    status: ActionTaskStatus = ActionTaskStatus.PENDING
    reason: str = ""


class ActionTaskQueue(RuntimeModel):
    tasks: list[ActionTask] = Field(default_factory=list)

    def append(self, task: ActionTask) -> None:
        self.tasks.append(task)


class ProgressReport(RuntimeModel):
    new_verified_slots: list[str] = Field(default_factory=list)
    newly_blocked_slots: list[str] = Field(default_factory=list)
    repeated_action_count: int = 0
    no_progress_steps: int = 0
    remaining_required_slots: list[str] = Field(default_factory=list)
    progress_score: float = 0.0


class EvidenceAgenda(RuntimeModel):
    slots: list[EvidenceSlot] = Field(default_factory=list)
    no_progress_steps: int = 0
    repeated_action_count: int = 0
    step_count: int = 0

    def get(self, slot_id: str) -> EvidenceSlot | None:
        for slot in self.slots:
            if slot.slot_id == slot_id:
                return slot
        return None

    def required_slots(self) -> list[EvidenceSlot]:
        return [slot for slot in self.slots if slot.required and slot.status != EvidenceStatus.NOT_APPLICABLE]

    def remaining_required_slots(self) -> list[EvidenceSlot]:
        return [slot for slot in self.required_slots() if slot.status != EvidenceStatus.VERIFIED]

    def next_missing_slots(self) -> list[EvidenceSlot]:
        blocked_dependencies = {
            slot.slot_id
            for slot in self.slots
            if slot.status in {EvidenceStatus.MISSING, EvidenceStatus.CANDIDATE, EvidenceStatus.BLOCKED}
        }
        ready: list[EvidenceSlot] = []
        for slot in self.remaining_required_slots():
            if all(dep not in blocked_dependencies for dep in slot.dependencies):
                ready.append(slot)
        return ready or self.remaining_required_slots()

    def all_required_verified(self) -> bool:
        return not self.remaining_required_slots()

    def mark(
        self,
        slot_id: str,
        status: EvidenceStatus,
        *,
        evidence: dict[str, Any] | None = None,
        source_tool: str = "",
        confidence: float = 1.0,
        blocking_reason: str = "",
    ) -> None:
        slot = self.get(slot_id)
        if slot is None:
            return
        slot.status = status
        if evidence:
            slot.evidence = evidence
        if source_tool:
            slot.source_tool = source_tool
        slot.confidence = max(slot.confidence, confidence)
        if blocking_reason:
            slot.blocking_reason = blocking_reason

    def prompt_summary(self) -> dict[str, Any]:
        return {
            "required_evidence": [
                {
                    "slot": slot.slot_id,
                    "family": slot.family,
                    "status": slot.status.value,
                    "required": slot.required,
                    "source_tool": slot.source_tool,
                    "evidence": slot.evidence,
                    "blocking_reason": slot.blocking_reason,
                    "dependencies": slot.dependencies,
                }
                for slot in self.slots
            ],
            "next_missing_evidence": [slot.slot_id for slot in self.next_missing_slots()],
            "remaining_required_slots": [slot.slot_id for slot in self.remaining_required_slots()],
            "no_progress_steps": self.no_progress_steps,
            "repeated_action_count": self.repeated_action_count,
        }


def _task_text_requires(text: str, tokens: list[str]) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in tokens)


class AgendaBuilder:
    @staticmethod
    def build_initial_agenda(
        task_context: dict[str, Any],
        task_contract: TaskContract,
        output_contract: OutputContract,
        profiles: list[dict[str, Any]] | None = None,
    ) -> EvidenceAgenda:
        text = task_contract.task_text or str(task_context.get("target_en") or "")
        profiles = profiles or list(task_context.get("profiles") or [])
        slots: list[EvidenceSlot] = [
            EvidenceSlot(slot_id="input_tables_inspected", family="input", required=True),
            EvidenceSlot(slot_id="required_columns_verified", family="schema", required=bool(task_contract.required_columns)),
        ]

        public_columns = {
            str(col.get("name"))
            for profile in profiles
            for col in profile.get("columns", [])
            if isinstance(col, dict) and col.get("name")
        }
        if task_contract.required_columns:
            missing = [col for col in task_contract.required_columns if col not in public_columns]
            if not missing:
                slots[1].status = EvidenceStatus.VERIFIED
                slots[1].evidence = {"required_columns": task_contract.required_columns, "profile_column_count": len(public_columns)}
                slots[1].source_tool = "public_profiles"
                slots[1].confidence = 0.9
            else:
                slots[1].status = EvidenceStatus.CANDIDATE
                slots[1].evidence = {"missing_in_profiles": missing[:20], "profile_column_count": len(public_columns)}

        requires_join = bool(task_contract.join_contracts or task_contract.joins or task_contract.join_keys) or _task_text_requires(
            text,
            [" join", "merge", "match", "mapping relationship", "corresponding", "based on input"],
        )
        if requires_join:
            slots.extend(
                [
                    EvidenceSlot(slot_id="join_key_verified", family="join", required=True, dependencies=["input_tables_inspected"]),
                    EvidenceSlot(slot_id="join_cardinality_checked", family="join", required=True, dependencies=["join_key_verified"]),
                ]
            )

        requires_aggregation = bool(task_contract.aggregation_contracts or task_contract.groupby_keys or task_contract.aggregation_functions) or _task_text_requires(
            text,
            ["group by", "groupby", "aggregate", "aggregation", "sum of", "average", "mean", "count", "pivot"],
        )
        if requires_aggregation:
            slots.extend(
                [
                    EvidenceSlot(slot_id="aggregation_grain_verified", family="aggregation", required=True, dependencies=["input_tables_inspected"]),
                    EvidenceSlot(slot_id="aggregation_preview_checked", family="aggregation", required=True, dependencies=["aggregation_grain_verified"]),
                ]
            )

        requires_filter = bool(task_contract.filters) or _task_text_requires(text, ["filter", "retain only", "where ", "greater than", "less than"])
        if requires_filter:
            slots.append(EvidenceSlot(slot_id="filter_condition_checked", family="filter", required=True, dependencies=["input_tables_inspected"]))

        requires_numeric = bool(task_contract.numeric_rules or task_contract.normalization_rules or task_contract.numeric_definition_contracts) or _task_text_requires(
            text,
            ["normalize", "z-score", "z score", "min-max", "calculated as", "round", "decimal"],
        )
        if requires_numeric:
            slots.append(EvidenceSlot(slot_id="numeric_formula_checked", family="numeric", required=True, dependencies=["input_tables_inspected"]))

        requires_sort = bool(task_contract.sort_rules or task_contract.sort_contracts or output_contract.sort_keys) or _task_text_requires(
            text,
            ["sort", "top ", "highest", "lowest", "rank"],
        )
        if requires_sort:
            slots.append(EvidenceSlot(slot_id="sort_rule_checked", family="sort", required=True, dependencies=["input_tables_inspected"]))

        requires_fallback = bool(task_contract.null_fallback_rules or task_contract.fallback_contracts) or _task_text_requires(
            text,
            ["missing", "null", "fallback", "fill", "unmatched"],
        )
        if requires_fallback:
            slots.append(EvidenceSlot(slot_id="fallback_semantics_checked", family="fallback", required=True, dependencies=["input_tables_inspected"]))

        expected_columns = list(output_contract.expected_columns or [])
        if output_contract.projection_contract and output_contract.projection_contract.expected_columns:
            expected_columns = list(output_contract.projection_contract.expected_columns)
        if expected_columns or output_contract.exact_column_order:
            slots.extend(
                [
                    EvidenceSlot(slot_id="final_projection_checked", family="projection", required=True, dependencies=["input_tables_inspected"]),
                    EvidenceSlot(slot_id="output_schema_checked", family="output", required=True, dependencies=["final_projection_checked"]),
                ]
            )

        return EvidenceAgenda(slots=slots)


def _latest_table_ref(state: InteractiveTableAgentState) -> str:
    if state.intermediate_artifacts:
        return state.intermediate_artifacts[-1]
    if state.input_files:
        return state.input_files[0]
    return ""


def _table_columns(state: InteractiveTableAgentState, table_ref: str) -> list[str]:
    if table_ref in state.table_profiles:
        return [str(col) for col in state.table_profiles[table_ref].get("columns", [])]
    for step in reversed(state.executed_steps):
        data = step.observation.data or {}
        operation = data.get("operation") or {}
        if step.observation.artifact_path == table_ref or operation.get("artifact_path") == table_ref or data.get("path") == table_ref:
            columns = data.get("columns") or (data.get("preview") or {}).get("columns") or []
            return [str(col) for col in columns]
    return []


def _sort_contract_payload(task_contract: TaskContract | None, output_contract: OutputContract | None) -> list[dict[str, Any]]:
    keys: list[dict[str, Any]] = []
    if output_contract:
        keys.extend([dict(item) for item in (output_contract.sort_keys or [])])
    if task_contract:
        keys.extend([dict(item) for item in (task_contract.sort_rules or [])])
        for contract in task_contract.sort_contracts or []:
            keys.extend([dict(item) for item in (contract.sort_keys or [])])
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in keys:
        column = str(item.get("column") or "").strip()
        direction = str(item.get("direction") or "asc").strip().lower()
        if not column:
            continue
        key = (column, direction)
        if key in seen:
            continue
        seen.add(key)
        deduped.append({"column": column, "direction": direction})
    return deduped


def _first_explicit_join_contract(task_contract: TaskContract | None) -> dict[str, Any]:
    if not task_contract:
        return {}
    for contract in task_contract.join_contracts or []:
        left = str(contract.left_table or "").strip()
        right = str(contract.right_table or "").strip()
        left_on = [str(col) for col in (contract.left_on or []) if str(col).strip()]
        right_on = [str(col) for col in (contract.right_on or []) if str(col).strip()]
        if left and right and left_on and right_on:
            return {
                "left_path": left,
                "right_path": right,
                "left_key": left_on,
                "right_key": right_on,
                "how": contract.how or "inner",
            }
    return {}


class AgendaScheduler:
    """Deterministically schedules the next action family from agenda state.

    Stage8F intentionally keeps models out of long-horizon action selection.
    The model may still fill ambiguous arguments, but this scheduler owns the
    next action family and the target evidence slot.
    """

    @classmethod
    def next_action_task(
        cls,
        state: InteractiveTableAgentState,
        agenda: EvidenceAgenda,
        *,
        task_contract: TaskContract | None = None,
        output_contract: OutputContract | None = None,
    ) -> ActionTask:
        blocked = [slot for slot in agenda.required_slots() if slot.status == EvidenceStatus.BLOCKED]
        if blocked:
            return ActionTask(
                task_id=state.task_id,
                action_family="fail",
                target_evidence_slot=blocked[0].slot_id,
                status=ActionTaskStatus.BLOCKED,
                reason=blocked[0].blocking_reason or "required evidence is blocked",
            )
        remaining = agenda.remaining_required_slots()
        if not remaining:
            return ActionTask(
                task_id=state.task_id,
                action_family="finalize",
                target_evidence_slot="finalize",
                reason="all required evidence slots are verified",
            )
        if cls._only_output_schema_remains(remaining):
            return ActionTask(
                task_id=state.task_id,
                action_family="finalize",
                target_evidence_slot="output_schema_checked",
                reason="upstream evidence is verified; final output must be produced before schema check",
            )

        slot = agenda.next_missing_slots()[0]
        if slot.slot_id == "input_tables_inspected":
            return cls._task("inspect_table", state, slot, {"path": state.input_files[0] if state.input_files else ""})
        if slot.slot_id == "required_columns_verified":
            return cls._task("inspect_table", state, slot, {"path": state.input_files[0] if state.input_files else ""})
        if slot.family == "join":
            if slot.slot_id == "join_key_verified" and not (state.candidate_keys or (slot.evidence or {}).get("top_candidates")):
                explicit = _first_explicit_join_contract(task_contract)
                args = explicit or cls._first_two_inputs(state)
                return cls._task("infer_join_keys", state, slot, args)
            args = cls._join_args(state, task_contract)
            return cls._task("try_join", state, slot, args)
        if slot.family == "aggregation":
            return cls._task("try_groupby", state, slot, {"path_or_temp_table": _latest_table_ref(state)})
        if slot.family == "fallback":
            return cls._task("apply_groupwise_mode_fill", state, slot, cls._fallback_args(state))
        if slot.family == "filter":
            return cls._task("try_filter", state, slot, {"path_or_temp_table": _latest_table_ref(state)})
        if slot.family == "numeric":
            return cls._task("run_python_cell", state, slot, {})
        if slot.family == "sort":
            return cls._task("try_sort", state, slot, cls._sort_args(state, task_contract, output_contract))
        if slot.family == "projection":
            expected = list(output_contract.expected_columns or []) if output_contract else []
            if output_contract and output_contract.projection_contract and output_contract.projection_contract.expected_columns:
                expected = list(output_contract.projection_contract.expected_columns)
            return cls._task("validate_intermediate", state, slot, {"path_or_temp_table": _latest_table_ref(state), "required_columns": expected})
        if slot.family == "output":
            return cls._task("check_final_schema", state, slot, {"output_path": "gt.csv"})
        return ActionTask(
            task_id=state.task_id,
            action_family="fail",
            target_evidence_slot=slot.slot_id,
            status=ActionTaskStatus.BLOCKED,
            reason=f"no safe scheduled action for evidence family {slot.family}",
        )

    @staticmethod
    def _only_output_schema_remains(slots: list[EvidenceSlot]) -> bool:
        return bool(slots) and all(slot.slot_id == "output_schema_checked" for slot in slots)

    @staticmethod
    def _task(action_family: str, state: InteractiveTableAgentState, slot: EvidenceSlot, candidate_arguments: dict[str, Any]) -> ActionTask:
        specs = {
            "inspect_table": [ArgumentSpec(name="path", kind="table_ref")],
            "infer_join_keys": [ArgumentSpec(name="left_path", kind="table_ref"), ArgumentSpec(name="right_path", kind="table_ref")],
            "try_join": [
                ArgumentSpec(name="left_path", kind="table_ref"),
                ArgumentSpec(name="right_path", kind="table_ref"),
                ArgumentSpec(name="left_key", kind="columns"),
                ArgumentSpec(name="right_key", kind="columns"),
                ArgumentSpec(name="how", required=False, kind="join_how", default="inner"),
            ],
            "try_groupby": [
                ArgumentSpec(name="path_or_temp_table", kind="table_ref"),
                ArgumentSpec(name="keys", kind="columns"),
                ArgumentSpec(name="aggregations", kind="aggregation_list"),
            ],
            "apply_groupwise_mode_fill": [
                ArgumentSpec(name="table_ref", kind="table_ref"),
                ArgumentSpec(name="group_keys", kind="columns"),
                ArgumentSpec(name="target_column", kind="column"),
                ArgumentSpec(name="tie_policy", required=False, kind="string", default="first"),
                ArgumentSpec(name="fallback_value", required=False, kind="any"),
            ],
            "try_filter": [ArgumentSpec(name="path_or_temp_table", kind="table_ref"), ArgumentSpec(name="condition", kind="filter_condition")],
            "try_sort": [
                ArgumentSpec(name="path_or_temp_table", kind="table_ref"),
                ArgumentSpec(name="keys", kind="columns"),
                ArgumentSpec(name="ascending", kind="bool_list"),
            ],
            "validate_intermediate": [
                ArgumentSpec(name="path_or_temp_table", kind="table_ref"),
                ArgumentSpec(name="required_columns", required=False, kind="columns"),
            ],
            "check_final_schema": [ArgumentSpec(name="output_path", kind="path", default="gt.csv")],
            "run_python_cell": [ArgumentSpec(name="code", kind="python_code")],
            "finalize": [],
            "fail": [ArgumentSpec(name="reason", kind="string")],
        }
        columns = _table_columns(state, str(candidate_arguments.get("path_or_temp_table") or candidate_arguments.get("table_ref") or candidate_arguments.get("path") or ""))
        return ActionTask(
            task_id=state.task_id,
            action_family=action_family,  # type: ignore[arg-type]
            target_evidence_slot=slot.slot_id,
            required_arguments=specs.get(action_family, []),
            candidate_arguments=candidate_arguments,
            source_contract_fields={"candidate_columns": columns, "input_files": state.input_files, "intermediate_artifacts": state.intermediate_artifacts},
            reason=f"scheduled to verify {slot.slot_id}",
        )

    @staticmethod
    def _first_two_inputs(state: InteractiveTableAgentState) -> dict[str, Any]:
        files = list(state.input_files)
        return {"left_path": files[0] if files else "", "right_path": files[1] if len(files) > 1 else ""}

    @classmethod
    def _join_args(cls, state: InteractiveTableAgentState, task_contract: TaskContract | None) -> dict[str, Any]:
        explicit = _first_explicit_join_contract(task_contract)
        if explicit:
            return explicit
        candidates = list(state.candidate_keys or [])
        if candidates:
            top = candidates[0]
            return {
                "left_path": top.get("left_table") or top.get("left_path") or "",
                "right_path": top.get("right_table") or top.get("right_path") or "",
                "left_key": top.get("left_key") or top.get("left_column") or "",
                "right_key": top.get("right_key") or top.get("right_column") or "",
                "how": "inner",
            }
        return {**cls._first_two_inputs(state), "how": "inner"}

    @staticmethod
    def _fallback_args(state: InteractiveTableAgentState) -> dict[str, Any]:
        text = state.task_text
        target_match = re.search(r"missing values in the ([A-Za-z0-9_ .-]+?) field", text, re.I)
        group_match = re.search(r"within the same ([A-Za-z0-9_ .-]+?)(?:;|,|\\.|\\s)", text, re.I)
        fallback_value: Any = None
        if re.search(r"fill (?:with|them with) 0|fallback(?: value)? (?:is )?0", text, re.I):
            fallback_value = 0
        return {
            "table_ref": _latest_table_ref(state),
            "group_keys": [group_match.group(1).strip()] if group_match else [],
            "target_column": target_match.group(1).strip() if target_match else "",
            "tie_policy": "first",
            "fallback_value": fallback_value,
        }

    @staticmethod
    def _sort_args(state: InteractiveTableAgentState, task_contract: TaskContract | None, output_contract: OutputContract | None) -> dict[str, Any]:
        table_ref = _latest_table_ref(state)
        columns = set(_table_columns(state, table_ref))
        sort_items = _sort_contract_payload(task_contract, output_contract)
        filtered = [item for item in sort_items if not columns or item["column"] in columns]
        selected = filtered or sort_items
        return {
            "path_or_temp_table": table_ref,
            "keys": [item["column"] for item in selected],
            "ascending": [str(item.get("direction", "asc")).lower() != "desc" for item in selected],
        }


class AgendaUpdater:
    @staticmethod
    def update(agenda: EvidenceAgenda, action: AgentAction, observation: ToolObservation) -> EvidenceAgenda:
        updated = agenda.model_copy(deep=True)
        updated.step_count += 1
        if not observation.ok:
            if "repeated" in (observation.error or "").lower() or "repeated" in observation.summary.lower():
                updated.repeated_action_count += 1
            if action.action == "fail":
                for slot in updated.next_missing_slots():
                    updated.mark(slot.slot_id, EvidenceStatus.BLOCKED, source_tool="fail", blocking_reason=observation.error or observation.summary)
            return updated

        data = observation.data or {}
        if action.action in {"inspect_table", "preview_table", "profile_columns"}:
            updated.mark(
                "input_tables_inspected",
                EvidenceStatus.VERIFIED,
                evidence={"last_table": data.get("path") or data.get("file"), "columns": data.get("columns", [])},
                source_tool=action.action,
                confidence=0.8,
            )
        elif action.action == "infer_join_keys":
            candidates = list(data.get("candidate_key_pairs") or [])
            if candidates:
                updated.mark("join_key_verified", EvidenceStatus.CANDIDATE, evidence={"top_candidates": candidates[:3]}, source_tool=action.action, confidence=0.6)
        elif action.action == "try_join":
            operation = data.get("operation") or {}
            evidence = {
                "left_path": operation.get("left_path"),
                "right_path": operation.get("right_path"),
                "left_key": operation.get("left_key"),
                "right_key": operation.get("right_key"),
                "how": operation.get("how"),
                "join_rows": data.get("join_rows"),
                "left_unmatched_rows": data.get("left_unmatched_rows"),
                "right_unmatched_rows": data.get("right_unmatched_rows"),
            }
            updated.mark("join_key_verified", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
            updated.mark("join_cardinality_checked", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
        elif action.action == "try_groupby":
            evidence = {
                "operation": data.get("operation"),
                "group_rows": data.get("group_rows"),
                "columns": data.get("columns", []),
            }
            updated.mark("aggregation_grain_verified", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
            updated.mark("aggregation_preview_checked", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
        elif action.action == "try_filter":
            updated.mark(
                "filter_condition_checked",
                EvidenceStatus.VERIFIED,
                evidence={"operation": data.get("operation"), "input_rows": data.get("input_rows"), "output_rows": data.get("output_rows")},
                source_tool=action.action,
            )
        elif action.action == "try_sort":
            updated.mark("sort_rule_checked", EvidenceStatus.VERIFIED, evidence={"operation": data.get("operation"), "rows": data.get("rows")}, source_tool=action.action)
        elif action.action == "diagnose_groupwise_mode":
            updated.mark("fallback_semantics_checked", EvidenceStatus.CANDIDATE, evidence=data, source_tool=action.action, confidence=0.7)
        elif action.action == "apply_groupwise_mode_fill":
            updated.mark("fallback_semantics_checked", EvidenceStatus.VERIFIED, evidence=data, source_tool=action.action)
            if data.get("columns"):
                updated.mark("final_projection_checked", EvidenceStatus.CANDIDATE, evidence=data, source_tool=action.action, confidence=0.5)
        elif action.action == "diagnose_mapping_coverage":
            updated.mark("join_key_verified", EvidenceStatus.CANDIDATE, evidence=data, source_tool=action.action, confidence=0.7)
        elif action.action == "compare_value_sets":
            updated.mark("join_key_verified", EvidenceStatus.CANDIDATE, evidence=data, source_tool=action.action, confidence=0.6)
        elif action.action == "diagnose_duplicates":
            updated.mark("join_cardinality_checked", EvidenceStatus.CANDIDATE, evidence=data, source_tool=action.action, confidence=0.6)
        elif action.action == "run_python_cell":
            code = str(data.get("code") or "").lower()
            evidence = {"artifact_path": observation.artifact_path, "shape": data.get("shape"), "columns": data.get("columns", [])}
            if any(token in code for token in ["groupby", ".agg(", "pivot_table"]):
                updated.mark("aggregation_preview_checked", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
                updated.mark("aggregation_grain_verified", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
            if any(token in code for token in ["sort_values", ".sort("]):
                updated.mark("sort_rule_checked", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
            if any(token in code for token in ["query(", "filter", "loc["]):
                updated.mark("filter_condition_checked", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
            if any(token in code for token in ["fillna", "mode(", "isna", "notna"]):
                updated.mark("fallback_semantics_checked", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
            if any(token in code for token in ["round(", "normalize", "zscore", "z_score", "min()", "max()"]):
                updated.mark("numeric_formula_checked", EvidenceStatus.VERIFIED, evidence=evidence, source_tool=action.action)
            if data.get("columns"):
                updated.mark("final_projection_checked", EvidenceStatus.CANDIDATE, evidence=evidence, source_tool=action.action, confidence=0.5)
        elif action.action == "validate_intermediate":
            if not data.get("missing_columns"):
                updated.mark("final_projection_checked", EvidenceStatus.VERIFIED, evidence=data, source_tool=action.action)
        elif action.action == "check_final_schema":
            if data.get("order_ok") and not data.get("missing_columns") and not data.get("extra_columns"):
                updated.mark("output_schema_checked", EvidenceStatus.VERIFIED, evidence=data, source_tool=action.action)
                updated.mark("final_projection_checked", EvidenceStatus.VERIFIED, evidence=data, source_tool=action.action)
        elif action.action == "save_final_output":
            updated.mark("final_projection_checked", EvidenceStatus.VERIFIED, evidence=data, source_tool=action.action)
        return updated


def _action_signature(action: AgentAction) -> str:
    return json.dumps({"action": action.action, "arguments": action.arguments}, ensure_ascii=False, sort_keys=True)


class ActionPolicy:
    FAMILY_ACTIONS = {
        "input": ["inspect_table", "preview_table", "profile_columns"],
        "schema": ["inspect_table", "profile_columns", "column_stats", "value_counts"],
        "join": ["infer_join_keys", "diagnose_mapping_coverage", "compare_value_sets", "diagnose_duplicates", "try_join"],
        "aggregation": ["try_groupby", "run_python_cell"],
        "filter": ["try_filter", "run_python_cell", "value_counts"],
        "numeric": ["column_stats", "run_python_cell"],
        "sort": ["try_sort", "run_python_cell"],
        "fallback": ["diagnose_groupwise_mode", "apply_groupwise_mode_fill", "value_counts", "column_stats", "run_python_cell"],
        "projection": ["validate_intermediate", "run_python_cell", "save_final_output"],
        "output": ["check_final_schema", "save_final_output"],
    }

    @classmethod
    def allowed_actions(cls, state: InteractiveTableAgentState, agenda: EvidenceAgenda) -> ActionMask:
        blocked = [slot for slot in agenda.required_slots() if slot.status == EvidenceStatus.BLOCKED]
        if blocked:
            return ActionMask(
                allowed_actions=["fail"],
                current_phase="blocked",
                next_missing_evidence=[slot.slot_id for slot in blocked],
                recommended_actions=[ActionRecommendation(action="fail", reason="required evidence is blocked", priority=100)],
                reason="required evidence blocked",
            )
        if agenda.all_required_verified():
            return ActionMask(
                allowed_actions=["finalize"],
                current_phase="ready_to_finalize",
                next_missing_evidence=[],
                recommended_actions=[ActionRecommendation(action="finalize", reason="all required evidence slots are verified", priority=100)],
                reason="all required evidence verified",
            )
        next_slots = agenda.next_missing_slots()
        allowed: list[str] = []
        recommended: list[ActionRecommendation] = []
        for slot in next_slots:
            for action in cls.FAMILY_ACTIONS.get(slot.family, ["run_python_cell"]):
                if action not in allowed:
                    allowed.append(action)
            recommendation = cls._recommend_for_slot(slot, state)
            if recommendation:
                recommended.append(recommendation)
        if not allowed:
            allowed = ["fail"]
            recommended = [ActionRecommendation(action="fail", reason="no allowed action can advance remaining evidence", priority=100)]

        forbidden: list[ActionRecommendation] = []
        join_verified = all(
            agenda.get(slot_id) is None or agenda.get(slot_id).status == EvidenceStatus.VERIFIED
            for slot_id in ["join_key_verified", "join_cardinality_checked"]
        )
        if join_verified:
            forbidden.append(ActionRecommendation(action="try_join", reason="join evidence is already verified"))
        successful_signatures = {
            _action_signature(step.action)
            for step in state.executed_steps
            if step.successful
        }
        for signature in sorted(successful_signatures):
            forbidden.append(ActionRecommendation(action="exact_repeat", reason="same successful action+arguments already ran", arguments_hint={"signature": signature}))
        allowed = [action for action in allowed if not (action == "try_join" and join_verified)]
        if not allowed:
            allowed = ["fail"]
            recommended = [ActionRecommendation(action="fail", reason="all useful actions for current missing evidence are forbidden", priority=100)]

        return ActionMask(
            allowed_actions=allowed,
            recommended_actions=sorted(recommended, key=lambda item: item.priority, reverse=True),
            forbidden_actions=forbidden,
            current_phase=f"need_{next_slots[0].family}" if next_slots else "unknown",
            next_missing_evidence=[slot.slot_id for slot in next_slots],
            reason="allowed actions derived from next missing required evidence",
        )

    @staticmethod
    def _recommend_for_slot(slot: EvidenceSlot, state: InteractiveTableAgentState) -> ActionRecommendation | None:
        if slot.family == "join":
            files = state.input_files
            if len(files) >= 2:
                action = "try_join" if state.candidate_keys else "infer_join_keys"
                return ActionRecommendation(action=action, reason=f"verify {slot.slot_id}", arguments_hint={"left_path": files[0], "right_path": files[1]}, priority=90)
        if slot.family == "aggregation":
            return ActionRecommendation(action="try_groupby", reason=f"verify {slot.slot_id}", priority=80)
        if slot.family == "sort":
            return ActionRecommendation(action="try_sort", reason=f"verify {slot.slot_id}", priority=75)
        if slot.family == "filter":
            return ActionRecommendation(action="try_filter", reason=f"verify {slot.slot_id}", priority=70)
        if slot.family == "projection":
            artifact = state.intermediate_artifacts[-1] if state.intermediate_artifacts else ""
            return ActionRecommendation(action="validate_intermediate", reason=f"verify {slot.slot_id}", arguments_hint={"path_or_temp_table": artifact}, priority=65)
        if slot.family == "output":
            return ActionRecommendation(action="check_final_schema", reason=f"verify {slot.slot_id}", priority=60)
        if slot.family in {"numeric", "fallback"}:
            if slot.family == "fallback":
                artifact = state.intermediate_artifacts[-1] if state.intermediate_artifacts else ""
                text = state.task_text
                target_match = re.search(r"missing values in the ([A-Za-z0-9_]+) field", text, re.I)
                group_match = re.search(r"within the same ([A-Za-z0-9_]+)", text, re.I)
                fallback_value = 0 if re.search(r"fill (?:with|them with) 0|fallback(?: value)? (?:is )?0", text, re.I) else None
                return ActionRecommendation(
                    action="apply_groupwise_mode_fill",
                    reason=f"use typed groupwise fill for {slot.slot_id}",
                    arguments_hint={
                        "table_ref": artifact,
                        "group_keys": [group_match.group(1)] if group_match else [],
                        "target_column": target_match.group(1) if target_match else "",
                        "tie_policy": "first",
                        "fallback_value": fallback_value,
                    },
                    priority=90,
                )
            return ActionRecommendation(action="run_python_cell", reason=f"collect focused evidence for {slot.slot_id}", priority=55)
        return None

    @staticmethod
    def validate_action(action: AgentAction, mask: ActionMask, state: InteractiveTableAgentState) -> tuple[bool, str]:
        signature = _action_signature(action)
        for step in state.executed_steps:
            if step.successful and _action_signature(step.action) == signature:
                return False, "same action and arguments already succeeded"
        if action.action not in mask.allowed_actions:
            return False, f"action {action.action} is not in allowed_actions={mask.allowed_actions}"
        typed_fallback_actions = {"diagnose_groupwise_mode", "apply_groupwise_mode_fill"}
        if action.action == "run_python_cell" and mask.current_phase == "need_fallback" and typed_fallback_actions & set(mask.allowed_actions):
            return False, "typed diagnostic/fill tool is available for fallback evidence; use apply_groupwise_mode_fill or diagnose_groupwise_mode instead of run_python_cell"
        return True, ""


class ProgressTracker:
    @staticmethod
    def compute_delta(before_agenda: EvidenceAgenda, after_agenda: EvidenceAgenda) -> ProgressReport:
        before = {slot.slot_id: slot.status for slot in before_agenda.slots}
        after = {slot.slot_id: slot.status for slot in after_agenda.slots}
        new_verified = [
            slot_id
            for slot_id, status in after.items()
            if status == EvidenceStatus.VERIFIED and before.get(slot_id) != EvidenceStatus.VERIFIED
        ]
        newly_blocked = [
            slot_id
            for slot_id, status in after.items()
            if status == EvidenceStatus.BLOCKED and before.get(slot_id) != EvidenceStatus.BLOCKED
        ]
        progress_score = float(len(new_verified)) - 0.5 * float(len(newly_blocked))
        no_progress_steps = before_agenda.no_progress_steps + (1 if progress_score <= 0 else 0)
        after_agenda.no_progress_steps = no_progress_steps if progress_score <= 0 else 0
        remaining = [slot.slot_id for slot in after_agenda.remaining_required_slots()]
        return ProgressReport(
            new_verified_slots=new_verified,
            newly_blocked_slots=newly_blocked,
            repeated_action_count=after_agenda.repeated_action_count,
            no_progress_steps=after_agenda.no_progress_steps,
            remaining_required_slots=remaining,
            progress_score=progress_score,
        )
