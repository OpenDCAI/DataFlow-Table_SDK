from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, TextIO

from tableflows.processing.error_rules import error_rule_catalog_summary
from tableflows.processing.operator_skills import operator_skill_catalog_summary
from tableflows.processing.validator_catalog import public_validator_catalog_summary


PRESET_CONTRIBUTIONS = {
    "agent_only": "Claude SDK runtime",
    "agent_grounding": "grounding",
    "agent_grounding_plan": "PlanIR",
    "agent_grounding_validators": "public validators",
    "trusted_full": "operator/error-rule system",
}

PRESET_ORDER = [
    "agent_only",
    "agent_grounding",
    "agent_grounding_plan",
    "agent_grounding_validators",
    "trusted_full",
]


def build_final_report(
    *,
    ablation_report_paths: list[str | Path],
    checkpoint_paths: list[str | Path] | None = None,
    title: str = "DataFlow Table Agent Runtime Report",
) -> dict[str, Any]:
    ablations = [_load_json_record(path) for path in ablation_report_paths]
    checkpoints = [_load_json_record(path) for path in checkpoint_paths or []]
    rows = [
        row
        for report in ablations
        for row in (report.get("json", {}) or {}).get("rows", []) or []
        if isinstance(row, dict) and _as_int(row.get("task_count"), 0) > 0
    ]
    load_errors = [
        error
        for report in ablations
        for error in (report.get("json", {}) or {}).get("load_errors", []) or []
        if isinstance(error, dict)
    ]
    contribution_rows = _contribution_rows(rows)
    guardrails = _merge_guardrails(ablations, checkpoints)
    result_quality = _result_quality(rows=rows, guardrails=guardrails)
    validator_catalog = public_validator_catalog_summary()
    operator_catalog = operator_skill_catalog_summary()
    error_rule_catalog = error_rule_catalog_summary()
    return {
        "schema_version": "p6.final_report.v1",
        "title": title,
        "status": "no_results" if not rows else "ready" if result_quality["clean_for_accuracy_claims"] else "needs_review",
        "summary": {
            "ablation_report_count": len(ablations),
            "checkpoint_count": len(checkpoints),
            "result_row_count": len(rows),
            "load_error_count": len(load_errors),
            "datasets": sorted({str(row.get("dataset_name")) for row in rows if row.get("dataset_name")}),
            "models": sorted({str(row.get("model")) for row in rows if row.get("model")}),
            "workflow_presets": sorted(
                {str(row.get("workflow_preset")) for row in rows if row.get("workflow_preset")},
                key=lambda item: PRESET_ORDER.index(item) if item in PRESET_ORDER else len(PRESET_ORDER),
            ),
        },
        "guardrails": guardrails,
        "result_quality": result_quality,
        "public_validator_catalog": validator_catalog,
        "operator_error_rule_catalog": {
            "schema_version": "p4.operator_error_rule_catalog.v1",
            "operator_skills": operator_catalog,
            "error_rules": error_rule_catalog,
        },
        "contribution_attribution": contribution_rows,
        "rows": rows,
        "load_errors": load_errors,
        "checkpoints": checkpoints,
    }


