from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence


SCHEMA_VERSION = "dataflow.parallel_cycle_analysis.v1"
DEFAULT_JSON_NAME = "parallel_cycle_analysis.json"
DEFAULT_MARKDOWN_NAME = "parallel_cycle_analysis.md"

INFRA_PROVIDER = "infra_provider"
INFRA_TIMEOUT = "infra_timeout"
INFRA_OTHER = "infra_other"
CORRECT = "correct"
SEMANTIC_WRONG = "semantic_wrong"
UNSCORED = "unscored"

FINAL_STATUSES = (CORRECT, SEMANTIC_WRONG, INFRA_PROVIDER, INFRA_TIMEOUT, INFRA_OTHER, UNSCORED)
INFRA_STATUSES = {INFRA_PROVIDER, INFRA_TIMEOUT, INFRA_OTHER}
COMPARABLE_STATUSES = {CORRECT, SEMANTIC_WRONG}

UNSCORED_MARKERS = (
    "unscored",
    "no_deterministic_oracle",
    "validity only",
    "well-formed only",
    "well formed only",
    "artifact validity",
    "metric_scope_none",
    "external_unscored",
)
PROVIDER_MARKERS = (
    "provider",
    "quota",
    "rate_limit",
    "rate limit",
    "scheduler",
    "connection",
    "transport",
    "service unavailable",
)
TIMEOUT_MARKERS = (
    "timeout",
    "timed out",
    "time limit",
    "task_wall_timeout",
    "worker_batch_task_timeout",
)

# Taxonomy evidence is deliberately public-only. Offline scorer reports are
# never passed to these rules.
TAXONOMY_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "join_key_cardinality",
        (
            r"\bmerge\b",
            r"\bjoin\b",
            r"left_on|right_on|join[_ ]key|many.to.many|cardinalit|row[_ ]count|unmatched",
            r"lookup|mapping table|匹配|关联|连接|映射表",
        ),
    ),
    (
        "aggregation_grain",
        (
            r"groupby|group_by|aggregate|aggregation|wrong[_ ]grain|grain|named aggregation",
            r"\bsum\b|\bmean\b|\baverage\b|count\(|count aggregation|聚合|分组|汇总|粒度",
        ),
    ),
    (
        "pivot_shape",
        (r"pivot|pivot_table|unstack|melt|wide.to.long|long.to.wide|透视|宽表|长表",),
    ),
    (
        "schema_projection_order",
        (
            r"projection|schema[_ ]order|column[_ ]order|missing[_ ]column|extra[_ ]column",
            r"helper[_ ]column|duplicate[_ ]column|rename|drop\(|select columns|列顺序|输出列|字段顺序",
        ),
    ),
    (
        "null_blank_semantics",
        (r"\bnull\b|\bnan\b|missing|blank|empty cell|fillna|dropna|isna|缺失|空白|空值",),
    ),
    (
        "numeric_formula_rounding",
        (
            r"round|decimal|precision|normalize|standardize|min.max|z.score|percent|percentage",
            r"numeric|dtype|astype|calculation|formula scale|四舍五入|小数|归一化|标准化|百分比",
        ),
    ),
    (
        "date_time_normalization",
        (r"datetime|to_datetime|date format|timestamp|timezone|resample|日期|时间|时区",),
    ),
    (
        "categorical_mapping_string",
        (r"map_values|replace\(|str\.|regex|categor|concatenate|string format|文本|字符串|类别|标准化.*值",),
    ),
    (
        "sort_filter_topk",
        (r"sort_values|order by|ascending|descending|filter|query\(|top[ -]?k|rank|排序|筛选|过滤|排名",),
    ),
    (
        "formula_reference_scope",
        (
            r"formula|openpyxl.formula|translator|relative reference|absolute reference|shared formula",
            r"公式|相对引用|绝对引用|引用范围",
        ),
    ),
    (
        "workbook_target_range",
        (r"target[_ ]range|cell range|worksheet|sheet|merged range|named range|目标区域|工作表|单元格区域",),
    ),
    (
        "workbook_preservation_format",
        (
            r"preserv|style|format|number_format|fill|font|border|data_only|existing[_ ]content",
            r"保留|格式|样式|高亮|原有内容",
        ),
    ),
    (
        "output_artifact_contract",
        (r"missing[_ ]output|output[_ ]path|artifact|to_csv|to_excel|save\(|输出文件|保存路径|产物",),
    ),
    (
        "execution_code_error",
        (
            r"traceback|syntaxerror|typeerror|keyerror|valueerror|indexerror|permissionerror",
            r"returncode[^0-9]*[1-9]|execution[_ ]error|exception|执行错误",
        ),
    ),
)

