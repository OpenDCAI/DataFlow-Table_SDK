def _patch_column_position_swap_reorders_columns_only(code: str) -> str:
    contextual_assignment_pattern = re.compile(
        r"(?P<prefix>cols\s*\[[^\]]+\]\s*,\s*cols\s*\[[^\]]+\]\s*=\s*cols\s*\[[^\]]+\]\s*,\s*cols\s*\[[^\]]+\][\s\S]{0,800}?)(?P<indent>[ \t]+)(?P<frame>[A-Za-z_]\w*)\s*=\s*(?P=frame)\s*\[\s*cols\s*\]",
        flags=re.IGNORECASE,
    )
    updated = contextual_assignment_pattern.sub(
        lambda match: f"{match.group('prefix')}{match.group('indent')}{match.group('frame')}.columns = cols",
        code,
        count=1,
    )
    if updated != code:
        return updated

    pattern = re.compile(
        r"(?P<indent>[ \t]+)return\s+df\s*(?:\[\s*cols\s*\]|\.loc\s*\[\s*:\s*,\s*cols\s*\])",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        return f"{indent}out = df.copy()\n{indent}out.columns = cols\n{indent}return out"

    return pattern.sub(_replace, code, count=1)

def review_generated_script(
    script_path: str | Path,
    *,
    raw_paths: list[str | Path] | None = None,
    task_objective: str = "",
    patched_script_path: str | Path | None = None,
) -> CodeHygieneReport:
    script_path = Path(script_path)
    original_code = script_path.read_text(encoding="utf-8")
    code = original_code
    report = CodeHygieneReport(original_sha256=_sha256_text(original_code), patched_sha256=_sha256_text(original_code))
    issues: list[CodeHygieneIssue] = []
    fenced_issues = _detect_markdown_fenced_python_script(code)
    issues.extend(fenced_issues)
    if fenced_issues:
        code = _patch_markdown_fenced_python_script(code)
    issues.extend(_detect_literal_escaped_newlines(code))
    issues.extend(_detect_escaped_quote_tokens_in_script(code))
    issues.extend(_detect_public_new_literal_case_mismatch(code, task_objective))
    issues.extend(_detect_workbook_interval_lookup_skips_blank_upper_bound(code, task_objective))
    issues.extend(_detect_malformed_rename_columns_missing_brace(code))
    issues.extend(_detect_malformed_pd_concat_list_missing_bracket(code))
    issues.extend(_detect_malformed_merge_keyword_self_alias(code))
    issues.extend(_detect_empty_string_path_split_or_replace(code))
    issues.extend(_detect_openpyxl_alignment_reading_order_keyword(code))
    issues.extend(_detect_forward_slash_basename_for_cli_input(code))
    issues.extend(_detect_generated_workbook_self_assertions(code))
    issues.extend(_detect_argparse_nargs_plus_missing_quotes(code))
    issues.extend(_detect_openpyxl_font_optional_attr_missing(code))
    issues.extend(_detect_openpyxl_style_proxy_self_assignment(code))
    issues.extend(_detect_excel_formula_format_row_brace_collision(code))
    issues.extend(_detect_openpyxl_merged_cell_value_write(code))
    issues.extend(_detect_current_frame_set_none_before_later_use(code))
    issues.extend(_detect_invalid_merge_placeholder_before_rebuild(code))
    issues.extend(_detect_pandas_method_missing_dot_after_subscript(code))
    issues.extend(_detect_duplicate_helper_key_in_payload_list(code))
    issues.extend(_detect_inline_right_payload_excludes_merge_keys(code))
    issues.extend(_detect_drop_before_rename_source_column(code))
    issues.extend(_detect_geographic_merge_uses_ordinal_sequence_key(code, task_objective))
    issues.extend(_detect_entity_attribute_merge_uses_ordinal_sequence_key(code, task_objective))
    issues.extend(_detect_aggregation_output_columns_missing_stat_suffix(code, task_objective))
    issues.extend(_detect_pivot_columns_whitelisted_before_sort_all_categories(code, task_objective))
    issues.extend(_detect_unrequested_total_cost_rounding(code, task_objective))
    issues.extend(_detect_unrequested_percent_strip_before_non_numeric_zero(code, task_objective))
    issues.extend(_detect_unrequested_groupby_sort_false_for_public_pivot_summary(code, task_objective))
    if is_hygiene_memory_rule_enabled("string_array_where_with_mapped_nonstring_fill"):
        issues.extend(_detect_string_array_where_with_mapped_nonstring_fill(code))
    issues.extend(_detect_latlong_swap_reorders_columns_without_swapping_values(code, task_objective))
    issues.extend(_detect_escaped_regex_tokens(code))
    issues.extend(_detect_right_payload_missing_join_keys(code))
    issues.extend(_detect_right_payload_alias_drops_later_merge_key(code))
    issues.extend(_detect_generic_key_helper_on_missing_columns(code, raw_paths))
    issues.extend(_detect_anchor_key_overwrite_risk(code))
    issues.extend(_detect_outlier_stat_includes_anomalies(code, task_objective))
    issues.extend(_detect_nonpositive_anomaly_mean_includes_anomalies(code, task_objective))
    issues.extend(_detect_split_source_column_retained(code, task_objective))
    issues.extend(_detect_unrequested_stable_sort_kind(code, task_objective))
    issues.extend(_detect_leading_stable_sort_before_preserved_prior_sort(code, task_objective))
    issues.extend(_detect_missing_stable_sort_for_preserved_prior_sort(code, task_objective))
    issues.extend(_detect_priority_preserving_sequential_sort_reversed(code, task_objective))
    issues.extend(_detect_unrequested_acquired_spelling_normalization(code, task_objective))
    issues.extend(_detect_unrequested_population_zscore_ddof(code, task_objective))
    issues.extend(_detect_pivot_index_name_dropped_before_downstream_key_use(code))
    issues.extend(_detect_groupby_first_representative_for_required_output_key(code, task_objective))
    issues.extend(_detect_overstrict_missing_threshold_lookup_assertion(code, task_objective))
    issues.extend(_detect_cross_dataframe_groupby_transform_assignment(code))
    issues.extend(_detect_dataframe_split_result_unpacked_as_series(code))
    issues.extend(_detect_split_expand_second_column_without_padding(code, task_objective))
    issues.extend(_detect_last_first_name_split_order_reversed(code, task_objective))
    issues.extend(_detect_split_identifier_numeric_cast_before_sort(code, task_objective))
    issues.extend(_detect_left_payload_merge_without_right_projection(code, task_objective))
    issues.extend(_detect_deprecated_to_datetime_infer_datetime_format(code))
    issues.extend(_detect_concat_readds_existing_columns(code))
    issues.extend(_detect_later_anchor_missing_earlier_source_columns(code, raw_paths))
    issues.extend(_detect_masked_float_assignment_requires_dtype_upcast(code))
    issues.extend(_detect_reversed_public_source_merge_order(code, raw_paths))
    issues.extend(_detect_mapping_merge_helper_column_leak(code))
    issues.extend(_detect_nonunique_duplicate_payload_merge(code, raw_paths))
    issues.extend(_detect_categorical_unknown_missing_values_not_filled(code, task_objective))
    issues.extend(_detect_custom_rank_sort_ascending_for_descending_task(code, task_objective))
    issues.extend(_detect_concat_without_unique_columns_guard(code))
    issues.extend(_detect_raw_input_merge_without_overlap_projection(code, raw_paths))
    issues.extend(_detect_merge_on_right_payload_key(code, raw_paths))
    if is_hygiene_memory_rule_enabled("mapping_merge_on_left_key_missing_from_right"):
        issues.extend(_detect_mapping_merge_on_left_key_missing_from_right(code, raw_paths))
    if is_hygiene_memory_rule_enabled("public_composite_entity_match_full_key"):
        issues.extend(_detect_public_composite_entity_match_single_key(code, task_objective, raw_paths))
    if is_hygiene_memory_rule_enabled("public_entity_match_inner_join_default"):
        issues.extend(_detect_public_entity_match_left_join(code, task_objective))
    if is_hygiene_memory_rule_enabled("append_rows_preserve_derived_group_key"):
        issues.extend(_detect_append_rows_missing_derived_group_key(code, task_objective))
    if is_hygiene_memory_rule_enabled("groupby_count_preserve_later_columns"):
        issues.extend(_detect_groupby_count_drops_later_sort_columns(code, task_objective))
        issues.extend(_detect_append_groupby_agg_drops_payload_columns(code, task_objective))
    issues.extend(_detect_payload_column_add_inner_join(code, task_objective))
    issues.extend(_detect_strict_mapping_transform_passthrough(code, task_objective))
    if is_hygiene_memory_rule_enabled("mapping_payload_join_uses_source_key_after_transform"):
        issues.extend(_detect_mapping_payload_join_uses_source_key_after_transform(code))
    issues.extend(_detect_column_position_swap_reorders_columns_only(code, task_objective))
    issues.extend(_detect_merge_suffix_reference_on_unsuffixed_columns(code, raw_paths))
    issues.extend(_detect_merge_overlap_base_reference_after_suffixing(code, raw_paths))
    if is_hygiene_memory_rule_enabled("merge_overlap_payload_used_as_unsuffixed_later_key"):
        issues.extend(_detect_merge_overlap_payload_used_as_unsuffixed_later_key(code, raw_paths))
    if is_hygiene_memory_rule_enabled("multi_metric_groupby_pivot_drops_non_pivot_metrics"):
        issues.extend(_detect_multi_metric_groupby_pivot_drops_non_pivot_metrics(code, task_objective, raw_paths))
    issues.extend(_detect_overstrict_entity_preserving_row_count_assertion(code))
    issues.extend(_detect_left_join_right_dedup_without_public_contract(code, task_objective))
    issues.extend(_detect_pandas_index_aligned_sort_self_check(code))
    issues.extend(_detect_missing_sort_before_monotonic_assertion(code, task_objective))
    issues.extend(_detect_missing_isin_filter_parenthesis(code))
    issues.extend(_detect_pandas_chained_fillna_inplace(code))

    patched = _apply_safe_patches(original_code, issues)
    report.issues = issues
    if patched != original_code:
        target = Path(patched_script_path) if patched_script_path else script_path.with_name(script_path.stem + ".hygiene_patched.py")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(patched, encoding="utf-8", newline="\n")
        report.patched = True
        report.patched_script_path = str(target)
        report.patched_sha256 = _sha256_text(patched)
    report.valid = not report.unresolved_blocking_issues
    return report
