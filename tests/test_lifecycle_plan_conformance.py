from __future__ import annotations

from pathlib import Path

from processing_sdk_cc.internal.runtime.code_hygiene import review_generated_script
from processing_sdk_cc.internal.runtime.orchestrator import _compact_repair_context_for_prompt
from processing_sdk_cc.internal.runtime.plan_guard import review_plan_conformance
from processing_sdk_cc.internal.runtime.standalone_runner import _public_feedback_from_reports


def _review(
    tmp_path: Path,
    script: str,
    *,
    nodes: list[dict] | None = None,
    operation_plan: list[dict] | None = None,
    optimizer_plan: dict | None = None,
) -> dict:
    path = tmp_path / "solution.py"
    path.write_text(script, encoding="utf-8")
    return review_plan_conformance(
        script_path=path,
        operation_plan=operation_plan or [],
        tabular_ir={"nodes": nodes or []},
        optimizer_plan=optimizer_plan or {"logical_plan": []},
    )


def _issue_codes(report: dict) -> set[str]:
    return {str(item.get("code")) for item in report.get("issues") or []}


def _advisory_codes(report: dict) -> set[str]:
    return {str(item.get("code")) for item in report.get("advisories") or []}


def test_plan_guard_rejects_same_source_horizontal_concat_overlap(tmp_path: Path) -> None:
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "base = df.drop(columns=['right'])\n"
        "added = df[['left', 'right']]\n"
        "out = pd.concat([base, added], axis=1)\n"
        "out.to_csv('gt.csv', index=False)\n",
    )
    assert report["valid"] is False
    issue = next(item for item in report["issues"] if item["code"] == "horizontal_concat_duplicate_column_lifecycle")
    assert issue["repair_scope"] == "concat_column_lifecycle"
    assert issue["sites"][0]["overlaps"][0]["overlapping_columns"] == ["left"]


def test_plan_guard_accepts_statically_disjoint_horizontal_concat(tmp_path: Path) -> None:
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "base = df.drop(columns=['left', 'right'])\n"
        "added = df[['left', 'right']]\n"
        "out = pd.concat([base, added], axis='columns')\n"
        "out.to_csv('gt.csv', index=False)\n",
    )
    assert "horizontal_concat_duplicate_column_lifecycle" not in _issue_codes(report)


def test_plan_guard_does_not_treat_independent_concat_inputs_as_one_source(tmp_path: Path) -> None:
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "out = pd.concat([left, right], axis=1)\n"
        "out.to_csv('gt.csv', index=False)\n",
    )
    assert "horizontal_concat_duplicate_column_lifecycle" not in _issue_codes(report)


def test_plan_guard_rejects_unpadded_split_expand_access(tmp_path: Path) -> None:
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "parts = df['label'].str.split('-', n=1, expand=True)\n"
        "df['left'] = parts[0]\n"
        "df['right'] = parts[1]\n"
        "df.to_csv('gt.csv', index=False)\n",
    )
    assert "split_expand_width_not_guarded" in _issue_codes(report)


def test_plan_guard_accepts_padded_split_expand_access(tmp_path: Path) -> None:
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "parts = df['label'].str.split('-', n=1, expand=True)\n"
        "parts = parts.reindex(columns=range(2)).astype('string')\n"
        "df['left'] = parts[0]\n"
        "df['right'] = parts.iloc[:, 1]\n"
        "df.to_csv('gt.csv', index=False)\n",
    )
    assert "split_expand_width_not_guarded" not in _issue_codes(report)


def test_plan_guard_rejects_pivot_row_dimension_lost_on_csv_write(tmp_path: Path) -> None:
    nodes = [
        {
            "node_id": "rule_1",
            "primary_operation": "pivot",
            "operations": ["pivot"],
            "source_text": "Pivot with entity as row index and period as column index using mean of value.",
        }
    ]
    operation_plan = [
        {
            "step": 1,
            "node_id": "rule_1",
            "operation": "pivot",
            "row_grain_after": "one row per entity",
            "output_projection": ["entity", "dynamic period columns"],
            "ordering_after": "pivot order",
            "dtype_policy": "preserve mean precision",
        }
    ]
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "wide = df.pivot_table(index='entity', columns='period', values='value', aggfunc='mean')\n"
        "wide.to_csv('gt.csv', index=False)\n",
        nodes=nodes,
        operation_plan=operation_plan,
    )
    assert "pivot_row_dimension_dropped_from_projection" in _issue_codes(report)


