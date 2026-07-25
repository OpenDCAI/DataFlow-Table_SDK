"""Run the small product-oriented extraction regression suite."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import runpy
import statistics
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

from tableflow.extraction.extraction_entry import ExtractionEntry


DEFAULT_CASE_ROOT = (
    Path(__file__).resolve().parents[1]
    / "tests"
    / "fixtures"
    / "extraction_regression"
)


def load_manifest(path: Path) -> Dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = list(payload.get("cases") or [])
    if not 3 <= len(cases) <= 5:
        raise ValueError(
            "The product regression suite must contain 3 to 5 cases."
        )
    ids = [str(case.get("id") or "") for case in cases]
    if any(not case_id for case_id in ids) or len(ids) != len(set(ids)):
        raise ValueError("Every case must have a unique non-empty id.")
    return payload


def prepare_generated_assets(case_root: Path) -> List[Path]:
    generated = case_root / "generated"
    generated.mkdir(parents=True, exist_ok=True)
    table_path = generated / "quarterly_kpi_table.png"
    chart_path = generated / "monthly_sales_chart.png"
    _render_table_image(
        case_root / "image_sources" / "quarterly_kpi.csv",
        table_path,
    )
    _render_chart_image(
        case_root / "image_sources" / "monthly_sales.csv",
        chart_path,
    )
    return [table_path, chart_path]


def _render_table_image(source: Path, destination: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont

    with source.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    width = 720
    row_height = 58
    margin = 28
    height = margin * 2 + row_height * len(rows)
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=22)
    column_width = (width - margin * 2) // len(rows[0])
    for row_index, row in enumerate(rows):
        for column_index, value in enumerate(row):
            left = margin + column_index * column_width
            top = margin + row_index * row_height
            right = left + column_width
            bottom = top + row_height
            fill = "#dceaf7" if row_index == 0 else "white"
            draw.rectangle(
                (left, top, right, bottom),
                fill=fill,
                outline="#24445f",
                width=2,
            )
            draw.text(
                (left + 12, top + 16),
                str(value),
                fill="#102838",
                font=font,
            )
    image.save(destination)


def _render_chart_image(source: Path, destination: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    with source.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    months = [str(row["month"]) for row in rows]
    sales = [float(row["sales"]) for row in rows]
    fig, ax = plt.subplots(figsize=(8, 4.5))
    bars = ax.bar(months, sales, color="#2f6f8f")
    ax.set_title("Monthly Sales")
    ax.set_ylabel("Sales")
    ax.grid(axis="y", alpha=0.2)
    for bar, value in zip(bars, sales):
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            value + 2,
            f"{value:g}",
            ha="center",
            va="bottom",
        )
    fig.tight_layout()
    fig.savefig(destination, dpi=150)
    plt.close(fig)


def validate_case_files(
    cases: Iterable[Dict[str, Any]],
    case_root: Path,
) -> List[str]:
    errors: List[str] = []
    for case in cases:
        case_id = str(case.get("id") or "")
        if not case.get("question"):
            errors.append(f"{case_id}: question is missing")
        if not case.get("user_context"):
            errors.append(f"{case_id}: user_context is missing")
        if not case.get("follow_ups"):
            errors.append(f"{case_id}: follow_ups are missing")
        if not case.get("checks"):
            errors.append(f"{case_id}: checks are missing")
        for datasource in case.get("datasources") or []:
            path = case_root / str(datasource.get("path") or "")
            if not path.is_file():
                errors.append(
                    f"{case_id}: datasource does not exist: {path}"
                )
    return errors


def build_datasource_specs(
    case: Dict[str, Any],
    case_root: Path,
) -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    for datasource in case.get("datasources") or []:
        name = str(datasource["name"])
        datasource_type = str(datasource["type"]).lower()
        connection_config = {
            "file_path": str(
                (case_root / str(datasource["path"])).resolve()
            ),
        }
        if datasource_type != "image":
            connection_config["table_name"] = name
        specs.append(
            {
                "name": name,
                "type": datasource_type,
                "connection_config": connection_config,
            }
        )
    return specs


def evaluate_result(
    result: Dict[str, Any],
    checks: Dict[str, Any],
    elapsed_seconds: float,
) -> Dict[str, Any]:
    query_data = result.get("query_result_data") or {}
    rows = list(query_data.get("data") or [])
    columns = [str(column) for column in query_data.get("columns") or []]
    failures: List[str] = []

    if checks.get("success") is True and not result.get("success"):
        failures.append("result was not successful")
    required = [str(column) for column in checks.get("required_columns") or []]
    normalized_columns = {column.strip().lower() for column in columns}
    missing = [
        column
        for column in required
        if column.strip().lower() not in normalized_columns
    ]
    if missing:
        failures.append(f"missing required columns: {missing}")

    row_count = int(query_data.get("row_count") or 0)
    if "row_count" in checks and row_count != int(checks["row_count"]):
        failures.append(
            f"row_count={row_count}, expected={checks['row_count']}"
        )
    if row_count < int(checks.get("min_row_count") or 0):
        failures.append(
            f"row_count={row_count}, minimum={checks['min_row_count']}"
        )

    for expected in checks.get("expected_cells") or []:
        column = str(expected["column"])
        value = expected.get("value")
        if not any(
            _values_equal(row.get(column), value)
            for row in rows
            if isinstance(row, dict)
        ):
            failures.append(
                f"expected cell not found: {column}={value!r}"
            )

    selected_phase = str(
        (result.get("hybrid_metrics") or {}).get("selected_phase") or ""
    )
    expected_phase = str(checks.get("selected_phase") or "")
    if expected_phase and selected_phase != expected_phase:
        failures.append(
            f"selected_phase={selected_phase!r}, expected={expected_phase!r}"
        )

    text = json.dumps(
        {
            "rows": rows,
            "final_answer": result.get("final_answer") or "",
        },
        ensure_ascii=False,
        default=str,
    ).lower()
    terms = [
        str(term).lower() for term in checks.get("text_contains_any") or []
    ]
    if terms and not any(term in text for term in terms):
        failures.append(f"none of the expected text terms appeared: {terms}")

    latency_limit = float(checks.get("max_latency_seconds") or 0)
    latency_pass = not latency_limit or elapsed_seconds <= latency_limit
    if not latency_pass:
        failures.append(
            f"latency={elapsed_seconds:.2f}s exceeds {latency_limit:.2f}s"
        )
    return {
        "passed": not failures,
        "quality_passed": not [
            failure
            for failure in failures
            if not failure.startswith("latency=")
        ],
        "latency_passed": latency_pass,
        "failures": failures,
        "row_count": row_count,
        "columns": columns,
        "selected_phase": selected_phase,
    }


def _values_equal(actual: Any, expected: Any) -> bool:
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            return math.isclose(
                float(actual),
                float(expected),
                rel_tol=1e-9,
                abs_tol=1e-9,
            )
        except (TypeError, ValueError):
            return False
    return str(actual).strip().lower() == str(expected).strip().lower()


def run_cases(
    cases: Sequence[Dict[str, Any]],
    case_root: Path,
    *,
    pipeline_mode: str,
) -> Dict[str, Any]:
    entry = ExtractionEntry(pipeline_mode=pipeline_mode)
    rows: List[Dict[str, Any]] = []
    for index, case in enumerate(cases, start=1):
        case_id = str(case["id"])
        started = time.perf_counter()
        try:
            result = entry.extract(
                question=str(case["question"]),
                datasource_specs=build_datasource_specs(case, case_root),
                required_columns=list(case.get("required_columns") or []),
            )
        except Exception as exc:
            result = {
                "success": False,
                "error": str(exc),
                "query_result_data": None,
                "tool_call_history": [],
                "llm_total_tokens": 0,
                "hybrid_metrics": {},
            }
        elapsed = time.perf_counter() - started
        evaluation = evaluate_result(
            result,
            dict(case.get("checks") or {}),
            elapsed,
        )
        tool_counts = Counter(
            str(item.get("tool") or "")
            for item in result.get("tool_call_history") or []
            if isinstance(item, dict) and item.get("tool")
        )
        row = {
            "index": index,
            "case_id": case_id,
            "category": str(case.get("category") or ""),
            "elapsed_seconds": round(elapsed, 3),
            "success": bool(result.get("success")),
            "passed": bool(evaluation["passed"]),
            "quality_passed": bool(evaluation["quality_passed"]),
            "latency_passed": bool(evaluation["latency_passed"]),
            "failures": list(evaluation["failures"]),
            "row_count": int(evaluation["row_count"]),
            "columns": list(evaluation["columns"]),
            "selected_phase": str(evaluation["selected_phase"]),
            "resolved_tool_policy": str(
                result.get("resolved_tool_policy") or ""
            ),
            "tool_counts": dict(tool_counts),
            "model_turns": int(result.get("sdk_num_turns") or 0),
            "total_tokens": int(result.get("llm_total_tokens") or 0),
            "semantic_risk_level": str(
                result.get("semantic_risk_level") or ""
            ),
            "semantic_risk_score": int(
                result.get("semantic_risk_score") or 0
            ),
            "semantic_risk_signals": list(
                result.get("semantic_risk_signals") or []
            ),
            "error": str(result.get("error") or ""),
            "result": result,
        }
        rows.append(row)
        status = "PASS" if row["passed"] else "FAIL"
        print(
            f"[{index}/{len(cases)}] {case_id}: {status} "
            f"{elapsed:.2f}s phase={row['selected_phase'] or '-'}"
        )
    return build_summary(rows)


def build_summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    times = [float(row.get("elapsed_seconds") or 0) for row in rows]
    tool_counts: Counter[str] = Counter()
    phase_counts: Counter[str] = Counter()
    risk_counts: Counter[str] = Counter()
    for row in rows:
        tool_counts.update(dict(row.get("tool_counts") or {}))
        phase_counts[str(row.get("selected_phase") or "unknown")] += 1
        risk_counts[str(row.get("semantic_risk_level") or "not_applicable")] += 1
    return {
        "summary": {
            "tasks": len(rows),
            "passed": sum(bool(row.get("passed")) for row in rows),
            "quality_passed": sum(
                bool(row.get("quality_passed")) for row in rows
            ),
            "latency_passed": sum(
                bool(row.get("latency_passed")) for row in rows
            ),
            "avg_seconds": (
                round(statistics.fmean(times), 3) if times else 0.0
            ),
            "p50_seconds": round(_percentile(times, 0.5), 3),
            "p90_seconds": round(_percentile(times, 0.9), 3),
            "total_tokens": sum(
                int(row.get("total_tokens") or 0) for row in rows
            ),
            "tool_counts": dict(tool_counts),
            "phase_counts": dict(phase_counts),
            "semantic_risk_counts": dict(risk_counts),
        },
        "cases": list(rows),
    }


def _percentile(values: Sequence[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    index = max(0, math.ceil(percentile * len(ordered)) - 1)
    return ordered[min(index, len(ordered) - 1)]


def write_report(payload: Dict[str, Any], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    summary = payload["summary"]
    lines = [
        "# Extraction Product Regression",
        "",
        "| Metric | Result |",
        "| --- | ---: |",
        f"| Tasks | {summary['tasks']} |",
        f"| Passed | {summary['passed']} |",
        f"| Quality passed | {summary['quality_passed']} |",
        f"| Latency passed | {summary['latency_passed']} |",
        f"| Average | {summary['avg_seconds']:.3f}s |",
        f"| P50 | {summary['p50_seconds']:.3f}s |",
        f"| P90 | {summary['p90_seconds']:.3f}s |",
        f"| Total tokens | {summary['total_tokens']} |",
        f"| High semantic risk | "
        f"{summary['semantic_risk_counts'].get('high', 0)} |",
        "",
        "## Cases",
        "",
        "| Case | Category | Pass | Quality | Latency | Time | Phase | Risk |",
        "| --- | --- | --- | --- | --- | ---: | --- | --- |",
    ]
    for row in payload["cases"]:
        lines.append(
            "| {case_id} | {category} | {passed} | {quality_passed} | "
            "{latency_passed} | {elapsed_seconds:.3f}s | {selected_phase} | "
            "{semantic_risk_level} |".format(
                **row
            )
        )
    lines.extend(
        [
            "",
            "## Tool Usage",
            "",
            "| Tool | Calls |",
            "| --- | ---: |",
        ]
    )
    for tool_name, count in sorted(summary["tool_counts"].items()):
        lines.append(f"| `{tool_name}` | {count} |")
    lines.extend(["", "## Failures", ""])
    for row in payload["cases"]:
        if row["failures"]:
            lines.append(
                f"- `{row['case_id']}`: " + "; ".join(row["failures"])
            )
    (output_dir / "report.md").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_CASE_ROOT / "cases.json",
    )
    parser.add_argument("--case", action="append", dest="case_ids")
    parser.add_argument(
        "--pipeline-mode",
        choices=("hybrid", "claude"),
        default="hybrid",
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--no-prepare", action="store_true")
    parser.add_argument("--fail-on-check", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()

    if args.config:
        runpy.run_path(str(args.config.resolve()))
    manifest_path = args.manifest.resolve()
    case_root = manifest_path.parent
    manifest = load_manifest(manifest_path)
    if not args.no_prepare:
        assets = prepare_generated_assets(case_root)
        print("Prepared assets: " + ", ".join(str(path) for path in assets))
    cases = list(manifest["cases"])
    if args.case_ids:
        selected = set(args.case_ids)
        cases = [
            case for case in cases if str(case.get("id")) in selected
        ]
        missing = selected - {str(case.get("id")) for case in cases}
        if missing:
            raise SystemExit(f"Unknown case ids: {sorted(missing)}")
    errors = validate_case_files(cases, case_root)
    if errors:
        raise SystemExit("\n".join(errors))
    if args.prepare_only or args.validate_only:
        print(f"Validated {len(cases)} extraction regression cases.")
        return

    payload = run_cases(
        cases,
        case_root,
        pipeline_mode=args.pipeline_mode,
    )
    output_dir = args.output_dir or (
        Path("tableflow_runs")
        / "extraction_regression"
        / datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    write_report(payload, output_dir)
    print(json.dumps(payload["summary"], ensure_ascii=False, indent=2))
    print(f"Saved: {output_dir}")
    if args.fail_on_check and payload["summary"]["passed"] < len(cases):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
