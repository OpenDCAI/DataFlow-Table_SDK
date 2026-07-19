from __future__ import annotations

from pathlib import Path

from processing_sdk_cc.internal.hygiene.code import review_generated_script


_FORBIDDEN_RUNTIME_SYMBOLS = {
    "_patch_workbook_interval_lookup_blank_upper_bound",
    "_patch_workbook_interval_next_upper_bound",
    "_inject_workbook_interval_helper",
    "_detect_workbook_interval_lookup_skips_blank_upper_bound",
    "_detect_custom_rank_sort_ascending_for_descending_task",
    "_patch_custom_rank_sort_direction",
    "_detect_append_rows_missing_derived_group_key",
    "_patch_append_rows_missing_derived_group_key",
    "_groupby_size_rename_assignment",
    "_detect_groupby_count_drops_later_sort_columns",
    "_patch_groupby_count_drops_later_sort_columns",
    "_groupby_transform_count_assignment",
    "_detect_groupby_transform_count_keeps_detail_rows",
    "_patch_groupby_transform_count_keeps_detail_rows",
    "_detect_append_groupby_agg_drops_payload_columns",
    "_patch_append_groupby_agg_drops_payload_columns",
    "_pivot_hair_reference_whitelist_vars",
    "_detect_pivot_columns_whitelisted_before_sort_all_categories",
    "_patch_pivot_columns_whitelisted_before_sort_all_categories",
    "_detect_unrequested_total_cost_rounding",
    "_patch_unrequested_total_cost_rounding",
    "_detect_latlong_swap_reorders_columns_without_swapping_values",
    "_patch_latlong_swap_reorders_columns_without_swapping_values",
    "_detect_geographic_merge_uses_ordinal_sequence_key",
    "_patch_geographic_merge_uses_ordinal_sequence_key",
    "_detect_entity_attribute_merge_uses_ordinal_sequence_key",
    "_patch_entity_attribute_merge_uses_ordinal_sequence_key",
    "_detect_priority_preserving_sequential_sort_reversed",
    "_detect_priority_preserving_sequential_sort_collapsed",
    "_detect_unrequested_acquired_spelling_normalization",
    "_task_mentions_acquired_as_source",
}

_FORBIDDEN_RUNTIME_TOKENS = {
    "workbook_interval_lookup",
    "violation_severity",
    "_severity_rank",
    "group_count",
    "price_category",
    "avg_price",
    "type1",
    "year.built",
    "neighborhood_priority",
    "latitude",
    "longitude",
    "school characteristic",
    "hair_color",
    "total_cost",
    "price_usd",
    "operating_cost",
    "aquired",
    "acquired",
    "_loc_seq",
    "_char_seq",
}


def _review(tmp_path: Path, code: str, task: str):
    script = tmp_path / "solution.py"
    script.write_text(code, encoding="utf-8")
    source = script.read_text(encoding="utf-8")
    report = review_generated_script(
        script,
        task_objective=task,
        patched_script_path=tmp_path / "solution.hygiene.py",
    )
    return report, source, script


def test_runtime_hygiene_source_has_no_historical_domain_soft_patches() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    hygiene_root = repo_root / "processing_sdk_cc" / "internal" / "hygiene"
    source_paths = sorted(hygiene_root.rglob("*.py"))
    source_paths.append(
        repo_root / "processing_sdk_cc" / "internal" / "runtime" / "hygiene_memory.py"
    )
    corpus = "\n".join(
        f"{path.name}\n{path.read_text(encoding='utf-8')}" for path in source_paths
    )
    corpus_lower = corpus.lower()

    assert not {symbol for symbol in _FORBIDDEN_RUNTIME_SYMBOLS if symbol in corpus}
    assert not {token for token in _FORBIDDEN_RUNTIME_TOKENS if token in corpus_lower}