def _contribution_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (
            str(row.get("dataset_name") or ""),
            str(row.get("model") or ""),
            str(row.get("split") or ""),
            str(row.get("fold") if row.get("fold") is not None else "allfolds"),
        )
        grouped.setdefault(key, []).append(row)

    contributions = []
    for (dataset, model, split, fold), items in sorted(grouped.items()):
        by_preset = {str(item.get("workflow_preset")): item for item in items if item.get("workflow_preset")}
        previous_accuracy = None
        previous_preset = None
        for preset in PRESET_ORDER:
            row = by_preset.get(preset)
            if not row:
                continue
            trusted = _as_float(row.get("trusted_accuracy"), 0.0)
            delta = None if previous_accuracy is None else trusted - previous_accuracy
            contributions.append(
                {
                    "dataset_name": dataset,
                    "model": model,
                    "split": split,
                    "fold": fold,
                    "workflow_preset": preset,
                    "contribution_source": PRESET_CONTRIBUTIONS[preset],
                    "trusted_accuracy": trusted,
                    "trusted_correct_count": row.get("trusted_correct_count", 0),
                    "task_count": row.get("task_count", 0),
                    "delta_from_previous_preset": delta,
                    "previous_preset": previous_preset,
                    "avg_sdk_cost_usd": row.get("avg_sdk_cost_usd", 0.0),
                    "avg_execution_time_sec": row.get("avg_execution_time_sec", 0.0),
                    "sdk_node_count": row.get("sdk_node_count", 0),
                    "strict_sdk_node_failure_count": row.get("strict_sdk_node_failure_count", 0),
                    "sdk_recovered_after_error_count": row.get("sdk_recovered_after_error_count", 0),
                    "sdk_node_distribution": row.get("sdk_node_distribution", {}),
                    "sdk_backend_distribution": row.get("sdk_backend_distribution", {}),
                    "sdk_runtime_stage_distribution": row.get("sdk_runtime_stage_distribution", {}),
                    "sdk_tasks_with_strict_failures": row.get("sdk_tasks_with_strict_failures", 0),
                    "sdk_tasks_with_recovered_after_error": row.get(
                        "sdk_tasks_with_recovered_after_error",
                        0,
                    ),
                    "workflow_feature_enabled_distribution": row.get(
                        "workflow_feature_enabled_distribution",
                        {},
                    ),
                    "workflow_feature_stage_distribution": row.get(
                        "workflow_feature_stage_distribution",
                        {},
                    ),
                    "workflow_feature_source_distribution": row.get(
                        "workflow_feature_source_distribution",
                        {},
                    ),
                    "grounding_contract_present_count": row.get("grounding_contract_present_count", 0),
                    "plan_ir_present_count": row.get("plan_ir_present_count", 0),
                    "agent_runtime_contract_present_count": row.get(
                        "agent_runtime_contract_present_count",
                        0,
                    ),
                    "operator_skill_count": row.get("operator_skill_count", 0),
                    "operator_skill_source_distribution": row.get(
                        "operator_skill_source_distribution",
                        {},
                    ),
                    "operator_skill_capability_distribution": row.get(
                        "operator_skill_capability_distribution",
                        {},
                    ),
                    "operator_skill_matched_failure_distribution": row.get(
                        "operator_skill_matched_failure_distribution",
                        {},
                    ),
                    "error_rule_count": row.get("error_rule_count", 0),
                    "error_rule_source_distribution": row.get(
                        "error_rule_source_distribution",
                        {},
                    ),
                    "error_rule_capability_distribution": row.get(
                        "error_rule_capability_distribution",
                        {},
                    ),
                    "error_rule_matched_failure_distribution": row.get(
                        "error_rule_matched_failure_distribution",
                        {},
                    ),
                    "public_validator_ran_count": row.get("public_validator_ran_count", 0),
                    "public_validator_contract_check_count": row.get(
                        "public_validator_contract_check_count",
                        0,
                    ),
                    "validator_check_name_distribution": row.get(
                        "validator_check_name_distribution",
                        {},
                    ),
                    "repair_attempt_total": row.get("repair_attempt_total", 0),
                    "avg_repair_attempts_per_task": row.get("avg_repair_attempts_per_task", 0.0),
                    "max_repair_attempts_observed": row.get("max_repair_attempts_observed", 0),
                    "public_repair_signal_count": row.get("public_repair_signal_count", 0),
                    "runtime_error_repair_signal_count": row.get("runtime_error_repair_signal_count", 0),
                    "bounded_repair_policy_satisfied_count": row.get(
                        "bounded_repair_policy_satisfied_count",
                        0,
                    ),
                    "bounded_repair_policy_violation_count": row.get(
                        "bounded_repair_policy_violation_count",
                        0,
                    ),
                    "public_failure_category_distribution": row.get(
                        "public_failure_category_distribution",
                        {},
                    ),
                }
            )
            previous_accuracy = trusted
            previous_preset = preset
    return contributions


