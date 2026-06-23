from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DatasetPreservationTarget:
    dataset: str
    total: int
    minimum_success: int
    required_counting_rules: tuple[str, ...] = ("one_pass_online",)
    description: str = ""

    @property
    def minimum_accuracy(self) -> float:
        return self.minimum_success / self.total if self.total else 0.0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["minimum_accuracy"] = self.minimum_accuracy
        return data


@dataclass(frozen=True)
class DatasetPreservationResult:
    dataset: str
    passed: bool
    success: int
    total: int
    accuracy: float
    target_success: int
    target_accuracy: float
    counting_rule: str
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULT_DUAL_PRESERVATION_TARGETS: dict[str, DatasetPreservationTarget] = {
    "ritbench": DatasetPreservationTarget(
        dataset="ritbench",
        total=90,
        minimum_success=75,
        required_counting_rules=("one_pass_online",),
        description=(
            "RITBench highest checkpoint must be converted from replay/ambiguity accounting "
            "into one-pass online success."
        ),
    ),
    "spreadsheetbench": DatasetPreservationTarget(
        dataset="spreadsheetbench",
        total=400,
        minimum_success=356,
        required_counting_rules=("one_pass_online", "online_route_union"),
        description=(
            "SpreadsheetBench highest checkpoint must remain reproducible by a normal online run "
            "or an explicitly allowed online route union."
        ),
    ),
}

_SUCCESS_FIELDS = (
    "one_pass_online_success",
    "online_success",
    "selected_success",
    "success_count",
    "success",
    "union_success",
)

_TOTAL_FIELDS = ("total", "task_count", "completed_count")


def evaluate_dual_preservation_gate(
    summary: dict[str, Any],
    *,
    targets: dict[str, DatasetPreservationTarget] | None = None,
) -> dict[str, Any]:
    targets = targets or DEFAULT_DUAL_PRESERVATION_TARGETS
    results = [
        evaluate_dataset_preservation_gate(
            _dataset_payload(summary, dataset),
            target=target,
        )
        for dataset, target in targets.items()
    ]
    return {
        "schema_version": "tableflow.dual_preservation_gate.v1",
        "passed": all(result.passed for result in results),
        "targets": {dataset: target.to_dict() for dataset, target in targets.items()},
        "results": [result.to_dict() for result in results],
    }


def evaluate_dataset_preservation_gate(
    payload: dict[str, Any],
    *,
    target: DatasetPreservationTarget,
) -> DatasetPreservationResult:
    counting_rule = str(payload.get("counting_rule") or payload.get("metric_scope") or "").strip()
    success = _first_int(payload, _SUCCESS_FIELDS)
    total = _first_int(payload, _TOTAL_FIELDS) or target.total
    accuracy = success / total if total else 0.0
    reasons: list[str] = []

    if counting_rule not in target.required_counting_rules:
        reasons.append(
            "counting_rule_not_allowed:"
            f"{counting_rule or '<missing>'}; expected one of {list(target.required_counting_rules)}"
        )
    if total != target.total:
        reasons.append(f"total_mismatch:{total}; expected {target.total}")
    if success < target.minimum_success:
        reasons.append(f"below_target:{success}; expected_at_least {target.minimum_success}")

    return DatasetPreservationResult(
        dataset=target.dataset,
        passed=not reasons,
        success=success,
        total=total,
        accuracy=accuracy,
        target_success=target.minimum_success,
        target_accuracy=target.minimum_accuracy,
        counting_rule=counting_rule,
        reasons=tuple(reasons),
    )


def load_preservation_summary(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_preservation_targets(path: str | Path) -> dict[str, DatasetPreservationTarget]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    targets = data.get("targets", data)
    if not isinstance(targets, dict):
        return {}
    loaded: dict[str, DatasetPreservationTarget] = {}
    for dataset, payload in targets.items():
        if not isinstance(payload, dict):
            continue
        loaded[str(dataset).lower()] = DatasetPreservationTarget(
            dataset=str(dataset).lower(),
            total=int(payload.get("total") or 0),
            minimum_success=int(payload.get("minimum_success") or 0),
            required_counting_rules=tuple(str(item) for item in payload.get("required_counting_rules", ["one_pass_online"])),
            description=str(payload.get("description") or payload.get("note") or ""),
        )
    return loaded


def write_preservation_gate_report(
    summary: dict[str, Any],
    path: str | Path,
    *,
    targets: dict[str, DatasetPreservationTarget] | None = None,
) -> dict[str, Any]:
    report = evaluate_dual_preservation_gate(summary, targets=targets)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def _dataset_payload(summary: dict[str, Any], dataset: str) -> dict[str, Any]:
    datasets = summary.get("datasets")
    if isinstance(datasets, dict):
        data = datasets.get(dataset) or datasets.get(dataset.lower()) or datasets.get(dataset.upper())
        if isinstance(data, dict):
            return data
    for row_key in ("rows", "records", "results"):
        rows = summary.get(row_key)
        if not isinstance(rows, list):
            continue
        matches = [row for row in rows if isinstance(row, dict) and str(row.get("dataset", "")).lower() == dataset.lower()]
        if matches:
            return _aggregate_record_rows(matches)
    return {}


def _aggregate_record_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    success = 0
    total = 0
    counting_rules: set[str] = set()
    for row in rows:
        total += 1
        counting_rule = str(row.get("counting_rule") or row.get("metric_scope") or "").strip()
        if counting_rule:
            counting_rules.add(counting_rule)
        success += int(_row_is_online_success(row))
    return {
        "success": success,
        "total": total,
        "counting_rule": next(iter(counting_rules)) if len(counting_rules) == 1 else "",
    }


def _row_is_online_success(row: dict[str, Any]) -> bool:
    if "one_pass_online_success" in row:
        return bool(row.get("one_pass_online_success"))
    if "online_success" in row:
        return bool(row.get("online_success"))
    if "selected_success" in row:
        return bool(row.get("selected_success"))
    if "success" in row:
        return bool(row.get("success"))
    return False


def _first_int(payload: dict[str, Any], fields: tuple[str, ...]) -> int:
    for field_name in fields:
        if field_name not in payload:
            continue
        try:
            return int(payload[field_name])
        except (TypeError, ValueError):
            continue
    return 0