DIRECT_DIAGNOSTIC_KEYS = {
    "blocking_issues",
    "warnings",
    "advisory_public_failures",
    "artifact_public_failures",
    "issues",
    "failure_families",
    "stop_reasons",
    "stderr",
    "error",
    "errors",
    "message",
    "code",
    "repair_hint",
}
FORBIDDEN_ATTRIBUTION_KEY_PARTS = {
    "gold",
    "expected",
    "evaluator",
    "score_rule",
    "benchmark",
    "offline",
    "oracle",
    "answer",
}

DIFFERENCE_COUNT_PATTERN = re.compile(
    r"(?:diff(?:erence)?|mismatch|changed|incorrect|missing|extra).*(?:count|cells?|rows?|columns?|formulas?|styles?|values?|structure)$|"
    r"^(?:diff(?:erence)?|mismatch|changed|incorrect|missing|extra)[_a-z]*(?:count)?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RunSpec:
    label: str
    sources: tuple[Path, ...]
    discover_retries: bool = True


@dataclass(frozen=True)
class SummaryRef:
    path: Path
    attempt_index: int
    source_index: int
    job_name: str = ""


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object in {path}")
    return value


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _normalize_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, str)):
        return str(value)
    if isinstance(value, Mapping):
        return "\n".join(f"{key}: {_normalize_text(item)}" for key, item in value.items())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return "\n".join(_normalize_text(item) for item in value)
    return str(value)


def _contains_any(text: str, markers: Iterable[str]) -> bool:
    normalized = text.casefold()
    return any(marker in normalized for marker in markers)


def _infrastructure_status(row: Mapping[str, Any]) -> str | None:
    fields = [
        row.get("evaluation_status"),
        row.get("worker_batch_status"),
        row.get("failure_type"),
        row.get("status"),
        row.get("infrastructure_events"),
    ]
    runtime_result = row.get("runtime_result")
    if isinstance(runtime_result, Mapping):
        fields.extend([runtime_result.get("failure_type"), runtime_result.get("stop_reasons")])
        for attempt in runtime_result.get("attempts") or []:
            if not isinstance(attempt, Mapping):
                continue
            fields.extend([attempt.get("failure_type"), attempt.get("stop_reasons")])
            execution = attempt.get("execution_result")
            if isinstance(execution, Mapping):
                fields.extend([execution.get("error"), execution.get("stderr")])
            reflection = attempt.get("reflection_report")
            if isinstance(reflection, Mapping):
                fields.extend([reflection.get("failure_families"), reflection.get("stop_reasons")])
    text = _normalize_text(fields).casefold()
    if _contains_any(text, TIMEOUT_MARKERS):
        return INFRA_TIMEOUT
    if _contains_any(text, PROVIDER_MARKERS):
        return INFRA_PROVIDER
    evaluation_status = str(row.get("evaluation_status") or "").casefold()
    if evaluation_status.startswith("unresolved_") or "infrastructure" in evaluation_status:
        return INFRA_OTHER
    return None


def _report_is_unscored(report: Mapping[str, Any]) -> bool:
    if report.get("scored") is False:
        return True
    scope_text = _normalize_text(
        [report.get("source"), report.get("metric_scope"), report.get("evaluation_status")]
    ).casefold()
    return _contains_any(scope_text, UNSCORED_MARKERS)


def _report_declares_exact_metric(report: Mapping[str, Any]) -> bool:
    metric_text = _normalize_text(
        [
            report.get("source"),
            report.get("metric_scope"),
            report.get("metric"),
            report.get("comparison_mode"),
        ]
    ).casefold()
    return "exact" in metric_text