def test_plan_guard_accepts_materialized_public_pivot_row_dimension(tmp_path: Path) -> None:
    nodes = [
        {
            "node_id": "rule_1",
            "primary_operation": "pivot",
            "operations": ["pivot"],
            "source_text": "Pivot with entity as row index and period as column index using mean of value.",
        }
    ]
    operation_plan = [
        {
            "step": 1,
            "node_id": "rule_1",
            "operation": "pivot",
            "row_grain_after": "one row per entity",
            "output_projection": ["entity", "dynamic period columns"],
            "ordering_after": "pivot order",
            "dtype_policy": "preserve mean precision",
        }
    ]
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "wide = df.pivot_table(index='entity', columns='period', values='value', aggfunc='mean').reset_index()\n"
        "wide.to_csv('gt.csv', index=False)\n",
        nodes=nodes,
        operation_plan=operation_plan,
    )
    assert "pivot_row_dimension_dropped_from_projection" not in _issue_codes(report)


def test_plan_guard_requires_stable_later_sort_when_public_plan_preserves_ties(tmp_path: Path) -> None:
    nodes = [
        {
            "node_id": "rule_2",
            "primary_operation": "sort",
            "operations": ["sort"],
            "source_text": "Sort by priority and timestamp while preserving prior order for equal keys.",
            "parameters": {
                "sort": {
                    "columns_in_public_order": ["priority", "timestamp"],
                    "stable_ties_required": True,
                }
            },
        }
    ]
    operation_plan = [
        {
            "step": 1,
            "node_id": "rule_2",
            "operation": "sort",
            "ordering_after": "priority, timestamp; stable ties",
        }
    ]
    bad = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "out = df.sort_values(by=['priority', 'timestamp'])\n"
        "out.to_csv('gt.csv', index=False)\n",
        nodes=nodes,
        operation_plan=operation_plan,
    )
    assert "prior_sort_preservation_uses_unstable_sort" not in _issue_codes(bad)
    assert "prior_sort_preservation_uses_unstable_sort" in _advisory_codes(bad)

    good_path = tmp_path / "good"
    good_path.mkdir()
    good = _review(
        good_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "out = df.sort_values(by=['priority', 'timestamp'], kind='mergesort')\n"
        "out.to_csv('gt.csv', index=False)\n",
        nodes=nodes,
        operation_plan=operation_plan,
    )
    assert "prior_sort_preservation_uses_unstable_sort" not in _issue_codes(good)
    assert "prior_sort_preservation_uses_unstable_sort" not in _advisory_codes(good)


def test_plan_guard_rejects_unrequested_integer_cast_around_median(tmp_path: Path) -> None:
    nodes = [
        {
            "node_id": "rule_1",
            "primary_operation": "transform",
            "operations": ["transform"],
            "source_text": "Replace anomalous values with the median of values in the normal range.",
        }
    ]
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "replacement = int(df.loc[df['metric'].between(0, 100), 'metric'].median())\n"
        "df.loc[~df['metric'].between(0, 100), 'metric'] = replacement\n"
        "df.to_csv('gt.csv', index=False)\n",
        nodes=nodes,
        operation_plan=[{"step": 1, "node_id": "rule_1", "operation": "transform"}],
    )
    issue = next(item for item in report["issues"] if item["code"] == "unrequested_statistic_integer_narrowing")
    assert issue["sites"] == [{"line": 3, "cast": "int", "statistic": "median"}]
    assert issue["repair_scope"] == "numeric_dtype_preservation"


def test_statistic_cast_guard_allows_public_integer_request_and_ordinary_index_cast(tmp_path: Path) -> None:
    nodes = [
        {
            "node_id": "rule_1",
            "primary_operation": "aggregate",
            "operations": ["aggregate"],
            "source_text": "Calculate the median and round it to the nearest whole number.",
        }
    ]
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "row_position = int(df.index[0])\n"
        "median_value = int(df['metric'].median())\n"
        "pd.DataFrame({'median': [median_value]}).to_csv('gt.csv', index=False)\n",
        nodes=nodes,
        operation_plan=[
            {
                "step": 1,
                "node_id": "rule_1",
                "operation": "aggregate",
                "row_grain_after": "one row",
                "output_projection": ["median"],
                "ordering_after": "not applicable",
                "dtype_policy": "median rounded to nearest whole number",
            }
        ],
    )
    assert "unrequested_statistic_integer_narrowing" not in _issue_codes(report)


