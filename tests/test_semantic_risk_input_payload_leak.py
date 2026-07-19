from __future__ import annotations

from pathlib import Path

import pandas as pd

from processing_sdk_cc.internal.hygiene.code import review_generated_script
from processing_sdk_cc.internal.runtime.models import SDKProcessingPayload
from processing_sdk_cc.internal.runtime.semantic_risk import review_semantic_risk


def _workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    workspace.mkdir(parents=True)
    attempt.mkdir(parents=True)
    output.mkdir(parents=True)
    (workspace / "input1.csv").write_text("name,rank,year,gender\nA,1,2020,male\n", encoding="utf-8")
    (workspace / "input2.csv").write_text("name,rank,year,company.type\nA,1,2020,new\n", encoding="utf-8")
    (workspace / "input3.csv").write_text("name,rank,year,company.relationship,company.sector\nA,1,2020,Founder,Tech\n", encoding="utf-8")
    script = attempt / "solution.py"
    return workspace, attempt, output


def test_hygiene_collapses_groupby_transform_count_to_group_grain(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "r8 = pd.DataFrame({'type1':['a','a','b'], 'price_category':['low','low','high'], 'avg_price':[1,1,5]})",
                "r8['group_count'] = r8.groupby(['type1', 'price_category'])['type1'].transform('count')",
                "r9 = r8.copy()",
                "r10 = r9.sort_values(by=['avg_price'], ascending=[False]).head(50)",
                "r10.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )

    report = review_generated_script(
        script,
        task_objective=(
            "Rule 9: group by type1 and price_category, calculate the count of records for each group, "
            "with column name group_count. Rule 10: sort by avg_price descending, retain the top 50 rows."
        ),
    )

    issue = next(issue for issue in report.issues if issue.code == "groupby_transform_count_keeps_detail_rows")
    assert issue.patch_applied is True
    patched = Path(report.patched_script_path or "").read_text(encoding="utf-8")
    assert "drop_duplicates(_sdk_group_count_keys)" in patched
    assert "_sdk_group_count_keys + [c for c in r8.columns if c not in _sdk_group_count_keys]" in patched


def test_hygiene_keeps_transform_count_for_feature_column_tasks(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "r8 = pd.DataFrame({'state':['CA','CA','MA'], 'id':[1,2,3]})",
                "r8['group_count'] = r8.groupby(['state'])['id'].transform('count')",
                "r8.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )

    report = review_generated_script(
        script,
        task_objective=(
            "Based on the state field, calculate the number of schools in each state and add a feature column "
            "named group_count."
        ),
    )

    assert "groupby_transform_count_keeps_detail_rows" not in {issue.code for issue in report.issues}
    assert report.patched is False


def test_semantic_risk_blocks_unreferenced_input_payload_leak(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df2 = pd.read_csv('input2.csv')",
                "df3 = pd.read_csv('input3.csv')",
                "out = df1.merge(df2, on=['name','rank','year']).merge(df3, on=['name','rank','year'])",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame(
        {
            "name": ["A"],
            "rank": [1],
            "year": [2020],
            "gender": ["M"],
            "company.type": ["New Company"],
            "company.relationship": ["Founder"],
            "company.sector": ["Tech"],
        }
    ).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Input files: 3 .csv files.\n"
            "Rule 1: Standardize the gender field in input1.\n"
            "Rule 2: Standardize the company type field in input2.\n"
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "unreferenced_input_payload_columns_leaked" in codes


def test_semantic_risk_all_inputs_instruction_does_not_block_payload_columns(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df2 = pd.read_csv('input2.csv')",
                "df3 = pd.read_csv('input3.csv')",
                "out = df1.merge(df2, on=['name','rank','year']).merge(df3, on=['name','rank','year'])",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame(
        {
            "name": ["A"],
            "rank": [1],
            "year": [2020],
            "gender": ["M"],
            "company.type": ["New Company"],
            "company.relationship": ["Founder"],
            "company.sector": ["Tech"],
        }
    ).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Input files: 3 .csv files.\n"
            "Rule 1: Merge all input tables by name, rank, and year and keep all public payload columns.\n"
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "unreferenced_input_payload_columns_leaked" not in codes


def test_semantic_risk_blocks_high_confidence_public_hygiene_failure(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"District": ["A"], "price": [100000]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Correct price values below 50000 to the District median price.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={
            "failure_codes": [
                {
                    "code": "outlier_replacement_stat_includes_anomalies",
                    "source": "code_hygiene",
                    "message": "Outlier statistic includes anomalous values.",
                    "issue": {
                        "severity": "error",
                        "evidence": "groupby('District')['price'].median()",
                    },
                }
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_semantic_outlier_replacement_stat_includes_anomalies" in codes


def test_semantic_risk_allows_patched_high_confidence_public_hygiene_failure(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"District": ["A"], "price": [100000]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Correct price values below 50000 to the District median price.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={
            "failure_codes": [
                {
                    "code": "outlier_replacement_stat_includes_anomalies",
                    "source": "code_hygiene",
                    "message": "Outlier statistic includes anomalous values.",
                    "issue": {
                        "severity": "error",
                        "patch_applied": True,
                        "evidence": "groupby('District')['price'].median()",
                    },
                }
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_semantic_outlier_replacement_stat_includes_anomalies" not in codes


def test_semantic_risk_blocks_unrequested_acquired_spelling_public_hygiene_warning(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "df['company.type'] = df['company.type'].apply(lambda value: 'Acquired' if value in ['aquired', 'acquired'] else value)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"company.type": ["Acquired"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Convert company.type value aquired to Acquired.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={
            "failure_codes": [
                {
                    "code": "unrequested_acquired_spelling_normalization",
                    "source": "code_hygiene",
                    "message": "Unrequested acquired spelling normalization.",
                    "issue": {
                        "severity": "warning",
                        "patch_applied": False,
                    },
                }
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_semantic_unrequested_acquired_spelling_normalization" in codes


def test_semantic_risk_allows_patched_unrequested_acquired_warning(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("df['company.type'] = df['company.type'].replace({'aquired': 'Acquired'})\n", encoding="utf-8")
    pd.DataFrame({"company.type": ["Acquired"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Convert company.type value aquired to Acquired.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={
            "failure_codes": [
                {
                    "code": "unrequested_acquired_spelling_normalization",
                    "source": "code_hygiene",
                    "message": "Unrequested acquired spelling normalization.",
                    "issue": {
                        "severity": "warning",
                        "patch_applied": True,
                    },
                }
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_semantic_unrequested_acquired_spelling_normalization" not in codes


def test_semantic_risk_does_not_use_spelling_specific_runtime_rule_without_public_feedback(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "df['company.type'] = df['company.type'].apply(lambda value: 'Acquired' if value in ['aquired', 'acquired'] else value)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"company.type": ["Acquired"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Convert company.type value aquired to Acquired.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "unrequested_acquired_spelling_normalization" not in codes


def test_semantic_risk_blocks_public_single_key_merge_with_extra_script_key(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "rule8 = pd.DataFrame({'country_code':['ET'], 'processing_type':['Honey'], 'value':[1]})",
                "rule5 = pd.DataFrame({'country_code':['ET'], 'processing_type':['Natural'], 'avg':[2]})",
                "out = rule8.merge(rule5, on=['country_code', 'processing_type'], how='inner')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"country_code": ["ET"], "processing_type": ["Natural"], "avg": [2]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 9: Merge the result of Rule 5 with the result of Rule 8, joining on the country_code field, "
            "keeping all columns from the Rule 8 result and adding avg fields from the Rule 5 result."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_single_key_merge_uses_extra_keys" in codes


def test_semantic_risk_allows_public_single_key_merge_without_extra_key(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "rule8 = pd.DataFrame({'country_code':['ET'], 'processing_type':['Honey']})",
                "rule5 = pd.DataFrame({'country_code':['ET'], 'avg':[2]})",
                "out = rule8.merge(rule5, on='country_code', how='inner')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"country_code": ["ET"], "processing_type": ["Honey"], "avg": [2]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge two tables, joining on the country_code field.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_single_key_merge_uses_extra_keys" not in codes


def test_semantic_risk_blocks_inner_merge_row_loss_under_left_retention_language(tmp_path: Path) -> None:
    workspace, attempt, output = _workspace(tmp_path)
    (workspace / "input1.csv").write_text("id,value\n1,a\n2,b\n3,c\n", encoding="utf-8")
    (workspace / "input2.csv").write_text("id,payload\n1,x\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df2 = pd.read_csv('input2.csv')",
                "out = df1.merge(df2, on='id', how='inner')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1], "value": ["a"], "payload": ["x"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge input1 and input2, retaining all rows from input1 and adding columns from input2.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "inner_merge_loses_left_rows_under_left_retention_language" in codes


def test_semantic_risk_does_not_treat_all_columns_as_all_rows(tmp_path: Path) -> None:
    workspace, attempt, output = _workspace(tmp_path)
    (workspace / "input1.csv").write_text("id,value\n1,a\n2,b\n3,c\n", encoding="utf-8")
    (workspace / "input2.csv").write_text("id,payload\n1,x\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df2 = pd.read_csv('input2.csv')",
                "out = df1.merge(df2, on='id', how='inner')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1], "value": ["a"], "payload": ["x"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Based on id, match rows in input1 and input2, merge them into one table, "
            "retaining all columns from input1 and all columns from input2 except the key columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "inner_merge_loses_left_rows_under_left_retention_language" not in codes


def test_semantic_risk_leaves_sequential_sort_lifecycle_to_hygiene(tmp_path: Path) -> None:
    workspace, attempt, output = _workspace(tmp_path)
    (workspace / "input1.csv").write_text("Neighborhood,Year.Built\nA,2000\nB,1990\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df = pd.read_csv('input1.csv')",
                "out = df.sort_values(by=['neighborhood_priority', 'Year.Built'], ascending=[True, False])",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"Neighborhood": ["A"], "Year.Built": [2000]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 9: Sort by Neighborhood according to the priority table. "
            "Rule 10: On the basis of the result of rule 9, sort by the Year.Built field in descending order "
            "(keeping the sorting of rule 9 as the secondary sorting condition)."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "secondary_sort_condition_primary_key_reversed" not in codes


def test_hygiene_does_not_use_neighborhood_year_specific_sort_patch(tmp_path: Path) -> None:
    task = (
        "Rule 9: Sort by Neighborhood according to the neighborhood_priority field. "
        "Rule 10: On the basis of the result of rule 9, sort by the Year.Built field in descending order "
        "(keeping the sorting of rule 9 as the secondary sorting condition)."
    )
    script = tmp_path / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df = df.sort_values(by=['Year.Built', 'neighborhood_priority'], ascending=[False, True]).reset_index(drop=True)",
            ]
        ),
        encoding="utf-8",
    )
    source = script.read_text(encoding="utf-8")
    report = review_generated_script(script, task_objective=task, patched_script_path=tmp_path / "solution.hygiene.py")
    codes = {issue.code for issue in report.issues}

    assert "priority_preserving_sequential_sort_reversed" not in codes
    assert script.read_text(encoding="utf-8") == source


def test_hygiene_does_not_use_collapsed_neighborhood_year_specific_sort_patch(tmp_path: Path) -> None:
    task = (
        "Rule 9: Sort by Neighborhood according to the neighborhood_priority field. "
        "Rule 10: On the basis of the result of rule 9, sort by the Year.Built field in descending order "
        "(keeping the sorting of rule 9 as the secondary sorting condition)."
    )
    script = tmp_path / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df = df.sort_values(by=['neighborhood_priority', 'Year.Built'], ascending=[True, False]).reset_index(drop=True)",
            ]
        ),
        encoding="utf-8",
    )
    source = script.read_text(encoding="utf-8")
    report = review_generated_script(script, task_objective=task, patched_script_path=tmp_path / "solution.hygiene.py")
    codes = {issue.code for issue in report.issues}

    assert "priority_preserving_sequential_sort_collapsed" not in codes
    assert script.read_text(encoding="utf-8") == source


def test_hygiene_patches_nonpositive_anomaly_mean_with_loc_mask(tmp_path: Path) -> None:
    task = (
        "Detect abnormal values (values less than or equal to 0) in the price field, "
        "and correct them to the average value of this field rounded down."
    )
    script = tmp_path / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import math",
                "mean_price = df['price'].mean()",
                "floor_mean_price = int(math.floor(mean_price))",
                "df.loc[df['price'] <= 0, 'price'] = floor_mean_price",
            ]
        ),
        encoding="utf-8",
    )

    report = review_generated_script(script, task_objective=task, patched_script_path=tmp_path / "solution.hygiene.py")
    patched = (tmp_path / "solution.hygiene.py").read_text(encoding="utf-8")
    codes = {issue.code for issue in report.issues}

    assert "nonpositive_anomaly_mean_includes_anomalies" in codes
    assert "df.loc[df['price'] > 0, 'price'].mean()" in patched


def test_hygiene_patches_literal_mapping_helper_default_to_original_value(tmp_path: Path) -> None:
    task = (
        "Standardize the company type field, converting all values containing 'new' to 'New Company', "
        "'aquired' to 'Acquired', and 'privatization' to 'Privatization'."
    )
    script = tmp_path / "solution.py"
    script.write_text(
        "\n".join(
            [
                "def standardize_company_type(val):",
                "    val_str = str(val).strip()",
                "    if 'new' in val_str.lower():",
                "        return 'New Company'",
                "    if val_str.lower() == 'aquired':",
                "        return 'Acquired'",
                "    return val_str",
            ]
        ),
        encoding="utf-8",
    )

    report = review_generated_script(script, task_objective=task, patched_script_path=tmp_path / "solution.hygiene.py")
    patched = (tmp_path / "solution.hygiene.py").read_text(encoding="utf-8")
    codes = {issue.code for issue in report.issues}

    assert "literal_mapping_helper_strips_unmatched_values" in codes
    assert "return val" in patched


def test_semantic_risk_does_not_flag_first_occurrence_comment_in_range_lookup(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import numpy as np",
                "import pandas as pd",
                "left = pd.DataFrame({'id':[10, 20]})",
                "right = pd.DataFrame({'id':[12, 21], 'score':[0.4, 0.8]})",
                "left['score'] = np.nan",
                "right_ids = right['id'].values",
                "right_scores = right['score'].values",
                "for idx in left.index:",
                "    diffs = np.abs(right_ids - left.at[idx, 'id'])",
                "    mask = diffs <= 5",
                "    if mask.any():",
                "        candidates = np.where(mask)[0]",
                "        # ties broken by first occurrence in the right table",
                "        best_idx = candidates[np.argmin(diffs[candidates])]",
                "        left.at[idx, 'score'] = right_scores[best_idx]",
                "left.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [10, 20], "score": [0.4, 0.8]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Perform entity matching between modern_dishes and input6 using the id column, "
            "allowing id values to differ within 5 range, retaining all columns and popularity_score. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "occurrence_paired_join_without_public_evidence" not in codes


def test_semantic_risk_still_blocks_cumcount_occurrence_pairing(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "left = pd.DataFrame({'id':[1, 1], 'value':['a', 'b']})",
                "right = pd.DataFrame({'id':[1, 1], 'payload':['x', 'y']})",
                "left['__tmp_occ'] = left.groupby('id').cumcount()",
                "right['__tmp_occ'] = right.groupby('id').cumcount()",
                "out = left.merge(right, on=['id', '__tmp_occ'], how='left')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1, 1], "value": ["a", "b"], "payload": ["x", "y"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Merge the two input tables by key columns, retaining all columns from the first table "
            "and matched records from the second table. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "occurrence_paired_join_without_public_evidence" in codes


def test_semantic_risk_ignores_occurrence_text_in_repair_comments(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "left = pd.DataFrame({'id':[1], 'value':['a']})",
                "right = pd.DataFrame({'id':[1], 'payload':['x']})",
                "# Removed validate='1:1' occurrence pairing constraint during repair",
                "out = left.merge(right, on='id', how='left')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1], "value": ["a"], "payload": ["x"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Merge the two input tables by key columns, retaining all columns from the first table "
            "and matched records from the second table. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "occurrence_paired_join_without_public_evidence" not in codes


def test_semantic_risk_allows_lookup_fill_drop_duplicates_not_used_as_merge(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "left = pd.DataFrame({'id':[1, 2], 'lowest_price':[None, 10.0]})",
                "prices = pd.DataFrame({'id':[1, 1], 'min_price':[3.0, 4.0]})",
                "lookup = prices.drop_duplicates(subset='id').set_index('id')['min_price']",
                "left['lowest_price'] = left['lowest_price'].fillna(left['id'].map(lookup))",
                "left.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1, 2], "lowest_price": [3.0, 10.0]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Merge and match records by key columns in earlier rules. Fill missing values in lowest_price: "
            "if a corresponding id record exists in the lookup table, fill lowest_price with min_price. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "semijoin_or_deduped_merge_without_public_evidence" not in codes


def test_semantic_risk_allows_deduped_right_lookup_left_merge_fill(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "base = pd.DataFrame({'id':[1, 2], 'lowest_price':[None, 10.0], 'highest_price':[None, 12.0]})",
                "lookup_src = pd.DataFrame({'id':[1, 1], 'min_price':[3.0, 3.0], 'max_price':[5.0, 5.0]})",
                "price_lookup = lookup_src[['id', 'min_price', 'max_price']].drop_duplicates(subset='id')",
                "out = pd.merge(base, price_lookup, on='id', how='left')",
                "mask = out['lowest_price'].isna() & out['min_price'].notna()",
                "out.loc[mask, 'lowest_price'] = out.loc[mask, 'min_price']",
                "mask = out['highest_price'].isna() & out['max_price'].notna()",
                "out.loc[mask, 'highest_price'] = out.loc[mask, 'max_price']",
                "out = out[['id', 'lowest_price', 'highest_price']]",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1, 2], "lowest_price": [3.0, 10.0], "highest_price": [5.0, 12.0]}).to_csv(
        output / "gt.csv", index=False
    )

    report = review_semantic_risk(
        task_objective=(
            "Merge and match records by key columns. Fill missing lowest_price and highest_price: "
            "if a corresponding id record exists in the lookup input table, fill the missing values "
            "with min_price and max_price. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "semijoin_or_deduped_merge_without_public_evidence" not in codes


def test_semantic_risk_allows_two_part_split_with_public_profile_evidence(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    raw = tmp_path / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    source = raw / "input2.csv"
    pd.DataFrame({"id": [1, 2], "price_range": ["3.5-5.5", "10.0-12.0"]}).to_csv(source, index=False)
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                f"input2 = pd.read_csv({str(source)!r})",
                "price_split = input2['price_range'].str.split('-', n=1, expand=True)",
                "input2['min_price'] = price_split[0].astype(float)",
                "input2['max_price'] = price_split[1].astype(float)",
                "input2[['id', 'min_price', 'max_price']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1, 2], "min_price": [3.5, 10.0], "max_price": [5.5, 12.0]}).to_csv(
        output / "gt.csv", index=False
    )

    report = review_semantic_risk(
        task_objective="Split the price_range column by the delimiter '-' into min_price and max_price columns.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
        data_profiling={
            "inputs": [
                {
                    "path": str(source),
                    "columns": ["id", "price_range"],
                }
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "two_part_split_without_padding" not in codes


def test_semantic_risk_still_blocks_two_part_split_without_public_profile_evidence(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    raw = tmp_path / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    source = raw / "input2.csv"
    pd.DataFrame({"id": [1, 2], "price_range": ["3.5-5.5", "10.0"]}).to_csv(source, index=False)
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                f"input2 = pd.read_csv({str(source)!r})",
                "price_split = input2['price_range'].str.split('-', n=1, expand=True)",
                "input2['min_price'] = price_split[0].astype(float)",
                "input2['max_price'] = price_split[1].astype(float)",
                "input2[['id', 'min_price', 'max_price']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1, 2], "min_price": [3.5, 10.0], "max_price": [5.5, None]}).to_csv(
        output / "gt.csv", index=False
    )

    report = review_semantic_risk(
        task_objective="Split the price_range column by the delimiter '-' into min_price and max_price columns.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
        data_profiling={
            "inputs": [
                {
                    "path": str(source),
                    "columns": ["id", "price_range"],
                }
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "two_part_split_without_padding" in codes


def test_semantic_risk_blocks_identifier_numeric_cast_before_public_sort(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df = pd.DataFrame({'flight':['AA-3-JFK-LAX', 'AA-1007-MIA-PHX'], 'tuple_id':[25, 28]})",
                "split_cols = df['flight'].str.split('-', expand=True)",
                "split_cols = split_cols.reindex(columns=range(4)).astype('string')",
                "df['airline'] = split_cols[0]",
                "df['flight_number'] = split_cols[1].astype(int)",
                "df['origin'] = split_cols[2]",
                "df['destination'] = split_cols[3]",
                "df.sort_values(by=['airline', 'flight_number'], inplace=True)",
                "df[['tuple_id','airline','flight_number','origin','destination']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame(
        {
            "tuple_id": [25, 28],
            "airline": ["AA", "AA"],
            "flight_number": [3, 1007],
            "origin": ["JFK", "MIA"],
            "destination": ["LAX", "PHX"],
        }
    ).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Split the flight column by '-' delimiter into airline, flight_number, origin, destination. "
            "Sort the result by airline ascending, then flight_number ascending."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "identifier_sort_cast_to_numeric_without_public_evidence" in codes


def test_semantic_risk_allows_identifier_numeric_cast_when_public_task_requests_integer(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df = pd.DataFrame({'flight':['AA-3-JFK-LAX', 'AA-1007-MIA-PHX'], 'tuple_id':[25, 28]})",
                "split_cols = df['flight'].str.split('-', expand=True)",
                "df['airline'] = split_cols[0]",
                "df['flight_number'] = split_cols[1].astype(int)",
                "df.sort_values(by=['airline', 'flight_number'], inplace=True)",
                "df[['tuple_id','airline','flight_number']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"tuple_id": [25, 28], "airline": ["AA", "AA"], "flight_number": [3, 1007]}).to_csv(
        output / "gt.csv", index=False
    )

    report = review_semantic_risk(
        task_objective=(
            "Split the flight column by '-' delimiter into airline and flight_number with integer data type. "
            "Sort the result by airline ascending, then flight_number ascending."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "identifier_sort_cast_to_numeric_without_public_evidence" not in codes


def test_semantic_risk_blocks_explicit_public_output_column_order_mismatch(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"b": [1], "a": [2], "c": [3]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Output file: gt.csv (with header), column order: a, b, c.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_output_column_order_mismatch" in codes


def test_semantic_risk_allows_explicit_public_output_column_order_match(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"a": [1], "b": [2], "c": [3]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Output file: gt.csv (with header), column order: a, b, c.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_output_column_order_mismatch" not in codes


def test_semantic_risk_trims_closing_parenthesis_from_public_column_order(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"group": ["A"], "avg_value": [1.0]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Output file: gt.csv (with header, column order: group, avg_value).",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_output_column_order_mismatch" not in codes


def test_semantic_risk_uses_last_explicit_output_column_declaration(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"group": ["A"], "total": [2]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 4: Intermediate column order: group, count, total.\n"
            "Rule 10: Final column name format: group, total. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    assert "public_output_column_order_mismatch" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_parses_output_all_columns_in_order_and_trims_sort_clause(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"league": ["A"], "hits_avg": [2.0]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Output all columns in the order: league, hits_avg, sorted by league ascending. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    assert "public_output_column_order_mismatch" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_keep_only_columns_missing_average_modifier(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"state": ["CA"], "longitude": [-121.0], "latitude": [37.0]}).to_csv(
        output / "gt.csv", index=False
    )

    report = review_semantic_risk(
        task_objective=(
            "Aggregate by state, calculate the average latitude and average longitude for each state, "
            "keeping only the state, average latitude, and average longitude columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_keep_only_columns_mismatch" in codes


def test_semantic_risk_allows_keep_only_columns_with_avg_synonym(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"state": ["CA"], "avg_latitude": [37.0], "avg_longitude": [-121.0]}).to_csv(
        output / "gt.csv", index=False
    )

    report = review_semantic_risk(
        task_objective=(
            "Aggregate by state, calculate the average latitude and average longitude for each state, "
            "keeping only the state, average latitude, and average longitude columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_keep_only_columns_mismatch" not in codes


def test_semantic_risk_does_not_treat_keep_only_records_where_as_columns(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"year": [2024], "value": [1]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Filter the merged table, keeping only records where frontal equals 1 "
            "and deploy is greater than 0. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_keep_only_columns_mismatch" not in codes


def test_semantic_risk_still_blocks_drop_duplicates_near_merge(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "left = pd.DataFrame({'id':[1, 1], 'value':['a', 'b']})",
                "right = pd.DataFrame({'id':[1, 1], 'payload':['x', 'y']})",
                "right = right.drop_duplicates(subset='id')",
                "out = left.merge(right, on='id', how='left')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1, 1], "value": ["a", "b"], "payload": ["x", "x"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Merge the two tables by key columns, retaining all columns and matched records. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "semijoin_or_deduped_merge_without_public_evidence" in codes


def test_semantic_risk_allows_public_dedup_subset_elsewhere_in_merge_task(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "combined = pd.concat([input5, input6, input7], ignore_index=True)",
                "combined = combined.drop_duplicates(subset=['rownames'], keep='first')",
                "out = left.merge(combined, on=['loc', 'rep'], how='inner')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"loc": ["A"], "rep": ["R1"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Merge the current result with the combined table by loc and rep, retaining all columns. "
            "Before that merge, remove duplicate rows in the rownames column, keeping the first occurrence."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "semijoin_or_deduped_merge_without_public_evidence" not in codes


def test_semantic_risk_blocks_pivot_dropping_named_aggregate_metrics(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame({"Beef Dishes": [7], "Coffee Beverages": [2], "Egg Dishes": [4]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 11: group by type name, calculate count of records, average price difference, "
            "average era span and total appearances for each group. "
            "Rule 12: transform type name from row dimension to column dimension, with record count as values."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "pivot_drops_named_aggregate_metrics" in codes


def test_semantic_risk_allows_pivot_with_preserved_aggregate_metrics(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    pd.DataFrame(
        {
            "avg_price_diff": [0.1, 0.2],
            "total_appearances": [3, 4],
            "Beef Dishes": [7, 0],
        }
    ).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Group by type name, calculate average price difference and total appearances. "
            "Then transform type name from row dimension to column dimension with record count as values."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "pivot_drops_named_aggregate_metrics" not in codes


def test_semantic_risk_blocks_sparse_dynamic_category_count_pivot(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "non_pivot_metric_cols = ['avg_value', 'total_value']",
                "wide = grouped.pivot_table(index=non_pivot_metric_cols, columns='segment', values='count')",
                "wide.reset_index().to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame(
        {
            "avg_value": [1.0, 2.0],
            "total_value": [10, 20],
            "Segment A": [3, None],
            "Segment B": [None, 4],
        }
    ).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Group by segment and calculate average value, total value, and record count. "
            "Then transform segment from the row dimension to the column dimension with record count as values."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "count_pivot_sparse_missing_values" in codes


def test_semantic_risk_infers_sparse_count_pivot_from_named_aggregates(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "grouped = data.groupby('segment', as_index=False).agg(\n"
        "    count=('record_id', 'size'),\n"
        "    avg_value=('value', 'mean'),\n"
        "    total_value=('value', 'sum'),\n"
        ")\n"
        "metrics = [c for c in grouped.columns if c not in {'segment', 'count'}]\n"
        "wide = grouped.pivot_table(index=metrics, columns='segment', values='count')\n"
        "wide.reset_index().to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame(
        {
            "avg_value": [1.0, 2.0],
            "total_value": [10, 20],
            "Segment A": [3, None],
            "Segment B": [None, 4],
        }
    ).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Group by segment and calculate average value, total value, and record count. "
            "Then pivot segment into columns with record count as values."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    assert "count_pivot_sparse_missing_values" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_allows_unrelated_blank_fill_when_format_concat_is_safe(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "df2['BuildingHistory'] = 'Built:' + df2['Year.Built'].astype(str) + '|Remod:' + df2['Year.Remod.Add'].astype(str)",
                "df['BuildingHistory'] = df['BuildingHistory'].fillna('')",
                "df.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"BuildingHistory": ["Built:2000|Remod:2010"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge Year.Built and Year.Remod.Add into BuildingHistory with format Built:YYYY|Remod:YYYY.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "nullable_components_concat_to_separator_only" not in codes


def test_semantic_risk_blocks_blank_fill_inside_separator_concat_expression(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "df['contact'] = df['phone'].fillna('') + ' - ' + df['email'].fillna('')\n"
        "df.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"contact": [" - "]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Create a formatted contact info column from phone and email.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "nullable_components_concat_to_separator_only" in codes


def test_semantic_risk_allows_blank_fill_concat_with_all_missing_mask(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "df['contact'] = (df['phone'].fillna('').astype(str) + '|' + "
        "df['email'].fillna('').astype(str)).mask(df['phone'].isna() & df['email'].isna())\n"
        "df.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"contact": [None, "555|"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge phone and email into a new contact column with format phone|email.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "nullable_components_concat_to_separator_only" not in codes


def test_semantic_risk_blocks_prior_blank_fill_separator_concat(tmp_path: Path) -> None:
    _workspace(tmp_path)
    attempt = tmp_path / "run" / "T001" / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "df['email'] = df['email'].fillna('')",
                "df['phone'] = df['phone'].fillna('')",
                "df['ContactInfo'] = df['email'] + '|' + df['phone']",
                "df.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"ContactInfo": ["|"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge email and phone into a new ContactInfo column with format 'email|phone'.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "nullable_components_concat_to_separator_only" in codes


def test_semantic_risk_blocks_payloadless_inner_merge_after_explicit_filter(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("idNum,policePrecinct,MDC\n1,1,X\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "files = {'input4.csv': pd.read_csv('input4.csv')}",
                "inp4 = files['input4.csv']",
                "r7 = pd.DataFrame({'idNum':[1], 'policePrecinct':[1], 'lat':[45.0], 'long':[-93.2]})",
                "r7 = r7[(r7['lat'] > 44.95) & (r7['long'] > -93.30)].copy()",
                "r8 = pd.merge(r7, inp4[['idNum', 'policePrecinct', 'MDC']], on=['idNum', 'policePrecinct'])",
                "r8[['idNum', 'policePrecinct', 'lat', 'long']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"idNum": [1], "policePrecinct": [1], "lat": [45.0], "long": [-93.2]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Filter data: keep only records where lat is greater than 44.95 and long is greater than -93.30. "
            "Merge input4 into the result through common key columns. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_inner_merge_after_explicit_filter" in codes


def test_semantic_risk_allows_inner_merge_when_payload_reaches_output(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("idNum,policePrecinct,MDC\n1,1,X\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "inp4 = pd.read_csv('input4.csv')",
                "r7 = pd.DataFrame({'idNum':[1], 'policePrecinct':[1], 'lat':[45.0], 'long':[-93.2]})",
                "r7 = r7[(r7['lat'] > 44.95) & (r7['long'] > -93.30)].copy()",
                "r8 = pd.merge(r7, inp4[['idNum', 'policePrecinct', 'MDC']], on=['idNum', 'policePrecinct'])",
                "r8[['idNum', 'policePrecinct', 'MDC']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"idNum": [1], "policePrecinct": [1], "MDC": ["X"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Filter data: keep only records where lat is greater than 44.95 and long is greater than -93.30. "
            "Merge input4 into the result through common key columns and output MDC. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_inner_merge_after_explicit_filter" not in codes


def test_semantic_risk_blocks_key_only_merge_of_public_input_without_payload_effect(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("idNum,policePrecinct,MDC\n1,1,X\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input4 = pd.read_csv('input4.csv')",
                "r7 = pd.DataFrame({'idNum':[1], 'policePrecinct':[1], 'lat':[45.0]})",
                "r8 = r7.merge(input4[['idNum']], on='idNum', how='left')",
                "r8[['idNum', 'policePrecinct', 'lat']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"idNum": [1], "policePrecinct": [1], "lat": [45.0]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge input4 into the result through common key columns. Output file: gt.csv.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "key_only_payloadless_merge_without_public_effect" in codes


def test_semantic_risk_blocks_left_merge_when_public_input_payload_has_no_effect(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("idNum,policePrecinct,MDC\n1,1,X\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df4 = pd.read_csv('input4.csv')",
                "r7 = pd.DataFrame({'idNum':[1], 'policePrecinct':[1], 'lat':[45.0]})",
                "r8 = r7.merge(df4, on=['idNum', 'policePrecinct'], how='left')",
                "r8[['idNum', 'policePrecinct', 'lat']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"idNum": [1], "policePrecinct": [1], "lat": [45.0]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge input4 into the result through common key columns. Output file: gt.csv.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" in codes


def test_semantic_risk_allows_optional_lookup_payload_when_final_output_does_not_require_it(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input6.csv").write_text("category_code,category_name\nA,Alpha\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input6 = pd.read_csv('input6.csv')",
                "r7 = pd.DataFrame({'category_code':['A'], 'total_appearances':[12]})",
                "r8 = r7.merge(input6, on='category_code', how='left')",
                "r8[['total_appearances']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"total_appearances": [12]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Based on category mapping relationship in input6, convert dish category code column "
            "to corresponding category names. Then group and output total appearances only. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" not in codes


def test_semantic_risk_blocks_lookup_payload_when_output_explicitly_requires_it(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input6.csv").write_text("category_code,category_name\nA,Alpha\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input6 = pd.read_csv('input6.csv')",
                "r7 = pd.DataFrame({'category_code':['A'], 'total_appearances':[12]})",
                "r8 = r7.merge(input6, on='category_code', how='left')",
                "r8[['total_appearances']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"total_appearances": [12]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Based on category mapping relationship in input6, convert dish category code column "
            "to corresponding category names and include category_name in the final output. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" in codes


def test_semantic_risk_allows_left_merge_when_public_payload_reaches_output(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("idNum,policePrecinct,MDC\n1,1,X\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df4 = pd.read_csv('input4.csv')",
                "r7 = pd.DataFrame({'idNum':[1], 'policePrecinct':[1], 'lat':[45.0]})",
                "r8 = r7.merge(df4, on=['idNum', 'policePrecinct'], how='left')",
                "r8[['idNum', 'policePrecinct', 'MDC']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"idNum": [1], "policePrecinct": [1], "MDC": ["X"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge input4 into the result through common key columns and output MDC. Output file: gt.csv.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" not in codes


def test_semantic_risk_allows_left_merge_payload_carried_by_full_dataframe_output(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input3.csv").write_text("industry,industry_category\nTech,Technology\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input3 = pd.read_csv('input3.csv')",
                "df = pd.DataFrame({'wealth.how.industry':['Tech'], 'rank':[1]})",
                "df = df.merge(input3, left_on='wealth.how.industry', right_on='industry', how='left')",
                "df.drop(columns=['industry'], inplace=True)",
                "df.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame(
        {"wealth.how.industry": ["Tech"], "rank": [1], "industry_category": ["Technology"]}
    ).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Using the mapping relationship in input3, add industry_category based on wealth.how.industry. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" not in codes


def test_semantic_risk_blocks_retain_all_merge_missing_input_key_alias(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input1.csv").write_text("participant_identifier,years\nA,30\n", encoding="utf-8")
    (workspace / "input2.csv").write_text("survivor_code,full_name\nA,Ada Lovelace\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df2 = pd.read_csv('input2.csv')",
                "out = df1.merge(df2, left_on='participant_identifier', right_on='survivor_code', how='inner')",
                "out = out.drop(columns=['survivor_code'])",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"participant_identifier": ["A"], "years": [30], "full_name": ["Ada Lovelace"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Match the participant_identifier column in input1 with the survivor_code column in input2, "
            "merge the two tables, and retain all columns. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "retain_all_merge_input_key_missing_from_output" in codes


def test_semantic_risk_allows_retain_all_merge_when_input_key_alias_is_present(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input1.csv").write_text("participant_identifier,years\nA,30\n", encoding="utf-8")
    (workspace / "input2.csv").write_text("survivor_code,full_name\nA,Ada Lovelace\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df2 = pd.read_csv('input2.csv')",
                "out = df1.merge(df2, left_on='participant_identifier', right_on='survivor_code', how='inner')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame(
        {
            "participant_identifier": ["A"],
            "years": [30],
            "survivor_code": ["A"],
            "full_name": ["Ada Lovelace"],
        }
    ).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Match the participant_identifier column in input1 with the survivor_code column in input2, "
            "merge the two tables, and retain all columns. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "retain_all_merge_input_key_missing_from_output" not in codes


def test_semantic_risk_allows_retain_all_merge_when_key_alias_is_explicitly_dropped(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input1.csv").write_text("participant_identifier,years\nA,30\n", encoding="utf-8")
    (workspace / "input2.csv").write_text("survivor_code,full_name\nA,Ada Lovelace\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df2 = pd.read_csv('input2.csv')",
                "out = df1.merge(df2, left_on='participant_identifier', right_on='survivor_code', how='inner')",
                "out = out.drop(columns=['survivor_code'])",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"participant_identifier": ["A"], "years": [30], "full_name": ["Ada Lovelace"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Match the participant_identifier column in input1 with the survivor_code column in input2, "
            "merge the two tables, retain all columns, and then delete the survivor_code column. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "retain_all_merge_input_key_missing_from_output" not in codes


def test_semantic_risk_exposes_join_coverage_for_missing_public_input(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("idNum,policePrecinct,lat\n1,10,44.9\n2,11,45.1\n", encoding="utf-8")
    (workspace / "input5.csv").write_text("idNum,policePrecinct,MDC\n1,10,A\n2,11,B\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "r7 = pd.read_csv('input4.csv')",
                "r7.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"idNum": [1, 2], "policePrecinct": [10, 11], "lat": [44.9, 45.1]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge input4 and input5 through common key columns. Output file: gt.csv.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_merge_input_not_loaded" in codes
    coverage = report["output_evidence"]["join_coverage_report"]
    assert coverage["loads_all_required_merge_inputs"] is False
    pair = coverage["required_groups"][0]["pair_evidence"][0]
    assert pair["best_key_columns"] == ["idNum", "policePrecinct"]
    assert pair["safe_left_preserve_noop"] is True


def test_semantic_risk_does_not_flag_basename_mapping_inputs_as_missing(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("idNum,policePrecinct,lat\n1,10,44.9\n", encoding="utf-8")
    (workspace / "input5.csv").write_text("idNum,policePrecinct,MDC\n1,10,A\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "files = load_inputs(args.input)",
                "inp4 = files['input4.csv']",
                "inp5 = files['input5.csv']",
                "out = inp4.merge(inp5[['idNum']], on='idNum', how='left')",
                "out.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"idNum": [1], "policePrecinct": [10], "lat": [44.9]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective="Merge input4 and input5 through common key columns. Output file: gt.csv.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_merge_input_not_loaded" not in codes


def test_semantic_risk_blocks_public_merge_input_not_loaded(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input1 = pd.read_csv('input1.csv')",
                "input2 = pd.read_csv('input2.csv')",
                "r7 = input1.merge(input2[['name']], on='name', how='inner')",
                "# input4/input5 are asserted to be no-op and are intentionally not loaded",
                "r7[['name']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"name": ["A"]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Merge input1 and input2 through common key columns. "
            "Rule 2: Merge input4 and input5 into the result through common key columns. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "public_merge_input_not_loaded" in codes


def test_semantic_risk_allows_key_only_merge_when_public_existence_filter_is_explicit(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("idNum,policePrecinct,MDC\n1,1,X\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input4 = pd.read_csv('input4.csv')",
                "r7 = pd.DataFrame({'idNum':[1], 'policePrecinct':[1], 'lat':[45.0]})",
                "r8 = r7.merge(input4[['idNum']], on='idNum', how='inner')",
                "r8[['idNum', 'policePrecinct', 'lat']].to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"idNum": [1], "policePrecinct": [1], "lat": [45.0]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Keep only records present in input4, then output idNum, policePrecinct, and lat. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "key_only_payloadless_merge_without_public_effect" not in codes


def test_semantic_risk_allows_intermediate_payload_dropped_by_explicit_final_projection(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input1.csv").write_text("id,name,value\n1,A,10\n", encoding="utf-8")
    (workspace / "input4.csv").write_text("id,supplier_info\n1,Local\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df4 = pd.read_csv('input4.csv')",
                "rule4 = df1.merge(df4[['id', 'supplier_info']], on='id', how='left')",
                "result = rule4[['id', 'name', 'value']]",
                "result.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1], "name": ["A"], "value": [10]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 4: Merge input1 with input4 using id, retaining all columns from input1 "
            "and supplier_info from input4. Rule 5: final output includes the following columns: "
            "id, name, value. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" not in codes


def test_semantic_risk_still_blocks_payloadless_left_merge_without_final_projection_evidence(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input1.csv").write_text("id,name,value\n1,A,10\n", encoding="utf-8")
    (workspace / "input4.csv").write_text("id,supplier_info\n1,Local\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "df1 = pd.read_csv('input1.csv')",
                "df4 = pd.read_csv('input4.csv')",
                "rule4 = df1.merge(df4[['id', 'supplier_info']], on='id', how='left')",
                "result = rule4[['id', 'name', 'value']]",
                "result.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1], "name": ["A"], "value": [10]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 4: Merge input1 with input4 using id, retaining all columns from input1 "
            "and supplier_info from input4. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" in codes


def test_semantic_risk_allows_intermediate_payload_dropped_by_explicit_column_order(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input2.csv").write_text("application_ref,num_ci\n1,9\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input2 = pd.read_csv('input2.csv')",
                "r1 = pd.DataFrame({'grant_id':[1], 'faculty_code':['A'], 'pub_sum':[4]})",
                "r2 = r1.merge(input2, left_on='grant_id', right_on='application_ref', how='left')",
                "result = r2[['faculty_code', 'pub_sum']]",
                "result.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"faculty_code": ["A"], "pub_sum": [4]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Merge input1 and input2, retaining input2 payload. "
            "Rule 8: Group by faculty_code and calculate pub_sum. "
            "Rule 12: Arrange columns in order: faculty_code, pub_sum. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" not in codes


def test_semantic_risk_allows_intermediate_payload_dropped_by_final_column_order_contract(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input4.csv").write_text("State,StateCode\nAlfa,AA\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input4 = pd.read_csv('input4.csv')",
                "r2 = pd.DataFrame({'State':['Alfa'], 'City':['A'], 'AvgScore':[90]})",
                "r3 = r2.merge(input4[['State', 'StateCode']], on='State', how='left')",
                "result = r3[['City', 'AvgScore']]",
                "result.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"City": ["A"], "AvgScore": [90]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 3: Based on input4, add a StateCode column. Rule 7: Group by City and calculate AvgScore. "
            "Output file: gt.csv, column order: City, AvgScore."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" not in codes


def test_semantic_risk_does_not_treat_rule_intermediate_r3_as_input3(tmp_path: Path) -> None:
    _workspace(tmp_path)
    run_dir = tmp_path / "run" / "T001"
    workspace = run_dir / "workspace"
    attempt = run_dir / "attempts" / "attempt_1"
    output = attempt / "output"
    (workspace / "input2.csv").write_text("measurement_id,storm_name,wind_speed\n1,A,48\n", encoding="utf-8")
    (workspace / "input3.csv").write_text("observation_id,hurricane_name\n1,A\n", encoding="utf-8")
    script = attempt / "solution.py"
    script.write_text(
        "\n".join(
            [
                "import pandas as pd",
                "input2 = pd.read_csv('input2.csv')",
                "input3 = pd.read_csv('input3.csv')",
                "r3 = input2.merge(input3, left_on='measurement_id', right_on='observation_id', how='inner')",
                "r2 = pd.DataFrame({'name':['A'], 'status_code':['HU']})",
                "r4 = r2.merge(r3[['storm_name', 'wind_speed']], left_on='name', right_on='storm_name', how='left')",
                "result = r4.groupby('status_code', as_index=False).agg(avg_wind=('wind_speed', 'mean'))",
                "result.to_csv('gt.csv', index=False)",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"status_code": ["HU"], "avg_wind": [48.0]}).to_csv(output / "gt.csv", index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 3: Merge input2 and input3 on semantically identical key columns. "
            "Rule 4: Merge rule 3 with rule 2 based on storm_name and name, retain all rows from rule 2, "
            "and add wind_speed. Rule 5: Group by status_code and calculate average wind_speed. "
            "Output file: gt.csv, column order: status_code, avg_wind."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output / "gt.csv")],
        public_feedback={},
    ).to_dict()
    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "payloadless_left_merge_without_public_effect" not in codes


def test_semantic_risk_allows_bare_field_when_no_same_field_suffix_exists(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "\n".join(
            [
                "venue_event_mode = {'A': 'Event'}",
                "r6 = pd.merge(left, right, on='id', how='inner', suffixes=('_x', '_y'))",
                "result = r6.groupby('venue', as_index=False).agg(venue_count=('venue', 'size'))",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"venue": ["A"], "venue_count": [1]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Merge matched records, then group the result by venue column.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "ambiguous_post_merge_payload_column" not in codes


def test_semantic_risk_blocks_bare_field_when_suffixed_variant_exists(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "\n".join(
            [
                "r6 = pd.merge(left, right, on='id', how='left', suffixes=('', '_r6'))",
                "print(r6['venue_r6'])",
                "print(r6['venue'])",
                "result = r6.groupby('venue', as_index=False).agg(venue_count=('venue', 'size'))",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"venue": ["A"], "venue_count": [1]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Merge the tables. Group the result of rule 1 by venue column.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "ambiguous_post_merge_payload_column" in codes


def test_semantic_risk_allows_negative_zscore_with_normalized_alias(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result['sal87_normalized'] = (result['sal87'] - mean) / std\n", encoding="utf-8")
    pd.DataFrame({"sal87_normalized": [-1.2, 0.0, 2.4]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Perform Z-score standardization on sal87 and rename it sal87_normalized.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "normalized_value_with_negatives" not in codes


def test_semantic_risk_allows_negative_ratio_when_other_columns_use_minmax(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result['profit_ratio'] = (result['gross'] - result['budget']) / result['budget']\n", encoding="utf-8")
    pd.DataFrame({"gross": [5.0, 30.0], "budget": [10.0, 10.0], "profit_ratio": [-0.5, 2.0]}).to_csv(
        output, index=False
    )
    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Apply Min-Max normalization to domgross and intgross. "
            "Rule 2: Add profit_ratio as (gross - budget) / budget."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()
    assert "normalized_value_with_negatives" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_does_not_treat_average_count_as_count_column(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result = source.groupby('venue').agg(avg_page_count=('page_count', 'mean'))\n", encoding="utf-8")
    pd.DataFrame({"venue": ["A"], "avg_page_count": [-0.25]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Group by venue and calculate average page_count as avg_page_count.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "negative_count_values" not in codes


def test_semantic_risk_allows_negative_count_after_public_zscore(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result['count'] = (result['count'] - mean) / std\n", encoding="utf-8")
    pd.DataFrame({"count": [-1.5, 0.0, 1.5]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Perform Z-score standardization on the count field, keeping 4 decimal places.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "negative_count_values" not in codes


def test_semantic_risk_blocks_empty_string_rule_after_null_coercion(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "df['kind'] = df['kind'].fillna('')\ndf.loc[df['kind'] == '', 'kind'] = 'fallback'\n",
        encoding="utf-8",
    )
    pd.DataFrame({"kind": [None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Replace records whose kind value is an empty string with fallback.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "empty_string_replacement_conflates_missing_values" in codes


def test_semantic_risk_blocks_null_mask_union_with_empty_string_rule(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "df.loc[df['kind'].isna() | (df['kind'] == ''), 'kind'] = 'fallback'\n",
        encoding="utf-8",
    )
    pd.DataFrame({"kind": [None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Replace records whose kind value is an empty string with fallback.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "empty_string_replacement_conflates_missing_values" in codes


def test_semantic_risk_blocks_fillna_then_empty_string_replace(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "df['kind'] = df['kind'].fillna('')\ndf['kind'] = df['kind'].replace('', 'fallback')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"kind": [None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Replace records whose kind value is an empty string with fallback.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "empty_string_replacement_conflates_missing_values" in codes


def test_semantic_risk_blocks_inline_fillna_empty_string_comparison(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "df.loc[df['kind'].fillna('') == '', 'kind'] = 'fallback'\n",
        encoding="utf-8",
    )
    pd.DataFrame({"kind": [None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Replace records whose kind value is an empty string with fallback.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "empty_string_replacement_conflates_missing_values" in codes


def test_semantic_risk_does_not_cross_bind_unrelated_fillna_and_empty_string_rule(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "parts = parts.reindex(columns=range(2)).fillna('')\n"
        "df['kind'] = df['kind'].replace('', 'fallback')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"kind": [None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Replace records whose kind value is an empty string with fallback.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "empty_string_replacement_conflates_missing_values" not in codes


def test_semantic_risk_blocks_strict_mapping_replacement_passthrough(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r4['airline'] = r4['standard_code'].fillna(r4['airline'])\n",
        encoding="utf-8",
    )
    pd.DataFrame({"airline": ["AA", None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Map the airline column values in the current result to standard airline codes in input2 "
            "(matching via airline_code field)."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "strict_mapping_replacement_passthrough" in codes


def test_semantic_risk_recognizes_mapping_relationship_transform_wording(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "result['status'] = result['status'].map(status_map).fillna(result['status'])\n",
        encoding="utf-8",
    )
    pd.DataFrame({"status": ["active", "legacy"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Use the mapping relationship in input2 to transform the status field values.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "strict_mapping_replacement_passthrough" in codes


def test_semantic_risk_blocks_unlisted_literal_alias_before_strict_mapping(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "input1['status'] = input1['status'].replace('Legacy', 'Current')\n"
        "result = input1.merge(input2, left_on='status', right_on='source_status', how='left')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"status": ["Current"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Use source_status and standard_status mapping relationship in input2 to standardize all "
            "status field values to full names."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "strict_mapping_source_pre_alias_unlisted" in codes


def test_semantic_risk_blocks_unlisted_helper_alias_used_as_strict_mapping_key(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r1['_tmp_control_normalized'] = r1['control'].replace({'Nonprofit': 'Private'})\n"
        "result = r1.merge(input2, left_on='_tmp_control_normalized', right_on='control_code', how='left')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"control": ["Private"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Use control_code and control_mapping in input2 to standardize all control field values."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "strict_mapping_source_pre_alias_unlisted" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_allows_mapping_original_fallback_when_public(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r4['airline'] = r4['standard_code'].fillna(r4['airline'])\n",
        encoding="utf-8",
    )
    pd.DataFrame({"airline": ["AA", "ZZ"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Map the airline column values to standard airline codes in input2; "
            "for unmatched values preserve the original airline."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "strict_mapping_replacement_passthrough" not in codes


def test_semantic_risk_blocks_missing_values_in_declared_unknown_category(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame({"gender": ["M", None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Standardize gender column values: Male maps to M, Female maps to F, "
            "Unknown remains Unknown."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "declared_unknown_category_has_missing_values" in codes


def test_semantic_risk_blocks_inner_merge_after_explicit_append(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "\n".join(
            [
                "r9 = pd.concat([r8, append_rows], ignore_index=True)",
                "r11 = pd.merge(r9, input5, left_on='participant_identifier', "
                "right_on='survivor_identifier', how='inner')",
            ]
        ),
        encoding="utf-8",
    )
    pd.DataFrame({"participant_identifier": ["US999"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 9: Add 3 rows of data to the current result.\n"
            "Rule 11: Match survivor_identifier in input5 with participant_identifier, "
            "merge the two tables, and retain all columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "inner_merge_after_explicit_append_drops_new_rows" in codes


def test_semantic_risk_allows_matched_only_merge_after_explicit_append(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r9 = pd.concat([r8, append_rows])\n"
        "r11 = r9.merge(input5, on='id', how='inner')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Add new rows to the current result. Then inner join input5 and retain only matched records."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "inner_merge_after_explicit_append_drops_new_rows" not in codes


def test_semantic_risk_blocks_split_order_and_prior_key_aliases_for_appended_entities(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        [
            ["A1", "Doe", "Ada", 30, "A1", "A1", None],
            ["N1", "Smith", "Nora", 40, None, None, None],
            ["N2", "Jones", "Noah", 41, None, None, None],
        ],
        columns=[
            "canonical_id",
            "family_name",
            "given_name",
            "age",
            "prior_alias",
            "second_prior_alias",
            "later_alias",
        ],
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "1. Match the canonical_id column in input1 with the prior_alias column in input2 and retain all columns.\n"
            "2. Split the full_name column in the result of rule 1 into given_name and family_name columns, "
            "then delete full_name.\n"
            "3. Match the second_prior_alias column in input3 with the canonical_id column in the result.\n"
            "4. Add 2 rows: first row with canonical_id N1, given_name Nora, family_name Smith, age 40; "
            "second row with canonical_id N2, given_name Noah, family_name Jones, age 41.\n"
            "5. Match the later_alias column in input4 with canonical_id and merge as a left enrichment."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={
            "inputs": [
                {"path": "input1.csv", "columns": ["canonical_id", "full_name", "age"]},
                {"path": "input2.csv", "columns": ["prior_alias"]},
                {"path": "input3.csv", "columns": ["second_prior_alias"]},
                {"path": "input4.csv", "columns": ["later_alias"]},
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "split_created_columns_not_appended_after_prior_columns" in codes
    assert "appended_entity_key_aliases_missing" in codes
    alias_issue = next(
        issue for issue in report["blocking_issues"] if issue["code"] == "appended_entity_key_aliases_missing"
    )
    assert "prior_alias" in alias_issue["evidence"]
    assert "second_prior_alias" in alias_issue["evidence"]
    assert "later_alias" not in alias_issue["evidence"]


def test_semantic_risk_blocks_inner_merge_before_downstream_missing_fill(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r1 = pd.merge(input1, input2, on=['site', 'date'], how='inner')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"site": [1], "daily_aqi_value": [None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Match input1 and input2 by site and date, merge them and retain their columns.\n"
            "Rule 3: Use input4 to fill missing daily_aqi_value values in the result of rule 2."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "inner_merge_before_downstream_missing_fill" in codes


def test_semantic_risk_allows_matched_only_merge_before_downstream_fill(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r1 = input1.merge(input2, on='id', how='inner')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1], "value": [None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Merge successfully matched records from input1 and input2. "
            "Then fill missing payload values among those matched records."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "inner_merge_before_downstream_missing_fill" not in codes


def test_semantic_risk_allows_explicit_inner_join_before_downstream_fill(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("r1 = input1.merge(input2, on='id', how='inner')\n", encoding="utf-8")
    pd.DataFrame({"id": [1], "value": [None]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Perform an inner join between input1 and input2 on id.\n"
            "Rule 2: Fill missing value fields in the matched result."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "inner_merge_before_downstream_missing_fill" not in codes


def test_semantic_risk_ignores_column_combine_before_earlier_missing_fill(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("r6 = input4.merge(input5, on='id', how='inner')\n", encoding="utf-8")
    pd.DataFrame({"id": [1], "contact": ["a|b"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Merge the email and phone columns into a new column contact.\n"
            "Rule 2: Fill missing discount values with the median.\n"
            "Rule 6: Merge input4 and input5 based on id, keeping matched records."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "inner_merge_before_downstream_missing_fill" not in codes


def test_semantic_risk_binds_downstream_fill_check_to_same_numbered_merge(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "# Rule 3: entity enrichment preserving left rows\n"
        "r3 = left.merge(right, on='full_name', how='left')\n"
        "# Rule 5: fill salary before standardization\n"
        "salary = salary.fillna(salary.mean())\n"
        "# Rule 6: explicitly matched summary lookup\n"
        "r6 = summary.merge(divisions, on='league', how='inner')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"league": ["A"], "value": [1]}).to_csv(output, index=False)
    report = review_semantic_risk(
        task_objective=(
            "Rule 2: Merge the first name and last name into a complete full name column.\n"
            "Rule 3: Identify and merge the same person from input1 and input2 by full_name, retaining all rows from input1.\n"
            "Rule 5: Fill missing salary values with the column mean before standardization.\n"
            "Rule 6: Merge the summary with input3 on league using an inner join."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()
    assert "inner_merge_before_downstream_missing_fill" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_detail_rows_leaking_into_declared_pivot_index(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        {
            "State": ["al", "al"],
            "MeasureCode": ["m1", "m2"],
            "Acute Care": [177, 177],
        }
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Pivot the grouped result using State as row index, HospitalType as column index, "
            "and HospitalCount as values using sum."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "pivot_row_index_not_unique" in codes


def test_semantic_risk_respects_schema_boundaries_and_downstream_merge_grain(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        {
            "publisher": ["Marvel", "Marvel"],
            "category_type": ["good_major", "bad_major"],
            "avg_appearances": [10.0, 3.0],
            "Black Hair": [7, 7],
        }
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Transform the align field values according to a mapping to obtain a new "
            "alignment_category field, retaining all original fields. "
            "Rule 4: Group by publisher and alignment_category and calculate avg_appearances. "
            "Rule 6: Create a pivot table with publisher as row index and hair as column index. "
            "Rule 10: Merge the grouped result and pivot result using a left join. "
            "Rule 11: Concatenate alignment_category and publisher_type to generate a new field "
            "category_type, deleting the original alignment_category and publisher_type fields. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "mapping_replacement_source_column_missing" not in codes
    assert "pivot_row_index_not_unique" not in codes
    assert "terminal_created_column_not_appended" in codes


def test_semantic_risk_accepts_terminal_created_column_appended(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        {"publisher": ["Marvel"], "avg_appearances": [10.0], "category_type": ["good_major"]}
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Prepare publisher data. "
            "Rule 2: Concatenate alignment_category and publisher_type to generate a new field "
            "category_type, deleting the original fields. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "terminal_created_column_not_appended" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_stale_pre_transform_snapshot_in_later_concat(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "input1['_country_helper'] = input1['country'].copy()\n"
        "r2['country'] = r2['country_code']\n"
        "r9['artist_country'] = r9['artist'] + ' (' + r9['_country_helper'] + ')'\n"
        "r9.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"artist_country": ["A (austrian)"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Convert the country field to standard country codes using the mapping table. "
            "Rule 2: Merge the artist and country columns into a new artist_country column. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "stale_pre_transform_snapshot_used_after_mapping" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_concat_before_explicit_separate_aggregations(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "combined = pd.concat([input6, input7], ignore_index=True)\n"
        "summary = combined.groupby('status', as_index=False).agg(avg_age=('age', 'mean'))\n"
        "summary.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"status": [0, 1], "avg_age": [20.0, 30.0]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Group input6 and input7 by status separately, calculate average age for each group, "
            "then merge the two summary results by status. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "separate_input_aggregations_concatenated_before_groupby" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_replaying_earlier_mappings_on_late_append(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "new_rows = input6.copy()\n"
        "new_rows['gender'] = new_rows['gender'].map({1: 'Male', 0: 'Female'})\n"
        "result = pd.concat([current, new_rows], ignore_index=True)\n"
        "result.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"case_id": [1], "gender": ["Male"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Standardize gender values in input1. "
            "Rule 8: Append the new case records provided in input6 to the current result. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "late_appended_rows_retroactively_transformed" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_allows_explicit_transform_of_appended_rows(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "new_rows = input6.copy()\n"
        "new_rows['gender'] = new_rows['gender'].map({1: 'Male', 0: 'Female'})\n"
        "result = pd.concat([current, new_rows], ignore_index=True)\n"
        "result.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"case_id": [1], "gender": ["Male"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Append the new records from input6, transform their gender values using the same mapping, "
            "and add the rows to the current result. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "late_appended_rows_retroactively_transformed" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_earlier_mapping_replayed_after_concat(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "result = pd.concat([current, input7], ignore_index=True)\n"
        "region_map = input6.set_index('grade_code')['region'].to_dict()\n"
        "mask = result['region'].isna()\n"
        "result.loc[mask, 'region'] = result.loc[mask, 'grade'].map(region_map)\n"
        "result.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"grade": ["F"], "region": ["West"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 5: Map the current result's grade values to region using input6. "
            "Rule 10: Append the new records provided in input7. "
            "Rule 11: Sort by grade. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "late_appended_rows_retroactively_transformed" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_earlier_transform_helper_on_late_append(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "def apply_transformations(frame):\n"
        "    result = frame.merge(mapping, on='code', how='left')\n"
        "    result['score'] = np.where(result['score'] < 0, 0, result['score'])\n"
        "    return result\n"
        "current = apply_transformations(input1)\n"
        "new_rows = apply_transformations(input6)\n"
        "result = pd.concat([current, new_rows], ignore_index=True)\n"
        "result.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"id": [1], "score": [0]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Transform input1 using the mapping. "
            "Rule 5: Append the new records provided in input6. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "late_appended_rows_retroactively_transformed" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_missing_grouped_count_after_merge(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        {"case_id": [1, 2], "factor_count": [3, None], "description": ["a", None]}
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Group the factors by case_id, calculate the sum of count as factor_count, then merge "
            "the grouped result into the case table. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "merged_count_metric_missing_values" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_does_not_fill_unrelated_missing_payload_with_count(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        {"case_id": [1, 2], "factor_count": [3, 0], "description": ["a", None]}
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Group the factors by case_id, calculate the sum of count as factor_count, then merge "
            "the grouped result into the case table. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "merged_count_metric_missing_values" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_output_all_columns_lifecycle_order_mismatch(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    actual_columns = ["id", "location", "value", "region", "year"]
    pd.DataFrame([[1, "A-X", 10, "north", 2024]], columns=actual_columns).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Concatenate state and county into a new column location and delete the original state and county columns. "
            "Rule 2: Add a new column region. Rule 3: Add a new column year. "
            "Sort the result and output all columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={
            "inputs": [
                {"path": "input1.csv", "columns": ["id", "state", "county", "value"]},
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "output_all_columns_lifecycle_order_mismatch" in codes


def test_semantic_risk_respects_explicit_order_after_output_all_columns(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame([["A", 3, "Ada"]], columns=["league", "total", "name"]).to_csv(output, index=False)
    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Add a new column total. Rule 2: Sort the result and output all columns in the order: "
            "league, total, name."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={"inputs": [{"path": "input1.csv", "columns": ["name", "league"]}]},
    ).to_dict()
    assert "output_all_columns_lifecycle_order_mismatch" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_validates_later_stable_sort_as_primary(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        {
            "experience_years": [10, 10, 20, 20],
            "IQ_score": [130, 110, 125, 100],
        }
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "9. Sort the result by IQ_score in descending order; "
            "10. Sort the result by experience_years in ascending order "
            "(maintaining the IQ_score sorting result). Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "sort_order_violation" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_composes_explicit_result_of_previous_sort(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        {
            "rank": [1, 1, 2, 2],
            "year": [2020, 2010, 2020, 2010],
            "wealth": [0.9, 0.8, 0.7, 0.6],
        }
    ).to_csv(output, index=False)
    report = review_semantic_risk(
        task_objective=(
            "Rule 10: Sort the result by year ascending, then wealth descending. "
            "Rule 11: Sort the result of rule 10 by rank ascending as the final result."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()
    assert "sort_order_violation" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_public_bucket_endpoint_error(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        {"budget": [14.0, 15.0, 50.0, 51.0], "budget_level": ["Low", "Medium", "High", "High"]}
    ).to_csv(output, index=False)
    task = (
        "Rule 1: Add a new column budget_level, categorized by budget field: "
        "less than 15 as 'Low', 15 to 50 as 'Medium', greater than 50 as 'High'."
    )
    report = review_semantic_risk(
        task_objective=task,
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={"inputs": [{"path": "input1.csv", "columns": ["budget"]}]},
    ).to_dict()
    assert "public_bucket_interval_violation" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_pivot_columns_before_retained_metrics(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        [[7, 0.0, 12]],
        columns=["Beef Dishes", "avg_price_diff", "total_appearances"],
    ).to_csv(output, index=False)
    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Group by type_name and calculate record count, average price difference, and total appearances. "
            "Rule 2: Transform type_name from row dimension to column dimension, with record count as values, "
            "and arrange the type columns alphabetically."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()
    assert "pivot_dynamic_columns_precede_retained_metrics" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_uses_final_branch_base_for_output_all_order(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        [["A", 2020, 10, 2]],
        columns=["title", "year", "gross", "profit"],
    ).to_csv(output, index=False)
    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Clean input1. Rule 2: Merge input3 and input4 on title. "
            "Rule 3: Add a new column profit to the result of rule 2. "
            "Rule 4: Sort the result of rule 3 and output all columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={
            "inputs": [
                {"path": "input1.csv", "columns": ["unrelated", "value"]},
                {"path": "input2.csv", "columns": ["unused"]},
                {"path": "input3.csv", "columns": ["title", "year"]},
                {"path": "input4.csv", "columns": ["title", "gross"]},
            ]
        },
    ).to_dict()
    assert "output_all_columns_lifecycle_order_mismatch" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_allows_public_named_left_retention_without_payload(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "input1 = pd.read_csv('input1.csv')\n"
        "input2 = pd.read_csv('input2.csv')\n"
        "merged = input1.merge(input2, on='id', how='left')\n"
        "result = merged.groupby('group', as_index=False).agg(total=('value', 'sum'))\n",
        encoding="utf-8",
    )
    pd.DataFrame({"group": ["A"], "total": [3]}).to_csv(output, index=False)
    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Merge input1 with input2 on id, keeping all records from input1. "
            "Rule 2: Group the result by group and calculate total value."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()
    assert "payloadless_left_merge_without_public_effect" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_does_not_require_global_resort_after_later_append(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame({"score": [3, 2, 1, 99], "id": [1, 2, 3, 4]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 6: Sort the current result by score descending. "
            "Rule 9: Append the new record from input7. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "sort_order_violation" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_row_preserving_transform_for_grouped_summary(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "result['hits_avg'] = result.groupby('league')['hits'].transform('mean')\n"
        "result.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"league": ["A", "A"], "hits": [1, 3], "hits_avg": [2, 2]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Group the result by league and aggregate, calculating the average hits as hits_avg.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "groupby_summary_uses_row_preserving_transform" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_blocks_failed_all_numeric_zscore_invariant(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame({"decade": ["1990", "2000", "Overall"], "drama": [1.0, 2.0, 1.5]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective="Apply Z-score standardization to all numeric columns, making mean 0 and standard deviation 1.",
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "all_numeric_zscore_invariant_failed" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_semantic_risk_allows_explicit_alphabetical_final_column_order(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame([["A-X", 1, 10]], columns=["location", "id", "value"]).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Combine state and county into a new column location and delete the original columns. "
            "Finally output all columns sorted alphabetically."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={"inputs": [{"path": "input1.csv", "columns": ["id", "state", "county", "value"]}]},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "output_all_columns_lifecycle_order_mismatch" not in codes


def test_semantic_risk_tracks_split_created_columns_with_missing_source(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        [[1, 2, 3, 4]],
        columns=["id", "left_part", "right_part", "value"],
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Split the source column into two columns left_part and right_part, "
            "keeping all other original columns. Rule 2: Output all columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={
            "inputs": [
                {"path": "input1.csv", "columns": ["id", "source", "value"]},
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "split_source_column_missing_without_delete" in codes
    assert "output_all_columns_lifecycle_order_mismatch" in codes


def test_semantic_risk_blocks_target_output_used_as_ordinal_lookup_selector(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "\n".join(
            [
                "rank = sheet1.cell(row, 9).value",
                "if rank is not None:",
                "    rank_int = int(rank)",
                "    sheet1.cell(row, 9).value = results[rank_int - 1]",
            ]
        ),
        encoding="utf-8",
    )

    report = review_semantic_risk(
        task_objective=(
            "Results in target column I should derive from ordered source columns J, K, L, and M. "
            "I completed the first meet and uploaded a sample sheet for reference. "
            "Target range: 'Sheet1'!H1:I370."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "workbook_target_output_used_as_lookup_selector" in codes


def test_semantic_risk_blocks_split_delete_columns_inserted_inside_surviving_source_block(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        [["NY", "Ada", "Lovelace", 42.0]],
        columns=["team", "first_name", "last_name", "score"],
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Split the player_full_name column in input4 by space into first_name and last_name columns, "
            "then delete the original player_full_name column."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={
            "inputs": [
                {"path": "input4.csv", "columns": ["player_full_name", "team", "score"]},
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "split_delete_replacement_order_mismatch" in codes


def test_semantic_risk_allows_split_delete_columns_appended_after_surviving_source_block(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        [["NY", 42.0, "Ada", "Lovelace"]],
        columns=["team", "score", "first_name", "last_name"],
    ).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Split the player_full_name column in input4 by space into first_name and last_name columns, "
            "then delete the original player_full_name column."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={
            "inputs": [
                {"path": "input4.csv", "columns": ["player_full_name", "team", "score"]},
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "split_delete_replacement_order_mismatch" not in codes


def test_semantic_risk_blocks_split_source_missing_without_explicit_delete(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame([[1, 2]], columns=["left_part", "right_part"]).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Split the original_value column by '-' into left_part and right_part columns, "
            "keeping all other original columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "split_source_column_missing_without_delete" in codes


def test_semantic_risk_blocks_source_missing_for_into_two_columns_word_order(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame([[1, 2]], columns=["left_part", "right_part"]).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Split the original_value column by '-' into two columns left_part and right_part, "
            "keeping all other original columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "split_source_column_missing_without_delete" in codes


def test_semantic_risk_allows_split_source_missing_after_explicit_delete(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame([[1, 2]], columns=["left_part", "right_part"]).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Split the original_value column by '-' into left_part and right_part columns, "
            "then delete the original source column."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "split_source_column_missing_without_delete" not in codes


def test_semantic_risk_allows_branch_split_source_omitted_by_later_payload_projection(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame([["2024-01-01", "10:00"]], columns=["Date", "Time_new"]).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Rule 10: Split the DateTime column in input4 into two columns Date and Time_new, "
            "keeping all other original columns.\n"
            "Rule 11: Join the main result with the result of rule 10 and add Date and Time_new columns."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "split_source_column_missing_without_delete" not in codes


def test_semantic_risk_blocks_unrequested_right_columns_from_explicit_merge_payload(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame(
        [[1, "raw", "2024-01-01", "10:00"]],
        columns=["rownames", "DateTime", "Date", "Time_new"],
    ).to_csv(output, index=False)
    task = (
        "Rule 1: Load input1 as the main table.\n"
        "Rule 10: Split the DateTime column in input4 into Date and Time_new columns.\n"
        "Rule 11: Based on the result of rule 1 and the result of rule 10, perform inner join on rownames, "
        "add Date and Time_new columns to the result of rule 1.\n"
        "Rule 12: Output all columns."
    )

    report = review_semantic_risk(
        task_objective=task,
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
        data_profiling={
            "inputs": [
                {"path": "input1.csv", "columns": ["rownames"]},
                {"path": "input4.csv", "columns": ["rownames", "DateTime"]},
            ]
        },
    ).to_dict()

    codes = [issue["code"] for issue in report["blocking_issues"]]
    assert "explicit_merge_payload_columns_leaked" in codes