def _exact_boolean(row: Mapping[str, Any]) -> bool | None:
    report = row.get("benchmark_report")
    report = report if isinstance(report, Mapping) else {}
    if row.get("scored_task") is False or _report_is_unscored(report):
        return None
    evaluation_status = str(row.get("evaluation_status") or "").casefold()
    if _contains_any(evaluation_status, UNSCORED_MARKERS):
        return None

    for key in ("offline_success", "gold_exact", "exact_match"):
        value = row.get(key)
        if isinstance(value, bool):
            return value
    for key in ("gold_exact", "exact_match"):
        value = report.get(key)
        if isinstance(value, bool):
            return value
    if _report_declares_exact_metric(report):
        success = report.get("success")
        if isinstance(success, bool):
            return success
        score = row.get("offline_score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            return float(score) == 1.0
    return None


def adjudicate_row(row: Mapping[str, Any]) -> str:
    infrastructure = _infrastructure_status(row)
    if infrastructure:
        return infrastructure
    exact = _exact_boolean(row)
    if exact is None:
        return UNSCORED
    return CORRECT if exact else SEMANTIC_WRONG


def _extract_difference_counts(row: Mapping[str, Any]) -> dict[str, int | float]:
    report = row.get("benchmark_report")
    if not isinstance(report, Mapping):
        return {}
    counts: dict[str, int | float] = {}

    def visit(value: Any, prefix: str = "") -> None:
        if not isinstance(value, Mapping):
            return
        for key, item in value.items():
            normalized_key = re.sub(r"[^a-z0-9]+", "_", str(key).casefold()).strip("_")
            path = f"{prefix}.{normalized_key}" if prefix else normalized_key
            if isinstance(item, Mapping):
                visit(item, path)
            elif (
                isinstance(item, (int, float))
                and not isinstance(item, bool)
                and DIFFERENCE_COUNT_PATTERN.search(normalized_key)
            ):
                counts[path] = item

    visit(report)
    return dict(sorted(counts.items()))


def _attempt_suffix(path: Path) -> int:
    for part in reversed(path.parts):
        match = re.search(r"_infra_retry_(\d+)$", part)
        if match:
            return int(match.group(1))
    return 0


def _summary_has_rows(path: Path) -> bool:
    try:
        return isinstance(_read_json(path).get("rows"), list)
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _resolve_recorded_path(value: Any, *, workdir: Path, owner_path: Path) -> Path | None:
    if not str(value or "").strip():
        return None
    path = Path(str(value))
    if path.is_absolute():
        return path
    candidates = (workdir / path, owner_path.parent / path, Path.cwd() / path)
    return next((candidate for candidate in candidates if candidate.exists()), candidates[0])


def _cycle_summary_refs(path: Path, *, source_index: int) -> tuple[list[SummaryRef], list[str]]:
    payload = _read_json(path)
    refs: list[SummaryRef] = []
    warnings: list[str] = []
    for job in payload.get("jobs") or []:
        if not isinstance(job, Mapping):
            continue
        job_name = str(job.get("name") or "")
        workdir = Path(str(job.get("workdir") or path.parent))
        if not workdir.is_absolute():
            workdir = path.parent / workdir
        attempts: list[Mapping[str, Any]] = []
        initial = job.get("initial_attempt")
        if isinstance(initial, Mapping):
            attempts.append(initial)
        attempts.extend(item for item in job.get("infrastructure_retry_runs") or [] if isinstance(item, Mapping))
        if not attempts and job.get("latest_summary_path"):
            attempts.append(
                {
                    "attempt_index": int(job.get("infrastructure_retries_used") or 0),
                    "summary_path": job.get("latest_summary_path"),
                }
            )
        for attempt in attempts:
            summary_path = _resolve_recorded_path(
                attempt.get("summary_path"), workdir=workdir, owner_path=path
            )
            if summary_path is None:
                output_root = attempt.get("output_root")
                dataset = job.get("dataset")
                if output_root and dataset:
                    summary_path = _resolve_recorded_path(
                        Path(str(output_root)) / str(dataset) / "summary.json",
                        workdir=workdir,
                        owner_path=path,
                    )
            if summary_path is None or not summary_path.is_file():
                warnings.append(
                    f"missing summary for {job_name or 'job'} attempt {attempt.get('attempt_index', '?')}"
                )
                continue
            refs.append(
                SummaryRef(
                    path=summary_path.resolve(),
                    attempt_index=int(attempt.get("attempt_index") or _attempt_suffix(summary_path)),
                    source_index=source_index,
                    job_name=job_name,
                )
            )
    return refs, warnings


def _plain_source_refs(
    path: Path,
    *,
    source_index: int,
    discover_retries: bool,
) -> tuple[list[SummaryRef], list[str]]:
    warnings: list[str] = []
    if path.is_file() and path.name == "benchmark_smoke_row.json":
        return [SummaryRef(path.resolve(), _attempt_suffix(path), source_index)], warnings
    if path.is_file() and path.name == "summary.json":
        paths = [path]
    else:
        direct = path / "summary.json"
        if direct.is_file() and _summary_has_rows(direct):
            paths = [direct]
        else:
            paths = [candidate for candidate in sorted(path.rglob("summary.json")) if _summary_has_rows(candidate)]
    if discover_retries and path.is_dir() and "_infra_retry_" not in path.name:
        for retry_root in sorted(path.parent.glob(f"{path.name}_infra_retry_*")):
            paths.extend(
                candidate
                for candidate in sorted(retry_root.rglob("summary.json"))
                if _summary_has_rows(candidate)
            )
    if not paths:
        row_files = sorted(path.rglob("benchmark_smoke_row.json")) if path.is_dir() else []
        paths = row_files
    if not paths:
        warnings.append(f"no benchmark rows found under {path}")
    refs = [
        SummaryRef(candidate.resolve(), _attempt_suffix(candidate), source_index)
        for candidate in dict.fromkeys(paths)
    ]
    return refs, warnings


def discover_summary_refs(spec: RunSpec) -> tuple[list[SummaryRef], list[str]]:
    refs: list[SummaryRef] = []
    warnings: list[str] = []
    for source_index, raw_path in enumerate(spec.sources):
        path = raw_path.resolve()
        if not path.exists():
            raise FileNotFoundError(path)
        cycle_path = path / "cycle_summary.json" if path.is_dir() else path
        is_cycle = cycle_path.is_file() and cycle_path.name == "cycle_summary.json"
        if is_cycle:
            found, source_warnings = _cycle_summary_refs(cycle_path, source_index=source_index)
        else:
            found, source_warnings = _plain_source_refs(
                path,
                source_index=source_index,
                discover_retries=spec.discover_retries,
            )
        refs.extend(found)
        warnings.extend(source_warnings)
    unique: dict[Path, SummaryRef] = {}
    for ref in refs:
        unique.setdefault(ref.path, ref)
    ordered = sorted(unique.values(), key=lambda ref: (ref.source_index, ref.attempt_index, str(ref.path)))
    return ordered, warnings


def _rows_from_ref(ref: SummaryRef) -> list[dict[str, Any]]:
    payload = _read_json(ref.path)
    if ref.path.name == "benchmark_smoke_row.json":
        rows = [payload]
        summary_dataset = ""
    else:
        raw_rows = payload.get("rows")
        rows = [dict(row) for row in raw_rows or [] if isinstance(row, Mapping)]
        summary_dataset = str(payload.get("dataset") or "")
    for row in rows:
        if not row.get("dataset") and summary_dataset:
            row["dataset"] = summary_dataset
        row["_analysis_source_path"] = str(ref.path)
        row["_analysis_attempt_index"] = ref.attempt_index
        row["_analysis_source_index"] = ref.source_index
        row["_analysis_job_name"] = ref.job_name
    return rows


def _sanitize_public_evidence(value: Any) -> Any:
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]+", "_", str(key).casefold()).strip("_")
            if any(part in normalized for part in FORBIDDEN_ATTRIBUTION_KEY_PARTS):
                continue
            sanitized[str(key)] = _sanitize_public_evidence(item)
        return sanitized
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_sanitize_public_evidence(item) for item in value]
    return value