def _merge_guardrails(
    ablations: list[dict[str, Any]],
    checkpoints: list[dict[str, Any]],
) -> dict[str, Any]:
    all_records = ablations + checkpoints
    return {
        "offline_report_only": True,
        "model_calls_performed": any(
            bool((record.get("json", {}) or {}).get("guardrails", {}).get("model_calls_performed", False))
            for record in all_records
        ),
        "official_evaluator_score_drives_repair": any(
            bool(
                (record.get("json", {}) or {})
                .get("guardrails", {})
                .get("official_evaluator_score_drives_repair", False)
            )
            for record in all_records
        ),
        "contains_hidden_or_evaluator_feedback": any(
            bool(
                (record.get("json", {}) or {})
                .get("guardrails", {})
                .get("contains_hidden_or_evaluator_feedback", False)
                or (record.get("json", {}) or {})
                .get("guardrails", {})
                .get("reads_hidden_or_evaluator_feedback", False)
            )
            for record in all_records
        ),
        "reads_eval_or_answer_files": any(
            bool(
                (record.get("json", {}) or {})
                .get("guardrails", {})
                .get("reads_eval_or_answer_files", False)
            )
            for record in all_records
        ),
        "requires_lab_api_for_execution": all(
            _guardrail_value(record, "requires_lab_api_for_execution")
            for record in all_records
            if _has_guardrail(record, "requires_lab_api_for_execution")
        )
        if any(_has_guardrail(record, "requires_lab_api_for_execution") for record in all_records)
        else False,
        "strict_sdk_nodes_default": all(
            _guardrail_value(record, "strict_sdk_nodes_default")
            for record in all_records
            if _has_guardrail(record, "strict_sdk_nodes_default")
        )
        if any(_has_guardrail(record, "strict_sdk_nodes_default") for record in all_records)
        else False,
    }


def _result_quality(*, rows: list[dict[str, Any]], guardrails: dict[str, Any]) -> dict[str, Any]:
    rows_without_sdk = [
        _row_label(row)
        for row in rows
        if _as_int(row.get("sdk_node_count"), 0) <= 0
    ]
    rows_with_strict_failures = [
        _row_label(row, extra={"strict_sdk_node_failure_count": _as_int(row.get("strict_sdk_node_failure_count"), 0)})
        for row in rows
        if _as_int(row.get("strict_sdk_node_failure_count"), 0) > 0
    ]
    rows_with_recovered_sdk = [
        _row_label(row, extra={"sdk_recovered_after_error_count": _as_int(row.get("sdk_recovered_after_error_count"), 0)})
        for row in rows
        if _as_int(row.get("sdk_recovered_after_error_count"), 0) > 0
    ]
    rows_with_official_repair = [
        _row_label(
            row,
            extra={
                "official_score_driven_repair_count": _as_int(row.get("official_score_driven_repair_count"), 0),
                "official_score_visible_to_agent_count": _as_int(row.get("official_score_visible_to_agent_count"), 0),
            },
        )
        for row in rows
        if _as_int(row.get("official_score_driven_repair_count"), 0) > 0
        or _as_int(row.get("official_score_visible_to_agent_count"), 0) > 0
    ]
    rows_with_bounded_repair_violations = [
        _row_label(
            row,
            extra={
                "bounded_repair_policy_violation_count": _as_int(
                    row.get("bounded_repair_policy_violation_count"),
                    0,
                ),
                "repair_attempt_total": _as_int(row.get("repair_attempt_total"), 0),
            },
        )
        for row in rows
        if _as_int(row.get("bounded_repair_policy_violation_count"), 0) > 0
    ]
    guardrail_violations = {
        key: value
        for key, value in guardrails.items()
        if key
        in {
            "model_calls_performed",
            "official_evaluator_score_drives_repair",
            "contains_hidden_or_evaluator_feedback",
            "reads_eval_or_answer_files",
        }
        and bool(value)
    }
    clean = not any(
        [
            guardrail_violations,
            rows_without_sdk,
            rows_with_strict_failures,
            rows_with_recovered_sdk,
            rows_with_official_repair,
            rows_with_bounded_repair_violations,
        ]
    )
    return {
        "clean_for_accuracy_claims": clean,
        "guardrail_violations": guardrail_violations,
        "rows_without_sdk_nodes": rows_without_sdk[:20],
        "rows_with_strict_sdk_failures": rows_with_strict_failures[:20],
        "rows_with_recovered_sdk": rows_with_recovered_sdk[:20],
        "rows_with_official_repair_or_visibility": rows_with_official_repair[:20],
        "rows_with_bounded_repair_violations": rows_with_bounded_repair_violations[:20],
    }


