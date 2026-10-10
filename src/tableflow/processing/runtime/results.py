"""Controller-independent execution and artifact result records."""
from dataclasses import asdict, dataclass, field
from typing import Any

@dataclass
class AttemptResult:
    attempt_index: int
    payload_summary: str
    script_path: str
    hygiene_report: dict[str, Any]
    execution_result: dict[str, Any]
    finalizer_reports: list[dict[str, Any]] = field(default_factory=list)
    semantic_risk_report: dict[str, Any] = field(default_factory=dict)
    workbook_evidence_report: dict[str, Any] = field(default_factory=dict)
    workbook_semantic_transaction_report: dict[str, Any] = field(default_factory=dict)
    workbook_artifact_diff_report: dict[str, Any] = field(default_factory=dict)
    formula_validation_report: dict[str, Any] = field(default_factory=dict)
    reflection_report: dict[str, Any] = field(default_factory=dict)
    payload_parse_reports: list[dict[str, Any]] = field(default_factory=list)
    candidate_probe_validation: dict[str, Any] = field(default_factory=dict)
    candidate_probe_report: dict[str, Any] = field(default_factory=dict)
    plan_conformance_report: dict[str, Any] = field(default_factory=dict)
    operation_graph_validation: dict[str, Any] = field(default_factory=dict)
    artifact_hashes: dict[str, str] = field(default_factory=dict)
    next_repair_context_preview: dict[str, Any] = field(default_factory=dict)
    completion_origin: str = ""
    runtime_safety_accepted: bool = False
    model_confirmed_submission: bool = False
    accepted_for_runtime: bool = False
    candidate_origin: str = ""
    candidate_output_dir: str = ""
    input_unchanged: bool = True
    completion_action: dict[str, Any] = field(default_factory=dict)
    candidate_publication: dict[str, Any] = field(default_factory=dict)


@dataclass
class StandaloneRunResult:
    task_id: str
    run_dir: str
    attempts: list[AttemptResult]
    success: bool
    selected_attempt: int | None
    sdk_usage: dict[str, Any]
    transcript_path: str
    selected_output_dir: str = ""
    selected_artifacts: list[str] = field(default_factory=list)
    artifact_delivery: dict[str, Any] = field(default_factory=dict)
    artifact_recovery: dict[str, Any] = field(default_factory=dict)
    memory_snapshot: dict[str, Any] = field(default_factory=dict)
    experience_replay_summary: dict[str, Any] = field(default_factory=dict)
    memory_attribution: dict[str, Any] = field(default_factory=dict)
    tabular_ir_path: str = ""
    optimizer_plan_path: str = ""
    schema_plan_path: str = ""
    public_profile_path: str = ""
    workbook_semantic_contract_path: str = ""
    input_formula_graph_path: str = ""
    sheet_role_report_path: str = ""
    node_model_manifest: dict[str, Any] = field(default_factory=dict)
    incremental_execution_path: str = ""
    incremental_execution_used: bool = False
    dual_candidate_selection: dict[str, Any] = field(default_factory=dict)
    candidate_ledger: dict[str, Any] = field(default_factory=dict)
    latency_breakdown: dict[str, Any] = field(default_factory=dict)
    termination_report: dict[str, Any] = field(default_factory=dict)
    request_events: list[dict[str, Any]] = field(default_factory=list)
    task_outcome: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "run_dir": self.run_dir,
            "attempts": [asdict(attempt) for attempt in self.attempts],
            "success": self.success,
            "selected_attempt": self.selected_attempt,
            "selected_output_dir": self.selected_output_dir,
            "selected_artifacts": list(self.selected_artifacts),
            "artifact_delivery": dict(self.artifact_delivery),
            "artifact_recovery": dict(self.artifact_recovery),
            "sdk_usage": self.sdk_usage,
            "transcript_path": self.transcript_path,
            "memory_snapshot": self.memory_snapshot,
            "experience_replay_summary": self.experience_replay_summary,
            "memory_attribution": self.memory_attribution,
            "tabular_ir_path": self.tabular_ir_path,
            "optimizer_plan_path": self.optimizer_plan_path,
            "schema_plan_path": self.schema_plan_path,
            "public_profile_path": self.public_profile_path,
            "workbook_semantic_contract_path": self.workbook_semantic_contract_path,
            "input_formula_graph_path": self.input_formula_graph_path,
            "sheet_role_report_path": self.sheet_role_report_path,
            "node_model_manifest": self.node_model_manifest,
            "incremental_execution_path": self.incremental_execution_path,
            "incremental_execution_used": self.incremental_execution_used,
            "dual_candidate_selection": self.dual_candidate_selection,
            "candidate_ledger": self.candidate_ledger,
            "latency_breakdown": self.latency_breakdown,
            "termination_report": self.termination_report,
            "request_events": list(self.request_events),
            "task_outcome": dict(self.task_outcome),
        }
