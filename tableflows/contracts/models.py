from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)


class OperationContract(ContractModel):
    operation_type: str = "unknown"
    input_artifacts: list[str] = Field(default_factory=list)
    required_columns: list[str] = Field(default_factory=list)
    filters: list[dict[str, Any]] = Field(default_factory=list)
    joins: list[dict[str, Any]] = Field(default_factory=list)
    groupby_keys: list[str] = Field(default_factory=list)
    aggregations: list[dict[str, Any]] = Field(default_factory=list)
    numeric_rules: list[dict[str, Any]] = Field(default_factory=list)
    sort_rules: list[dict[str, Any]] = Field(default_factory=list)
    null_rules: list[dict[str, Any]] = Field(default_factory=list)
    confidence: float = 0.0


class EvidenceBackedContract(ContractModel):
    task_quote: str = ""
    linked_tables: list[str] = Field(default_factory=list)
    linked_columns: list[str] = Field(default_factory=list)
    profile_evidence: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 0.0
    ambiguity_flag: bool = False
    validator_coverage: bool = False
    contract_incomplete: bool = False
    contract_ambiguous: bool = False


class JoinContract(EvidenceBackedContract):
    left_table: str = ""
    right_table: str = ""
    left_on: list[str] = Field(default_factory=list)
    right_on: list[str] = Field(default_factory=list)
    how: str = ""
    row_preservation: str = ""
    duplicate_policy: dict[str, Any] = Field(default_factory=dict)
    value_overlap_ratio: float | None = None
    inferred_cardinality: str = ""


class AggregationContract(EvidenceBackedContract):
    source_table: str = ""
    groupby_keys: list[str] = Field(default_factory=list)
    aggregations: list[dict[str, Any]] = Field(default_factory=list)
    output_columns: list[str] = Field(default_factory=list)


class NumericDefinitionContract(EvidenceBackedContract):
    source_column: str = ""
    output_column: str = ""
    method: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    rounding: int | None = None


class SortContract(EvidenceBackedContract):
    sort_keys: list[dict[str, Any]] = Field(default_factory=list)
    top_k: int | None = None
    before_projection: bool = False


class ProjectionContract(EvidenceBackedContract):
    expected_columns: list[str] = Field(default_factory=list)
    exact_order: bool = False
    helper_columns_allowed: bool = False


class FallbackContract(EvidenceBackedContract):
    target_columns: list[str] = Field(default_factory=list)
    condition: str = ""
    fallback_value: Any = None
    unmatched_policy: str = ""


class DuplicateKeyPolicyContract(EvidenceBackedContract):
    join_ref: str = ""
    left_unique: bool | None = None
    right_unique: bool | None = None
    policy: str = ""


class SchemaLink(ContractModel):
    source_text: str = ""
    artifact: str = ""
    column: str = ""
    confidence: float = 0.0
    evidence: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    ambiguity_flag: bool = False


class SchemaLinkCandidate(ContractModel):
    table: str = ""
    column: str = ""
    score: float = 0.0
    evidence: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    ambiguity_flag: bool = False


class SchemaPhraseLink(ContractModel):
    phrase: str = ""
    candidates: list[SchemaLinkCandidate] = Field(default_factory=list)
    ambiguity_flag: bool = False


class JoinKeyCandidateReport(ContractModel):
    left_table: str = ""
    right_table: str = ""
    candidate_key_pairs: list[dict[str, Any]] = Field(default_factory=list)
    inferred_cardinality: str = ""
    ambiguity_flag: bool = False


class SchemaLinkReport(ContractModel):
    links: list[SchemaLink] = Field(default_factory=list)
    phrase_links: list[SchemaPhraseLink] = Field(default_factory=list)
    join_key_candidates: list[JoinKeyCandidateReport] = Field(default_factory=list)
    unresolved_mentions: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    ambiguity_rate: float = 0.0


