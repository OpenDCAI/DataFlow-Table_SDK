from __future__ import annotations

from pathlib import Path

import pandas as pd

from processing_sdk_cc.internal.runtime.models import SDKProcessingPayload
from processing_sdk_cc.internal.runtime.semantic_risk import review_semantic_risk


def _codes(tmp_path: Path, columns: list[str]) -> set[str]:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame([["AF-EA"]], columns=columns).to_csv(output, index=False)
    report = review_semantic_risk(
        task_objective=(
            "Use the mapping relationship to convert the country_of_origin field values "
            "to corresponding region codes. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()
    return {issue["code"] for issue in report["blocking_issues"]}


def test_mapping_replacement_keeps_public_source_header(tmp_path: Path) -> None:
    assert "mapping_replacement_source_column_missing" in _codes(tmp_path, ["region_code"])


def test_mapping_replacement_accepts_overwritten_source_header(tmp_path: Path) -> None:
    assert "mapping_replacement_source_column_missing" not in _codes(tmp_path, ["country_of_origin"])


def test_mapping_source_may_disappear_after_later_explicit_group_schema(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame({"status_code": ["HU"], "metrics": ["wind:1.00|pressure:2.00"]}).to_csv(output, index=False)
    report = review_semantic_risk(
        task_objective=(
            "Rule 1: Transform the status field values to corresponding status codes. "
            "Rule 10: Group the result of rule 9 by status_code and retain only status_code, avg_wind, and min_pressure columns. "
            "Rule 11: Merge avg_wind and min_pressure columns into a metrics column, then delete avg_wind and min_pressure. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()
    codes = {issue["code"] for issue in report["blocking_issues"]}
    assert "mapping_replacement_source_column_missing" not in codes
    assert "public_keep_only_columns_mismatch" not in codes


def test_mapping_replacement_rejects_unrequested_source_and_target_headers(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame({"occRole": [1], "role_type": ["Driver"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Transform the occRole field values to corresponding role_type values using the mapping relationship. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "mapping_replacement_extra_target_column" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_standardize_field_values_rejects_unmapped_passthrough(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "result['control'] = result['control'].map(control_map).fillna(result['control'])\n",
        encoding="utf-8",
    )
    pd.DataFrame({"control": ["Public", "For-profit"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Standardize the control field values to their corresponding full names. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "strict_mapping_replacement_passthrough" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_standardize_field_values_rejects_two_step_unmapped_passthrough(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r2['control'] = r2['control'].map(control_map)\n"
        "r2['control'] = r2['control'].fillna(r1['control'])\n",
        encoding="utf-8",
    )
    pd.DataFrame({"control": ["Public", "For-profit"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Use the mapping relationship to standardize the control field values to corresponding full names. "
            "Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "strict_mapping_replacement_passthrough" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_standardize_field_values_rejects_invented_default_category(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r2['control'] = r2['control'].map(control_map)\n"
        "r2['control'] = r2['control'].fillna('Private Institution')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"control": ["Public Institution", "Private Institution"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Standardize the control field values to corresponding full names "
            "(Public->Public Institution, Private->Private Institution). Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "strict_mapping_replacement_passthrough" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_standardize_field_values_allows_public_missing_fill_rule(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r2['control'] = r2['control'].map(control_map)\n"
        "r2['control'] = r2['control'].fillna('Unknown')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"control": ["Public Institution", "Unknown"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Standardize the control field values to corresponding full names. "
            "Fill missing control values with Unknown. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "strict_mapping_replacement_passthrough" not in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_condition_field_does_not_authorize_mapping_fallback(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r2['control'] = r2['control'].map(control_map)\n"
        "r2['control'] = r2['control'].fillna('Private Institution')\n",
        encoding="utf-8",
    )
    pd.DataFrame({"control": ["Private Institution"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Standardize control field values to corresponding full names. "
            "For missing values in religious_affiliation, if the control field is Private Institution, "
            "fill religious_affiliation with Non-sectarian. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "strict_mapping_replacement_passthrough" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_strict_mapping_rejects_invented_conditional_category_fallback(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "r2['control'] = r2['control_mapping']\n"
        "r2.loc[r2['control'].isna() & (r1['control'] == 'Nonprofit'), "
        "'control'] = 'Private Institution'\n",
        encoding="utf-8",
    )
    pd.DataFrame({"control": ["Private Institution"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Standardize control field values to corresponding full names "
            "(Public->Public Institution, Private->Private Institution). Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "strict_mapping_invented_fallback_category" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_strict_mapping_rejects_unlisted_mapping_dictionary_augmentation(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text(
        "control_map = dict(zip(mapping['code'], mapping['full_name']))\n"
        "control_map['Nonprofit'] = 'Private Institution'\n"
        "r2['control'] = r2['control'].map(control_map)\n",
        encoding="utf-8",
    )
    pd.DataFrame({"control": ["Private Institution"]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Standardize control field values to corresponding full names "
            "(Public->Public Institution, Private->Private Institution). Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "strict_mapping_augmented_with_unlisted_category" in {
        issue["code"] for issue in report["blocking_issues"]
    }


def test_numeric_type_conversion_consumed_by_pivot_is_not_mapping_loss(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    output = tmp_path / "gt.csv"
    script.write_text("result.to_csv('gt.csv', index=False)\n", encoding="utf-8")
    pd.DataFrame({"beer_id": [1], "12": [3]}).to_csv(output, index=False)

    report = review_semantic_risk(
        task_objective=(
            "Convert the ounces field values to integer type, rounding down. "
            "Pivot with beer_id as row index and ounces as columns. Output file: gt.csv."
        ),
        payload=SDKProcessingPayload(),
        executable_script_path=script,
        processed_files=[str(output)],
        public_feedback={},
    ).to_dict()

    assert "mapping_replacement_source_column_missing" not in {
        issue["code"] for issue in report["blocking_issues"]
    }