def test_code_hygiene_reports_unrequested_statistic_narrowing_without_patch(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "median_value = df['metric'].median()\n"
        "median_value = int(median_value)\n"
        "df['metric'] = median_value\n"
        "df.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_generated_script(
        script,
        task_objective="Replace flagged values with the median of unflagged values.",
    )
    issue = next(item for item in report.issues if item.code == "unrequested_statistic_integer_narrowing")
    assert issue.severity == "error"
    assert issue.patch_applied is False
    assert report.valid is False
    assert report.patched is False


def test_operation_plan_lifecycle_gaps_are_public_advisories(tmp_path: Path) -> None:
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "out = df.sort_values(by='rank', kind='stable')\n"
        "out.to_csv('gt.csv', index=False)\n",
        operation_plan=[{"step": 1, "node_id": "rule_1", "operation": "sort"}],
    )
    advisory = next(item for item in report["advisories"] if item["code"] == "model_plan_missing_lifecycle_contract")
    assert advisory["sites"][0]["missing_fields"] == ["ordering_after"]


def test_operation_plan_rejects_aggregate_projection_that_drops_public_schema(tmp_path: Path) -> None:
    report = _review(
        tmp_path,
        "import pandas as pd\n"
        "df = pd.read_csv('input1.csv')\n"
        "out = df.groupby('segment', as_index=False).agg(total=('value', 'sum'))\n"
        "out.to_csv('gt.csv', index=False)\n",
        nodes=[
            {
                "node_id": "rule_1",
                "primary_operation": "aggregate",
                "operations": ["aggregate"],
                "source_text": "Group by segment and calculate total and average values.",
            }
        ],
        operation_plan=[
            {
                "step": 1,
                "node_id": "rule_1",
                "operation": "aggregate",
                "row_grain_after": "one row per segment",
                "output_projection": ["segment", "total"],
                "ordering_after": "invalidated",
                "dtype_policy": "preserve aggregate precision",
            }
        ],
        optimizer_plan={
            "logical_plan": [
                {
                    "node_id": "rule_1",
                    "logical_operator": "aggregate",
                    "schema_contract": {
                        "ordered_schema_after": ["segment", "total", "average"],
                    },
                }
            ]
        },
    )
    issue = next(
        item
        for item in report["issues"]
        if item["code"] == "operation_plan_output_projection_violates_public_schema"
    )
    assert issue["sites"][0]["missing_columns"] == ["average"]
    assert issue["repair_scope"] == "aggregate_pivot_output_projection"


def test_compact_repair_context_keeps_public_scope_and_recommendation() -> None:
    compact = _compact_repair_context_for_prompt(
        {
            "public_feedback": {
                "failure_codes": [
                    {
                        "source": "code_hygiene",
                        "code": "unrequested_statistic_integer_narrowing",
                        "message": "fractional statistic was narrowed",
                        "repair_scope": "numeric_dtype_preservation",
                        "recommendation": "remove only the integer cast",
                        "evidence": "line=17; statistic=median",
                    }
                ]
            }
        }
    )
    failure = compact["failure_codes"][0]
    assert failure["repair_scope"] == "numeric_dtype_preservation"
    assert failure["recommendation"] == "remove only the integer cast"
    assert failure["evidence"] == "line=17; statistic=median"


def test_hygiene_failure_is_mapped_to_bounded_public_repair_scope() -> None:
    feedback = _public_feedback_from_reports(
        hygiene_report={
            "issues": [
                {
                    "code": "split_expand_second_column_without_padding",
                    "severity": "error",
                    "message": "split width is not guarded",
                    "recommendation": "reindex before positional access",
                    "evidence": "frame=parts; required_width=2",
                }
            ]
        },
        finalizer_reports=[],
    )
    failure = feedback["failure_codes"][0]
    assert failure["repair_scope"] == "split_width_alignment"
    assert failure["recommendation"] == "reindex before positional access"
    assert failure["evidence"] == "frame=parts; required_width=2"