def _row_label(row: dict[str, Any], *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    label = {
        "dataset_name": row.get("dataset_name"),
        "model": row.get("model"),
        "workflow_preset": row.get("workflow_preset"),
        "split": row.get("split"),
        "fold": row.get("fold"),
        "task_count": row.get("task_count"),
    }
    if extra:
        label.update(extra)
    return label


def _has_guardrail(record: dict[str, Any], key: str) -> bool:
    return key in (((record.get("json", {}) or {}).get("guardrails", {}) or {}))


def _guardrail_value(record: dict[str, Any], key: str) -> bool:
    return bool(((record.get("json", {}) or {}).get("guardrails", {}) or {}).get(key, False))


def _load_json_record(path: str | Path) -> dict[str, Any]:
    item = Path(path)
    record = {
        "path": str(item),
        "exists": item.exists(),
    }
    try:
        record["json"] = json.loads(item.read_text(encoding="utf-8"))
    except Exception as exc:
        record["load_error"] = repr(exc)
        record["json"] = {}
    return record


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def write_final_report(report: dict[str, Any], output_format: str, handle: TextIO) -> None:
    if output_format == "json":
        handle.write(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        handle.write("\n")
        return
    if output_format != "markdown":
        raise ValueError(f"unsupported format: {output_format}")
    handle.write(_format_markdown(report))


def _format_markdown(report: dict[str, Any]) -> str:
    summary = report.get("summary", {}) or {}
    lines = [
        f"# {report.get('title')}",
        "",
        f"Status: **{report.get('status')}**",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Result rows | {summary.get('result_row_count', 0)} |",
        f"| Load errors | {summary.get('load_error_count', 0)} |",
        f"| Checkpoints | {summary.get('checkpoint_count', 0)} |",
        "",
    ]
    result_quality = report.get("result_quality", {}) or {}
    if report.get("status") == "needs_review":
        lines.extend(
            [
                "Result rows exist, but this report is not clean for accuracy claims until the result-quality gate is cleared.",
                "",
                "| Result Quality Gate | Value |",
                "| --- | --- |",
                f"| Clean for accuracy claims | {bool(result_quality.get('clean_for_accuracy_claims', False))} |",
                f"| Rows without SDK nodes | {len(result_quality.get('rows_without_sdk_nodes', []) or [])} |",
                f"| Rows with strict SDK failures | {len(result_quality.get('rows_with_strict_sdk_failures', []) or [])} |",
                f"| Rows with recovered SDK | {len(result_quality.get('rows_with_recovered_sdk', []) or [])} |",
                f"| Rows with official repair/visibility | {len(result_quality.get('rows_with_official_repair_or_visibility', []) or [])} |",
                f"| Rows with bounded repair violations | {len(result_quality.get('rows_with_bounded_repair_violations', []) or [])} |",
                "",
            ]
        )
    contributions = report.get("contribution_attribution", []) or []
    if contributions:
        lines.extend(
            [
                "| Dataset | Model | Split | Preset | Source | Trusted Acc | Delta | Avg Cost | Avg Time |",
                "| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for item in contributions:
            delta = item.get("delta_from_previous_preset")
            delta_text = "" if delta is None else f"{float(delta) * 100:.2f}%"
            lines.append(
                "| {dataset} | {model} | {split} | {preset} | {source} | {acc:.2f}% | {delta} | ${cost:.4f} | {time:.2f}s |".format(
                    dataset=item.get("dataset_name", ""),
                    model=item.get("model", ""),
                    split=item.get("split", ""),
                    preset=item.get("workflow_preset", ""),
                    source=item.get("contribution_source", ""),
                    acc=float(item.get("trusted_accuracy", 0.0)) * 100,
                    delta=delta_text,
                    cost=float(item.get("avg_sdk_cost_usd", 0.0)),
                    time=float(item.get("avg_execution_time_sec", 0.0)),
                )
            )
        lines.append("")
        operator_rows = [
            item
            for item in contributions
            if int(item.get("operator_skill_count") or 0) > 0
            or item.get("operator_skill_source_distribution")
            or item.get("operator_skill_capability_distribution")
        ]
        if operator_rows:
            lines.extend(
                [
                    "| Dataset | Model | Split | Preset | Operator Skills | Sources | Capabilities |",
                    "| --- | --- | --- | --- | ---: | --- | --- |",
                ]
            )
            for item in operator_rows:
                lines.append(
                    "| {dataset} | {model} | {split} | {preset} | {count} | {sources} | {capabilities} |".format(
                        dataset=item.get("dataset_name", ""),
                        model=item.get("model", ""),
                        split=item.get("split", ""),
                        preset=item.get("workflow_preset", ""),
                        count=int(item.get("operator_skill_count") or 0),
                        sources=_format_distribution(item.get("operator_skill_source_distribution", {})),
                        capabilities=_format_distribution(item.get("operator_skill_capability_distribution", {})),
                    )
                )
            lines.append("")
        error_rule_rows = [
            item
            for item in contributions
            if int(item.get("error_rule_count") or 0) > 0
            or item.get("error_rule_source_distribution")
            or item.get("error_rule_capability_distribution")
        ]
        if error_rule_rows:
            lines.extend(
                [
                    "| Dataset | Model | Split | Preset | Error Rules | Sources | Capabilities | Matched Failures |",
                    "| --- | --- | --- | --- | ---: | --- | --- | --- |",
                ]
            )
            for item in error_rule_rows:
                lines.append(
                    "| {dataset} | {model} | {split} | {preset} | {count} | {sources} | {capabilities} | {failures} |".format(
                        dataset=item.get("dataset_name", ""),
                        model=item.get("model", ""),
                        split=item.get("split", ""),
                        preset=item.get("workflow_preset", ""),
                        count=int(item.get("error_rule_count") or 0),
                        sources=_format_distribution(item.get("error_rule_source_distribution", {})),
                        capabilities=_format_distribution(item.get("error_rule_capability_distribution", {})),
                        failures=_format_distribution(item.get("error_rule_matched_failure_distribution", {})),
                    )
                )
            lines.append("")
        sdk_rows = [
            item
            for item in contributions
            if int(item.get("sdk_node_count") or 0) > 0
            or item.get("sdk_node_distribution")
            or item.get("sdk_backend_distribution")
            or item.get("sdk_runtime_stage_distribution")
        ]
        if sdk_rows:
            lines.extend(
                [
                    "| Dataset | Model | Split | Preset | SDK Nodes | Backends | Runtime Stages | Strict Failures | Recovered |",
                    "| --- | --- | --- | --- | --- | --- | --- | ---: | ---: |",
                ]
            )
            for item in sdk_rows:
                lines.append(
                    "| {dataset} | {model} | {split} | {preset} | {nodes} | {backends} | {stages} | {failures} | {recovered} |".format(
                        dataset=item.get("dataset_name", ""),
                        model=item.get("model", ""),
                        split=item.get("split", ""),
                        preset=item.get("workflow_preset", ""),
                        nodes=_format_distribution(item.get("sdk_node_distribution", {})),
                        backends=_format_distribution(item.get("sdk_backend_distribution", {})),
                        stages=_format_distribution(item.get("sdk_runtime_stage_distribution", {})),
                        failures=int(item.get("strict_sdk_node_failure_count") or 0),
                        recovered=int(item.get("sdk_recovered_after_error_count") or 0),
                    )
                )
            lines.append("")
        workflow_rows = [
            item
            for item in contributions
            if item.get("workflow_feature_enabled_distribution")
            or item.get("workflow_feature_stage_distribution")
            or item.get("workflow_feature_source_distribution")
            or int(item.get("grounding_contract_present_count") or 0) > 0
            or int(item.get("plan_ir_present_count") or 0) > 0
            or int(item.get("agent_runtime_contract_present_count") or 0) > 0
        ]
        if workflow_rows:
            lines.extend(
                [
                    "| Dataset | Model | Split | Preset | Enabled Features | Stages | Sources | Grounding Contracts | PlanIR Present | Runtime Contracts |",
                    "| --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: |",
                ]
            )
            for item in workflow_rows:
                lines.append(
                    "| {dataset} | {model} | {split} | {preset} | {features} | {stages} | {sources} | {grounding} | {plan_ir} | {runtime_contract} |".format(
                        dataset=item.get("dataset_name", ""),
                        model=item.get("model", ""),
                        split=item.get("split", ""),
                        preset=item.get("workflow_preset", ""),
                        features=_format_distribution(item.get("workflow_feature_enabled_distribution", {})),
                        stages=_format_distribution(item.get("workflow_feature_stage_distribution", {})),
                        sources=_format_distribution(item.get("workflow_feature_source_distribution", {})),
                        grounding=int(item.get("grounding_contract_present_count") or 0),
                        plan_ir=int(item.get("plan_ir_present_count") or 0),
                        runtime_contract=int(item.get("agent_runtime_contract_present_count") or 0),
                    )
                )
            lines.append("")
        validator_rows = [
            item
            for item in contributions
            if int(item.get("public_validator_ran_count") or 0) > 0
            or int(item.get("public_validator_contract_check_count") or 0) > 0
            or item.get("validator_check_name_distribution")
        ]
        if validator_rows:
            lines.extend(
                [
                    "| Dataset | Model | Split | Preset | Validator Runs | Contract Checks | Check Names |",
                    "| --- | --- | --- | --- | ---: | ---: | --- |",
                ]
            )
            for item in validator_rows:
                lines.append(
                    "| {dataset} | {model} | {split} | {preset} | {runs} | {checks} | {names} |".format(
                        dataset=item.get("dataset_name", ""),
                        model=item.get("model", ""),
                        split=item.get("split", ""),
                        preset=item.get("workflow_preset", ""),
                        runs=int(item.get("public_validator_ran_count") or 0),
                        checks=int(item.get("public_validator_contract_check_count") or 0),
                        names=_format_distribution(item.get("validator_check_name_distribution", {})),
                    )
                )
            lines.append("")
        repair_rows = [
            item
            for item in contributions
            if int(item.get("repair_attempt_total") or 0) > 0
            or int(item.get("public_repair_signal_count") or 0) > 0
            or int(item.get("bounded_repair_policy_violation_count") or 0) > 0
        ]
        if repair_rows:
            lines.extend(
                [
                    "| Dataset | Model | Split | Preset | Repair Attempts | Public Signals | Runtime Signals | Policy OK | Violations |",
                    "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for item in repair_rows:
                lines.append(
                    "| {dataset} | {model} | {split} | {preset} | {attempts} | {public_signals} | {runtime_signals} | {policy_ok} | {violations} |".format(
                        dataset=item.get("dataset_name", ""),
                        model=item.get("model", ""),
                        split=item.get("split", ""),
                        preset=item.get("workflow_preset", ""),
                        attempts=int(item.get("repair_attempt_total") or 0),
                        public_signals=int(item.get("public_repair_signal_count") or 0),
                        runtime_signals=int(item.get("runtime_error_repair_signal_count") or 0),
                        policy_ok=int(item.get("bounded_repair_policy_satisfied_count") or 0),
                        violations=int(item.get("bounded_repair_policy_violation_count") or 0),
                    )
                )
            lines.append("")
    else:
        lines.extend(
            [
                "No ablation result rows are available yet. This report is a shell around the current evidence; it does not claim model accuracy.",
                "",
            ]
        )
    validator_catalog = report.get("public_validator_catalog", {}) or {}
    catalog_checks = validator_catalog.get("checks", []) or []
    if catalog_checks:
        lines.extend(
            [
                "| Public Validator | Contract Refs | Failure Codes | Public Only |",
                "| --- | --- | --- | --- |",
            ]
        )
        for item in catalog_checks:
            lines.append(
                "| {name} | {refs} | {codes} | {public_only} |".format(
                    name=item.get("name", ""),
                    refs=", ".join(str(ref) for ref in item.get("contract_refs", []) or []),
                    codes=", ".join(str(code) for code in item.get("failure_codes", []) or []),
                    public_only=bool(item.get("public_contract_only", False)),
                )
            )
        lines.append("")
    operator_error_catalog = report.get("operator_error_rule_catalog", {}) or {}
    operator_catalog = operator_error_catalog.get("operator_skills", {}) or {}
    error_catalog = operator_error_catalog.get("error_rules", {}) or {}
    if operator_catalog or error_catalog:
        lines.extend(
            [
                "| Guidance Catalog | Items | Capabilities | Failure Codes | Public Only |",
                "| --- | ---: | --- | ---: | --- |",
                "| Operator skills | {count} | {capabilities} | {failure_codes} | {public_only} |".format(
                    count=int(operator_catalog.get("skill_count") or 0),
                    capabilities=", ".join(str(item) for item in operator_catalog.get("capabilities", []) or []),
                    failure_codes=int(operator_catalog.get("failure_code_count") or 0),
                    public_only=bool(operator_catalog.get("all_public_contract_only", False)),
                ),
                "| Error rules | {count} | {capabilities} | {failure_codes} | {public_only} |".format(
                    count=int(error_catalog.get("rule_count") or 0),
                    capabilities=", ".join(str(item) for item in error_catalog.get("capabilities", []) or []),
                    failure_codes=int(error_catalog.get("failure_code_count") or 0),
                    public_only=bool(error_catalog.get("all_public_contract_only", False)),
                ),
                "",
            ]
        )
    load_errors = report.get("load_errors", []) or []
    if load_errors:
        lines.extend(["| Missing/Unreadable Outcomes | Detail |", "| --- | --- |"])
        for item in load_errors[:20]:
            lines.append(f"| {item.get('outcomes_dir')} | {item.get('error')} |")
        lines.append("")
    return "\n".join(lines)


def _format_distribution(value: Any) -> str:
    if not isinstance(value, dict) or not value:
        return ""
    return ", ".join(f"{key}:{value[key]}" for key in sorted(value))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build final offline report from ablation reports and checkpoints.")
    parser.add_argument("--ablation-report", nargs="+", required=True)
    parser.add_argument("--checkpoint", nargs="*", default=[])
    parser.add_argument("--title", default="DataFlow Table Agent Runtime Report")
    parser.add_argument("--format", choices=["json", "markdown"], default="markdown")
    parser.add_argument("--output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_final_report(
        ablation_report_paths=args.ablation_report,
        checkpoint_paths=args.checkpoint,
        title=args.title,
    )
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            write_final_report(report, args.format, handle)
    else:
        write_final_report(report, args.format, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