def test_blank_interval_bound_is_not_reinterpreted_as_infinity(tmp_path: Path) -> None:
    code = """from openpyxl import load_workbook
wb = load_workbook('input.xlsx')
ws = wb.active
for r in range(2, ws.max_row + 1):
    start_v = ws[f'C{r}'].value
    end_v = ws[f'D{r}'].value
    if start_v is None or end_v is None:
        continue
"""
    report, source, script = _review(
        tmp_path,
        code,
        "Look up a value between the Start and End columns in the workbook range table.",
    )

    assert "workbook_interval_lookup_skips_blank_upper_bound" not in {
        issue.code for issue in report.issues
    }
    assert report.patched is False
    assert script.read_text(encoding="utf-8") == source
    assert "float('inf')" not in source


def test_literal_severity_fields_do_not_trigger_sort_mutation(tmp_path: Path) -> None:
    code = """import pandas as pd
df = pd.DataFrame({'id': [1], 'violation_severity': ['high'], '_severity_rank': [3]})
out = df.sort_values(['id', '_severity_rank'], ascending=[True, True])
out.to_csv('gt.csv', index=False)
"""
    report, source, script = _review(
        tmp_path,
        code,
        "Sort id ascending and violation_severity descending, then write gt.csv.",
    )

    assert "custom_rank_sort_ascending_for_descending_task" not in {
        issue.code for issue in report.issues
    }
    assert report.patched is False
    assert script.read_text(encoding="utf-8") == source
    assert "ascending=[True, True]" in source


def test_historical_domain_layouts_do_not_trigger_hygiene_mutation(tmp_path: Path) -> None:
    code = """import pandas as pd
df = pd.DataFrame(columns=['Year.Built', 'neighborhood_priority', 'latitude', 'longitude', 'hair_color'])
out = df.sort_values(['Year.Built', 'neighborhood_priority'], ascending=[False, True])
out.to_csv('gt.csv', index=False)
"""
    report, source, script = _review(
        tmp_path,
        code,
        "Sort the table while retaining its public latitude, longitude, school, and hair fields.",
    )

    domain_codes = {
        "geographic_merge_uses_ordinal_sequence_key",
        "entity_attribute_merge_uses_ordinal_sequence_key",
        "latlong_swap_reorders_columns_without_swapping_values",
        "pivot_columns_whitelisted_before_sort_all_categories",
        "priority_preserving_sequential_sort_reversed",
        "priority_preserving_sequential_sort_collapsed",
    }
    assert domain_codes.isdisjoint({issue.code for issue in report.issues})
    assert report.patched is False
    assert script.read_text(encoding="utf-8") == source


def test_general_syntax_hygiene_still_repairs_invalid_openpyxl_import(tmp_path: Path) -> None:
    report, _, _ = _review(
        tmp_path,
        "from openpyxl.styles import copy\nvalue = copy(source)\n",
        "Copy a public cell style to the target cell.",
    )

    issue = next(item for item in report.issues if item.code == "invalid_openpyxl_styles_copy_import")
    assert issue.patch_applied is True
    assert report.patched is True
    patched = Path(report.patched_script_path or "").read_text(encoding="utf-8")
    assert "from copy import copy" in patched


def test_general_path_hygiene_removes_self_basename_join(tmp_path: Path) -> None:
    report, _, _ = _review(
        tmp_path,
        "import os\nsrc = os.path.join(args.input, os.path.basename(args.input))\n",
        "Read the public workbook from the input path.",
    )

    issue = next(item for item in report.issues if item.code == "input_path_joined_with_own_basename")
    assert issue.patch_applied is True
    patched = Path(report.patched_script_path or "").read_text(encoding="utf-8")
    assert "src = args.input" in patched


def test_general_chart_hygiene_repairs_openpyxl_axis_crosses_value(tmp_path: Path) -> None:
    report, _, _ = _review(
        tmp_path,
        "chart.x_axis.crosses = 'auto'\n",
        "Add a line chart to the public workbook.",
    )

    issue = next(item for item in report.issues if item.code == "openpyxl_axis_crosses_auto_value")
    assert issue.patch_applied is True
    patched = Path(report.patched_script_path or "").read_text(encoding="utf-8")
    assert "chart.x_axis.crosses = 'autoZero'" in patched