class TaskContract(ContractModel):
    schema_version: str = "contract_centered.task_contract.v1"
    task_type: str = "csv_table_transform"
    task_text: str = ""
    required_input_artifacts: list[str] = Field(default_factory=list)
    required_columns: list[str] = Field(default_factory=list)
    operations: list[OperationContract] = Field(default_factory=list)
    filters: list[dict[str, Any]] = Field(default_factory=list)
    joins: list[dict[str, Any]] = Field(default_factory=list)
    join_keys: list[str] = Field(default_factory=list)
    join_direction: str = ""
    join_cardinality_expectation: dict[str, Any] = Field(default_factory=dict)
    groupby_keys: list[str] = Field(default_factory=list)
    aggregation_functions: list[dict[str, Any]] = Field(default_factory=list)
    numeric_rules: list[dict[str, Any]] = Field(default_factory=list)
    normalization_rules: list[dict[str, Any]] = Field(default_factory=list)
    sort_rules: list[dict[str, Any]] = Field(default_factory=list)
    date_rules: list[dict[str, Any]] = Field(default_factory=list)
    string_rules: list[dict[str, Any]] = Field(default_factory=list)
    null_fallback_rules: list[dict[str, Any]] = Field(default_factory=list)
    join_contracts: list[JoinContract] = Field(default_factory=list)
    aggregation_contracts: list[AggregationContract] = Field(default_factory=list)
    numeric_definition_contracts: list[NumericDefinitionContract] = Field(default_factory=list)
    sort_contracts: list[SortContract] = Field(default_factory=list)
    fallback_contracts: list[FallbackContract] = Field(default_factory=list)
    duplicate_key_policy_contracts: list[DuplicateKeyPolicyContract] = Field(default_factory=list)
    schema_link_report: SchemaLinkReport | None = None
    contract_incomplete: bool = False
    contract_ambiguous: bool = False
    ambiguity_flags: list[str] = Field(default_factory=list)
    confidence: float = 0.0


class OutputContract(ContractModel):
    schema_version: str = "contract_centered.output_contract.v1"
    output_path: str = "gt.csv"
    output_artifact_type: str = "csv"
    expected_columns: list[str] = Field(default_factory=list)
    exact_column_order: bool = False
    allowed_extra_columns: bool = False
    index_policy: Literal["no_index", "preserve", "unknown"] = "no_index"
    row_order_requirement: str = ""
    sort_keys: list[dict[str, Any]] = Field(default_factory=list)
    rounding: dict[str, int] = Field(default_factory=dict)
    dtype_format_expectations: dict[str, str] = Field(default_factory=dict)
    required_non_null_columns: list[str] = Field(default_factory=list)
    projection_contract: ProjectionContract | None = None
    contract_incomplete: bool = False
    contract_ambiguous: bool = False


class RepairHint(ContractModel):
    failure_stage: str
    error_type: str
    affected_contract_field: str = ""
    expected: Any = None
    actual: Any = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    repair_policy: str = "bounded_public_repair"
    allowed_repair_scope: list[str] = Field(default_factory=list)
    forbidden_changes: list[str] = Field(default_factory=list)


class ValidationIssue(ContractModel):
    code: str
    message: str
    severity: Literal["error", "warning"] = "error"
    issue_type: Literal["blocking_fail", "missing_evidence", "noncritical_unknown", "warning"] = "blocking_fail"
    affected_contract_field: str = ""
    expected: Any = None
    actual: Any = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    repair_hint: RepairHint | None = None

    @model_validator(mode="after")
    def infer_issue_type(self) -> "ValidationIssue":
        if self.severity == "warning":
            self.issue_type = "warning"
            return self
        missing_evidence_codes = {
            "aggregation_contract_ambiguous",
            "aggregation_output_columns_missing",
            "aggregation_semantics_missing_contract",
            "fallback_contract_ambiguous",
            "fallback_semantics_missing_contract",
            "join_contract_ambiguous",
            "join_key_semantics_missing_contract",
            "missing_aggregation_contract",
            "missing_exact_output_contract",
            "missing_join_contract",
            "missing_minmax_numeric_definition",
            "missing_null_fallback_contract",
            "missing_numeric_definition_contract",
            "missing_optional_provenance_fields",
            "missing_required_provenance_fields",
            "missing_rounding_contract",
            "missing_sort_contract",
            "missing_zscore_numeric_definition",
            "numeric_contract_ambiguous",
            "sort_before_projection_evidence_missing",
            "topk_without_sort_contract",
        }
        if self.issue_type == "blocking_fail" and self.code in missing_evidence_codes:
            self.issue_type = "missing_evidence"
        return self


