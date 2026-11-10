"""Explicit stable profile; pass provider configuration, never embed secrets."""

from tableflow.extraction import ExtractionEntry


def create_entry(*, model, api_base, api_key, base_savedir='./tableflow_runs/extraction',
                 request_timeout_seconds=90, max_output_tokens=1200):
    """SDK profile only; project orchestration and evaluation caps are separate."""
    return ExtractionEntry(
        model_name=model, fast_model_name=model, fast_api_base=api_base, fast_api_key=api_key,
        base_savedir=base_savedir, pipeline_mode='hybrid', repair_mode='evidence_v2',
        repair_policy_mode='legacy', fast_context_mode='format_adaptive',
        fast_column_alignment=True, fast_role_bridge=True,
        fast_singular_grain=True, fast_descriptive_binding=True,
        fast_semantic_review=False, fast_semantic_planning=False,
        repair_high_risk_gate=False, fast_candidate_mode='off',
        repair_max_evidence_calls=1, repair_max_submissions=2,
        fast_request_timeout_seconds=request_timeout_seconds,
        fast_max_output_tokens=max_output_tokens,
    )