def _allowed_issue_text(value: Any) -> str:
    if isinstance(value, Mapping):
        allowed = {
            str(key): _sanitize_public_evidence(item)
            for key, item in value.items()
            if str(key) in DIRECT_DIAGNOSTIC_KEYS
        }
        return _normalize_text(allowed)
    return _normalize_text(_sanitize_public_evidence(value))


def _script_texts(row: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    runtime_result = row.get("runtime_result")
    if not isinstance(runtime_result, Mapping):
        return texts
    for attempt in runtime_result.get("attempts") or []:
        if not isinstance(attempt, Mapping):
            continue
        script_path = attempt.get("script_path")
        if script_path:
            path = Path(str(script_path))
            if path.is_file():
                try:
                    texts.append(path.read_text(encoding="utf-8", errors="replace")[:120_000])
                except OSError:
                    pass
    return texts


def public_attribution_evidence(row: Mapping[str, Any]) -> tuple[str, str]:
    context_parts = [str(row.get("task_objective") or "")]
    public_task = row.get("public_task")
    if isinstance(public_task, Mapping):
        context_parts.append(str(public_task.get("task_objective") or ""))
    context_parts.extend(_script_texts(row))

    diagnostics: list[str] = []
    runtime_result = row.get("runtime_result")
    if isinstance(runtime_result, Mapping):
        diagnostics.extend(_allowed_issue_text(runtime_result.get(key)) for key in ("failure_type", "stop_reasons"))
        for attempt in runtime_result.get("attempts") or []:
            if not isinstance(attempt, Mapping):
                continue
            diagnostics.append(_allowed_issue_text(attempt.get("payload_summary")))
            execution = attempt.get("execution_result")
            if isinstance(execution, Mapping):
                diagnostics.extend(
                    _allowed_issue_text(execution.get(key)) for key in ("stderr", "returncode")
                )
            hygiene = attempt.get("hygiene_report")
            if isinstance(hygiene, Mapping):
                diagnostics.append(_allowed_issue_text(hygiene.get("issues")))
            for report_key in (
                "semantic_risk_report",
                "workbook_evidence_report",
                "reflection_report",
            ):
                report = attempt.get(report_key)
                if isinstance(report, Mapping):
                    diagnostics.append(_allowed_issue_text(report))
            diagnostics.append(_allowed_issue_text(attempt.get("finalizer_reports")))
    return "\n".join(context_parts), "\n".join(diagnostics)


def classify_failure(row: Mapping[str, Any]) -> dict[str, Any]:
    context, diagnostics = public_attribution_evidence(row)
    direct: list[str] = []
    inferred: list[str] = []
    for family, patterns in TAXONOMY_PATTERNS:
        if any(re.search(pattern, diagnostics, flags=re.IGNORECASE) for pattern in patterns):
            direct.append(family)
        elif any(re.search(pattern, context, flags=re.IGNORECASE) for pattern in patterns):
            inferred.append(family)
    if direct:
        families = direct[:5]
        confidence = "public_diagnostic"
    elif inferred:
        families = inferred[:4]
        confidence = "public_context_inferred"
    else:
        families = ["unattributed_public_evidence"]
        confidence = "insufficient_public_evidence"
    return {"families": families, "confidence": confidence}


def _task_key(row: Mapping[str, Any]) -> tuple[str, str] | None:
    dataset = str(row.get("dataset") or "").strip()
    task_id = str(row.get("task_id") or "").strip()
    return (dataset, task_id) if dataset and task_id else None


def load_run(spec: RunSpec) -> dict[str, Any]:
    refs, warnings = discover_summary_refs(spec)
    history: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for ref in refs:
        for row in _rows_from_ref(ref):
            key = _task_key(row)
            if key is not None:
                history[key].append(row)

    tasks: dict[tuple[str, str], dict[str, Any]] = {}
    status_counts: Counter[str] = Counter()
    retry_counts = Counter()
    taxonomy_counts: Counter[str] = Counter()
    taxonomy_tasks: dict[str, list[str]] = defaultdict(list)
    for key in sorted(history):
        attempts = sorted(
            history[key],
            key=lambda row: (
                int(row.get("_analysis_source_index") or 0),
                int(row.get("_analysis_attempt_index") or 0),
                str(row.get("created_at") or ""),
            ),
        )
        initial = attempts[0]
        final = attempts[-1]
        initial_status = adjudicate_row(initial)
        final_status = adjudicate_row(final)
        status_counts[final_status] += 1
        if len(attempts) > 1:
            retry_counts["tasks_retried"] += 1
        if initial_status in INFRA_STATUSES and final_status not in INFRA_STATUSES:
            retry_counts["infra_recovered"] += 1
            retry_counts[f"infra_recovered_to_{final_status}"] += 1
        if final_status in INFRA_STATUSES:
            retry_counts["infra_unresolved"] += 1

        taxonomy = classify_failure(final) if final_status == SEMANTIC_WRONG else None
        task_ref = f"{key[0]}/{key[1]}"
        if taxonomy:
            for family in taxonomy["families"]:
                taxonomy_counts[family] += 1
                taxonomy_tasks[family].append(task_ref)
        tasks[key] = {
            "dataset": key[0],
            "task_id": key[1],
            "status": final_status,
            "initial_status": initial_status,
            "attempt_count": len(attempts),
            "retry_count": max(0, len(attempts) - 1),
            "final_attempt_index": int(final.get("_analysis_attempt_index") or 0),
            "final_source": str(final.get("_analysis_source_path") or ""),
            "gold_difference_counts": _extract_difference_counts(final),
            "failure_taxonomy": taxonomy,
        }

    denominator = status_counts[CORRECT] + status_counts[SEMANTIC_WRONG]
    return {
        "label": spec.label,
        "sources": [str(path) for path in spec.sources],
        "summary_sources": [str(ref.path) for ref in refs],
        "warnings": warnings,
        "task_count": len(tasks),
        "status_counts": {status: status_counts[status] for status in FINAL_STATUSES},
        "exact_gold": {
            "correct": status_counts[CORRECT],
            "denominator": denominator,
            "accuracy": status_counts[CORRECT] / denominator if denominator else None,
            "scored_coverage": denominator / len(tasks) if tasks else None,
        },
        "retry_adjudication": {
            "tasks_retried": retry_counts["tasks_retried"],
            "infra_recovered": retry_counts["infra_recovered"],
            "infra_recovered_to_correct": retry_counts[f"infra_recovered_to_{CORRECT}"],
            "infra_recovered_to_semantic_wrong": retry_counts[f"infra_recovered_to_{SEMANTIC_WRONG}"],
            "infra_unresolved": retry_counts["infra_unresolved"],
        },
        "failure_taxonomy": {
            "counts": dict(sorted(taxonomy_counts.items())),
            "tasks": {family: sorted(task_ids) for family, task_ids in sorted(taxonomy_tasks.items())},
        },
        "tasks": tasks,
    }


def _task_list_item(task: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    value = {
        "dataset": task["dataset"],
        "task_id": task["task_id"],
    }
    value.update(extra)
    return value


def compare_runs(baseline: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict[str, Any]:
    before_tasks = baseline["tasks"]
    after_tasks = candidate["tasks"]
    groups: dict[str, list[dict[str, Any]]] = {
        "improved": [],
        "regressed": [],
        "still_wrong": [],
        "still_correct": [],
        "infrastructure_or_unscored": [],
        "missing": [],
    }
    for key in sorted(set(before_tasks) | set(after_tasks)):
        before = before_tasks.get(key)
        after = after_tasks.get(key)
        if before is None or after is None:
            present = before or after
            groups["missing"].append(
                _task_list_item(
                    present,
                    baseline_status=before["status"] if before else "missing",
                    candidate_status=after["status"] if after else "missing",
                )
            )
            continue
        before_status = before["status"]
        after_status = after["status"]
        common = {
            "baseline_status": before_status,
            "candidate_status": after_status,
            "baseline_gold_difference_counts": before["gold_difference_counts"],
            "candidate_gold_difference_counts": after["gold_difference_counts"],
        }
        if before_status not in COMPARABLE_STATUSES or after_status not in COMPARABLE_STATUSES:
            groups["infrastructure_or_unscored"].append(_task_list_item(after, **common))
        elif before_status == SEMANTIC_WRONG and after_status == CORRECT:
            groups["improved"].append(_task_list_item(after, **common))
        elif before_status == CORRECT and after_status == SEMANTIC_WRONG:
            groups["regressed"].append(
                _task_list_item(after, **common, failure_taxonomy=after["failure_taxonomy"])
            )
        elif before_status == SEMANTIC_WRONG and after_status == SEMANTIC_WRONG:
            groups["still_wrong"].append(
                _task_list_item(after, **common, failure_taxonomy=after["failure_taxonomy"])
            )
        else:
            groups["still_correct"].append(_task_list_item(after, **common))
    return {
        **{name: values for name, values in groups.items()},
        "counts": {name: len(values) for name, values in groups.items()},
        "net_exact_change": len(groups["improved"]) - len(groups["regressed"]),
    }


def _public_run_summary(run: Mapping[str, Any]) -> dict[str, Any]:
    summary = {key: value for key, value in run.items() if key != "tasks"}
    task_values = sorted(run["tasks"].values(), key=lambda item: (item["dataset"], item["task_id"]))
    summary["status_tasks"] = {
        status: [
            {"dataset": item["dataset"], "task_id": item["task_id"]}
            for item in task_values
            if item["status"] == status
        ]
        for status in FINAL_STATUSES
    }
    summary["task_adjudications"] = [
        {
            "dataset": item["dataset"],
            "task_id": item["task_id"],
            "status": item["status"],
            "initial_status": item["initial_status"],
            "attempt_count": item["attempt_count"],
            "retry_count": item["retry_count"],
            "final_attempt_index": item["final_attempt_index"],
            "final_source": item["final_source"],
            "gold_difference_counts": item["gold_difference_counts"],
            "failure_taxonomy": item["failure_taxonomy"],
        }
        for item in task_values
    ]
    return summary


def build_report(baseline_spec: RunSpec, candidate_spec: RunSpec) -> dict[str, Any]:
    baseline = load_run(baseline_spec)
    candidate = load_run(candidate_spec)
    return {
        "schema_version": SCHEMA_VERSION,
        "policy": {
            "correctness": "offline exact-Gold result only; runtime acceptance is ignored",
            "retry_adjudication": "latest task row after infrastructure-only retries is final",
            "infrastructure": "provider, timeout, and other infrastructure outcomes are separate from semantic wrong",
            "taxonomy": "public task, generated script, execution, and public validation reports only",
            "offline_boundary": "Gold/evaluator data is limited to exact status and numeric difference counts; it is never taxonomy evidence or runtime input",
        },
        "baseline": _public_run_summary(baseline),
        "candidate": _public_run_summary(candidate),
        "comparison": compare_runs(baseline, candidate),
    }


def _format_accuracy(value: Any) -> str:
    return "n/a" if value is None else f"{float(value):.2%}"


def _markdown_task_list(items: Sequence[Mapping[str, Any]]) -> list[str]:
    if not items:
        return ["- None"]
    return [f"- `{item['dataset']}/{item['task_id']}`" for item in items]


def render_markdown(report: Mapping[str, Any]) -> str:
    baseline = report["baseline"]
    candidate = report["candidate"]
    comparison = report["comparison"]
    lines = [
        "# Parallel Benchmark Cycle Analysis",
        "",
        "Correctness is offline exact-Gold only. Runtime acceptance is ignored.",
        "Provider failures and timeouts are reported outside semantic failures.",
        "",
        "## Exact-Gold Summary",
        "",
        "| Run | Correct | Scored denominator | Accuracy | Provider | Timeout | Other infra | Semantic wrong | Unscored |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for run in (baseline, candidate):
        exact = run["exact_gold"]
        counts = run["status_counts"]
        lines.append(
            f"| {run['label']} | {exact['correct']} | {exact['denominator']} | {_format_accuracy(exact['accuracy'])} | "
            f"{counts[INFRA_PROVIDER]} | {counts[INFRA_TIMEOUT]} | {counts[INFRA_OTHER]} | "
            f"{counts[SEMANTIC_WRONG]} | {counts[UNSCORED]} |"
        )
    lines.extend(
        [
            "",
            "## Comparison",
            "",
            "| Improved | Regressed | Still wrong | Still correct | Infra/unscored | Missing | Net |",
            "|---:|---:|---:|---:|---:|---:|---:|",
            f"| {comparison['counts']['improved']} | {comparison['counts']['regressed']} | "
            f"{comparison['counts']['still_wrong']} | {comparison['counts']['still_correct']} | "
            f"{comparison['counts']['infrastructure_or_unscored']} | {comparison['counts']['missing']} | "
            f"{comparison['net_exact_change']:+d} |",
        ]
    )
    for name in ("improved", "regressed", "still_wrong", "still_correct"):
        lines.extend(["", f"### {name.replace('_', ' ').title()}", "", *_markdown_task_list(comparison[name])])

    lines.extend(["", "## Candidate Failure Taxonomy", ""])
    taxonomy_counts = candidate["failure_taxonomy"]["counts"]
    if taxonomy_counts:
        lines.extend(["| Family | Tasks |", "|---|---:|"])
        for family, count in taxonomy_counts.items():
            lines.append(f"| `{family}` | {count} |")
    else:
        lines.append("- None")

    lines.extend(["", "## Candidate Outcome Buckets", ""])
    for status in (SEMANTIC_WRONG, INFRA_PROVIDER, INFRA_TIMEOUT, INFRA_OTHER, UNSCORED):
        items = candidate["status_tasks"][status]
        lines.extend([f"### {status.replace('_', ' ').title()}", "", *_markdown_task_list(items), ""])

    lines.extend(["", "## Retry Adjudication", ""])
    for run in (baseline, candidate):
        retry = run["retry_adjudication"]
        lines.append(
            f"- **{run['label']}**: retried {retry['tasks_retried']}, recovered {retry['infra_recovered']} "
            f"({retry['infra_recovered_to_correct']} correct, "
            f"{retry['infra_recovered_to_semantic_wrong']} semantic wrong), unresolved {retry['infra_unresolved']}"
        )
    return "\n".join(lines).rstrip() + "\n"


def write_report(
    report: Mapping[str, Any],
    *,
    output_dir: Path,
    json_name: str = DEFAULT_JSON_NAME,
    markdown_name: str = DEFAULT_MARKDOWN_NAME,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / json_name
    markdown_path = output_dir / markdown_name
    _write_json(json_path, report)
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, markdown_path


def _resolve_manifest_path(value: Any, *, manifest_dir: Path) -> Path:
    path = Path(str(value))
    return path if path.is_absolute() else manifest_dir / path


def _spec_from_manifest(value: Any, *, default_label: str, manifest_dir: Path) -> RunSpec:
    if isinstance(value, str):
        return RunSpec(default_label, (_resolve_manifest_path(value, manifest_dir=manifest_dir),))
    if not isinstance(value, Mapping):
        raise ValueError(f"manifest.{default_label} must be a path or object")
    raw_sources = value.get("sources")
    if raw_sources is None and value.get("path") is not None:
        raw_sources = [value["path"]]
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ValueError(f"manifest.{default_label}.sources must be a non-empty list")
    return RunSpec(
        label=str(value.get("label") or default_label),
        sources=tuple(_resolve_manifest_path(item, manifest_dir=manifest_dir) for item in raw_sources),
        discover_retries=bool(value.get("discover_retries", True)),
    )


def analyze_manifest(manifest_path: Path) -> tuple[dict[str, Any], Path, Path]:
    manifest_path = manifest_path.resolve()
    manifest = _read_json(manifest_path)
    manifest_dir = manifest_path.parent
    baseline = _spec_from_manifest(manifest.get("baseline"), default_label="baseline", manifest_dir=manifest_dir)
    candidate = _spec_from_manifest(manifest.get("candidate"), default_label="candidate", manifest_dir=manifest_dir)
    output_dir = _resolve_manifest_path(
        manifest.get("output_dir") or "parallel_cycle_analysis",
        manifest_dir=manifest_dir,
    )
    report = build_report(baseline, candidate)
    json_path, markdown_path = write_report(
        report,
        output_dir=output_dir,
        json_name=str(manifest.get("json_name") or DEFAULT_JSON_NAME),
        markdown_name=str(manifest.get("markdown_name") or DEFAULT_MARKDOWN_NAME),
    )
    return report, json_path, markdown_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare benchmark cycles using post-run exact-Gold results and public-only attribution."
    )
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--baseline-label", default="baseline")
    parser.add_argument("--candidate-label", default="candidate")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--no-discover-retries", action="store_true")
    args = parser.parse_args(argv)

    if args.manifest:
        if args.baseline or args.candidate or args.output_dir:
            parser.error("--manifest cannot be combined with --baseline, --candidate, or --output-dir")
        _, json_path, markdown_path = analyze_manifest(args.manifest)
    else:
        if not args.baseline or not args.candidate or not args.output_dir:
            parser.error("--baseline, --candidate, and --output-dir are required without --manifest")
        discover_retries = not args.no_discover_retries
        report = build_report(
            RunSpec(args.baseline_label, (args.baseline,), discover_retries),
            RunSpec(args.candidate_label, (args.candidate,), discover_retries),
        )
        json_path, markdown_path = write_report(report, output_dir=args.output_dir)
    print(json.dumps({"json": str(json_path), "markdown": str(markdown_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