class ValidationReport(ContractModel):
    validator_name: str
    provider_name: str = "public_validator"
    provider_mode: Literal["public_validator", "self_verifier", "human_gate", "oracle"] = "public_validator"
    passed: bool
    status: Literal["pass", "fail", "unknown"] | None = None
    confidence: float = 1.0
    blocking_issues: list[ValidationIssue] = Field(default_factory=list)
    warnings: list[ValidationIssue] = Field(default_factory=list)
    repair_hints: list[RepairHint] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def infer_status(self) -> "ValidationReport":
        if self.status is None:
            if self.passed and not self.blocking_issues:
                self.status = "pass"
            elif any(issue.issue_type == "blocking_fail" for issue in self.blocking_issues):
                self.status = "fail"
            else:
                self.status = "unknown"
        self.passed = self.status == "pass"
        return self


class AcceptanceReport(ContractModel):
    provider_name: str = "runtime_acceptance_controller"
    provider_mode: Literal["public_validator", "self_verifier", "human_gate", "oracle"] = "public_validator"
    accepted: bool = False
    decision: Literal["accept", "repair", "fail", "human_review", "regenerate"] = "fail"
    confidence: float = 0.0
    blocking_issues: list[ValidationIssue] = Field(default_factory=list)
    nonblocking_warnings: list[ValidationIssue] = Field(default_factory=list)
    repair_hints: list[RepairHint] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)


class ExecutionResult(ContractModel):
    command: list[str] = Field(default_factory=list)
    returncode: int | None = None
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""
    output_artifacts: list[str] = Field(default_factory=list)
    artifact_hashes: dict[str, str] = Field(default_factory=dict)
    elapsed_sec: float = 0.0


class RunMetadata(ContractModel):
    schema_version: str = "contract_centered.run_metadata.v1"
    run_id: str
    task_id: str = ""
    model: str = ""
    seed: str = "0"
    ablation_mode: str = ""
    workflow_config: dict[str, Any] = Field(default_factory=dict)
    workflow_config_hash: str = ""
    git_commit: str = ""
    git_branch: str = ""
    git_dirty: bool = False
    git_diff_hash: str = ""
    artifact_hashes: dict[str, str] = Field(default_factory=dict)
    created_at_utc: str = Field(default_factory=utc_now)


class TrajectoryEvent(ContractModel):
    run_id: str
    task_id: str = ""
    node_name: str = ""
    event_type: str
    timestamp_utc: str = Field(default_factory=utc_now)
    summary: dict[str, Any] = Field(default_factory=dict)
    artifact_hashes: dict[str, str] = Field(default_factory=dict)


class WorkflowState(ContractModel):
    run_metadata: RunMetadata
    task_contract: TaskContract | None = None
    output_contract: OutputContract | None = None
    validation_reports: list[ValidationReport] = Field(default_factory=list)
    acceptance_report: AcceptanceReport | None = None
    execution_result: ExecutionResult | None = None
    finalized: bool = False
    runtime_has_oracle_feedback: bool = False
    benchmark_report: dict[str, Any] | None = None

    def assert_no_oracle_runtime_feedback(self) -> None:
        if self.runtime_has_oracle_feedback:
            raise ValueError("oracle feedback is present in runtime state")
        for report in self.validation_reports:
            if report.provider_mode == "oracle":
                raise ValueError("oracle validation report is not allowed in runtime state")

    def artifact_paths(self) -> list[Path]:
        if not self.execution_result:
            return []
        return [Path(path) for path in self.execution_result.output_artifacts]
