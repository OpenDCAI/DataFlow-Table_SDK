from __future__ import annotations

from pathlib import Path

from processing_sdk_cc.internal.hygiene.code import review_generated_script
from processing_sdk_cc.internal.hygiene.code.loader import namespace

_detect_public_entity_match_left_join = namespace()["_detect_public_entity_match_left_join"]


def test_entity_match_hygiene_does_not_innerize_fill_update_left_join() -> None:
    task = (
        "Match rows by aqs_site_id and date, fill missing site_latitude/site_longitude, "
        "and update cbsa_name/csa_name from lookup tables."
    )
    code = "\n".join(
        [
            "r1 = input1.merge(input2, on=['aqs_site_id', 'date'], how='inner')",
            "r2 = r1.merge(",
            "    input3[['aqs_site_id', 'site_latitude', 'site_longitude']],",
            "    on='aqs_site_id', how='left', suffixes=('', '_fill')",
            ")",
            "r3 = r2.merge(",
            "    input6[['aqs_site_id', 'date', 'cbsa_name', 'csa_name']],",
            "    on=['aqs_site_id', 'date'], how='left', suffixes=('', '_new')",
            ")",
            "r4 = r3.merge(",
            "    input4[['date', 'aqs_site_id', 'daily_aqi_value']],",
            "    on=['date', 'aqs_site_id'], how='left', suffixes=('', '_i4')",
            ")",
            "r4['daily_aqi_value'] = r4['daily_aqi_value'].fillna(r4['daily_aqi_value_i4'])",
        ]
    )

    issues = _detect_public_entity_match_left_join(code, task)

    assert issues == []


def test_left_retention_inner_merge_is_patched_to_left_join(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        """
import pandas as pd

def main():
    input1 = pd.DataFrame()
    input2 = pd.DataFrame()
    r1 = pd.merge(input1, input2, on=['aqs_site_id', 'date', 'poc'], how='inner')
    return r1
""".lstrip(),
        encoding="utf-8",
    )
    task = "Merge input1 and input2, retaining all rows from input1 and adding columns from input2."

    report = review_generated_script(script, task_objective=task, patched_script_path=tmp_path / "solution.hygiene.py")
    patched = Path(report.patched_script_path or "").read_text(encoding="utf-8")

    assert "inner_merge_loses_left_rows_under_left_retention_language" in {issue.code for issue in report.issues}
    assert "how='left'" in patched


def test_left_retention_hygiene_does_not_treat_all_columns_as_all_rows(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        """
import pandas as pd

def main():
    input1 = pd.DataFrame()
    input2 = pd.DataFrame()
    r1 = pd.merge(input1, input2, on=['aqs_site_id', 'date', 'poc'], how='inner')
    return r1
""".lstrip(),
        encoding="utf-8",
    )
    task = (
        "Based on aqs_site_id, date, and poc fields, match rows in input1 and input2, "
        "merge them into one table, retaining all columns from input1 and all columns from input2 except the key columns."
    )

    report = review_generated_script(script, task_objective=task, patched_script_path=tmp_path / "solution.hygiene.py")

    assert "inner_merge_loses_left_rows_under_left_retention_language" not in {issue.code for issue in report.issues}


def test_left_retention_inner_merge_patch_respects_matched_only_deny_terms(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        """
import pandas as pd

def main():
    input1 = pd.DataFrame()
    input2 = pd.DataFrame()
    r1 = pd.merge(input1, input2, on=['id'], how='inner')
    return r1
""".lstrip(),
        encoding="utf-8",
    )
    task = "Keep only matched rows from input1 and input2 using an inner join."

    report = review_generated_script(script, task_objective=task, patched_script_path=tmp_path / "solution.hygiene.py")

    assert "inner_merge_loses_left_rows_under_left_retention_language" not in {issue.code for issue in report.issues}


def test_entity_match_hygiene_still_flags_plain_matched_result_left_join() -> None:
    task = "Find matched result rows for the same entity using country and year."
    code = "result = left.merge(right, on=['country', 'year'], how='left')"

    issues = _detect_public_entity_match_left_join(code, task)

    assert [issue.code for issue in issues] == ["public_entity_match_written_as_left_join"]


def test_entity_match_hygiene_defers_to_left_retention_columns_contract() -> None:
    task = (
        "Based on id, match rows in input1 and input2 that refer to the same record, "
        "merge them into one table, retaining all columns from input1 and all columns from input2 except keys."
    )
    code = "result = input1.merge(input2, on='id', how='left')"

    issues = _detect_public_entity_match_left_join(code, task)

    assert issues == []
