# Parallel Round 1: rit offline attribution 汇总

**路径来源（主仓）**
- v8: C:\Users\56279\Desktop\pku_internship\pku_internship\DataFlow-Table_SDK\processing_sdk_cc\runs\incremental_v8_all120b_rpm150_rit90_20260719
- v10: C:\Users\56279\Desktop\pku_internship\pku_internship\DataFlow-Table_SDK\processing_sdk_cc\runs\incremental_v10_generalfix_bucket25_20260719
- v11: C:\Users\56279\Desktop\pku_internship\pku_internship\DataFlow-Table_SDK\processing_sdk_cc\runs\incremental_v11_schema_projection10_20260719

## 1) 三轮汇总（按任务数）

| run | task_count | offline_success | runtime_success | C->C | C->W | W->C | W->W |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| v8 | 90 | 23 | 24 | 14 | 9 | 10 | 57 |
| v10 | 25 | 8 | 18 | 5 | 3 | 13 | 4 |
| v11 | 10 | 3 | 5 | 1 | 2 | 4 | 3 |

> provider/timeout 分离：三轮 attempt-level 均为 provider_error=0、provider_timeout=0、task_wall_timeout=0。

| run | attempt_count | provider_error_attempt_count | provider_timeout_attempt_count | task_wall_timeout_attempt_count |
| --- | ---: | ---: | ---: | ---: |
| v8 | 90 | 0 | 0 | 0 |
| v10 | 71 | 0 | 0 | 0 |
| v11 | 29 | 0 | 0 | 0 |

## 2) task id × 离线 Gold → 运行 状态迁移

| task_id | v8(离线->运行) | v10(离线->运行) | v11(离线->运行) |
| --- | --- | --- | --- |
| T001 | W->W | - | - |
| T002 | C->W | C->C | - |
| T003 | W->C | W->C | - |
| T004 | C->C | - | - |
| T005 | W->C | W->C | - |
| T006 | W->W | - | - |
| T007 | W->W | - | - |
| T008 | W->W | - | - |
| T009 | C->C | - | - |
| T010 | W->C | - | - |
| T011 | W->W | - | - |
| T012 | W->W | W->C | - |
| T013 | C->C | - | - |
| T014 | W->W | - | - |
| T015 | C->C | - | - |
| T016 | C->W | C->W | - |
| T017 | W->W | - | - |
| T018 | W->W | - | - |
| T019 | C->W | - | - |
| T020 | W->W | - | - |
| T021 | W->W | - | - |
| T022 | W->C | - | - |
| T023 | W->W | W->W | - |
| T024 | C->C | - | - |
| T025 | W->W | W->C | W->C |
| T026 | W->W | - | - |
| T027 | W->W | - | - |
| T028 | W->W | - | - |
| T029 | W->W | - | - |
| T030 | C->C | - | - |
| T031 | C->C | - | - |
| T032 | W->W | - | - |
| T033 | W->W | - | - |
| T034 | W->W | - | - |
| T035 | W->W | W->C | - |
| T036 | W->W | - | - |
| T037 | W->W | W->W | W->W |
| T038 | W->W | - | - |
| T039 | W->W | - | - |
| T040 | C->C | - | - |
| T041 | W->W | - | - |
| T042 | W->W | W->C | - |
| T043 | C->C | W->W | W->C |
| T044 | W->W | - | - |
| T045 | W->W | - | - |
| T046 | W->W | - | - |
| T047 | W->W | W->C | - |
| T048 | C->W | C->W | C->W |
| T049 | C->C | - | - |
| T050 | W->W | - | - |
| T051 | W->W | - | - |
| T052 | C->C | - | - |
| T053 | W->W | W->C | - |
| T054 | W->W | C->C | W->W |
| T055 | C->C | C->C | W->C |
| T056 | W->W | - | - |
| T057 | C->W | C->W | C->W |
| T058 | W->C | - | - |
| T059 | W->W | - | - |
| T060 | W->C | W->C | - |
| T061 | W->W | C->C | W->W |
| T062 | W->W | - | - |
| T063 | W->C | - | - |
| T064 | C->W | - | - |
| T065 | W->W | - | - |
| T066 | W->W | W->W | - |
| T067 | W->W | - | - |
| T068 | W->W | - | - |
| T069 | W->W | - | - |
| T070 | W->W | W->C | - |
| T071 | W->C | - | - |
| T072 | W->W | - | - |
| T073 | W->W | - | - |
| T074 | C->C | W->C | W->C |
| T075 | W->W | - | - |
| T076 | W->W | - | - |
| T077 | W->W | - | - |
| T078 | C->C | - | - |
| T079 | W->W | - | - |
| T080 | W->W | - | - |
| T081 | W->W | - | - |
| T082 | W->W | - | - |
| T083 | W->W | - | - |
| T084 | C->W | - | - |
| T085 | C->W | - | - |
| T086 | W->W | W->C | - |
| T087 | W->C | W->C | - |
| T088 | C->W | C->C | C->C |
| T089 | W->C | - | - |
| T090 | W->W | - | - |

## 3) 重点任务族

- **T043（v8/v10/v11）**：v8=C->C，v10=W->W，v11=W->C
- **T074（v8/v10/v11）**：v8=C->C，v10=W->C，v11=W->C（与 v8 对比出现回退风险）
- **T054（v8/v10/v11）**：v8=W->W，v10=C->C，v11=W->W（改善后回退）
- **T061（v8/v10/v11）**：v8=W->W，v10=C->C，v11=W->W（改善后回退）
- v11 的 3 个 Gold 正确任务为 T048、T057、T088；其中 T088 同时通过运行态检查，T048/T057 被运行态拒绝。
- v11 的 5 个运行态通过任务为 T025、T043、T055、T074、T088；其中仅 T088 与 Gold 一致，再次说明运行态通过率不能代替离线正确率。

## 4) 失败族聚类：脚本 / IR / 执行报告

### 4.1 任务层 failure families（observation_summary）

### v8
| family | count |
| --- | ---: |
| code_writer_output | 18 |
| groupby | 22 |
| join | 64 |
| null_semantics | 64 |
| numeric_transform | 13 |
| pivot | 65 |
| schema_projection | 11 |
| sort | 2 |
| style | 2 |

### v10
| family | count |
| --- | ---: |
| code_writer_output | 13 |
| groupby | 17 |
| join | 40 |
| null_semantics | 41 |
| numeric_transform | 3 |
| pivot | 42 |
| schema_projection | 10 |
| sort | 1 |
| style | 1 |

### v11
| family | count |
| --- | ---: |
| code_writer_output | 4 |
| groupby | 4 |
| join | 22 |
| null_semantics | 22 |
| numeric_transform | 4 |
| pivot | 22 |
| schema_projection | 8 |
| sort | 2 |

### 4.2 通用层面聚类（失败任务，按 issue code）

### v8
- 脚本层 issue
| issue_code | count |
| --- | ---: |
| canonical_overlap_source_not_bound | 2 |
| concat_without_unique_columns_guard | 21 |
| count_pivot_missing_zero_fill | 1 |
| derive_fragment_unrequested_preprocessing | 1 |
| empty_solution_script | 1 |
| formatted_series_concat_emits_missing_literals | 8 |
| leading_stable_sort_before_preserved_prior_sort | 5 |
| literal_escaped_newlines_in_script | 1 |
| mapping_merge_helper_column_leak | 16 |
| mapping_merge_on_left_key_missing_from_right | 1 |
| merge_on_includes_right_payload_key_missing_from_left | 1 |
| merge_overlap_base_reference_after_suffixing | 1 |
| merge_suffix_reference_on_unsuffixed_column | 2 |
| missing_model_operation_plan | 1 |
| model_plan_missing_critical_operator | 5 |
| multi_metric_groupby_pivot_drops_non_pivot_metrics | 2 |
| nonpositive_anomaly_mean_includes_anomalies | 1 |
| optimizer_script_syntax_error | 3 |
| outlier_replacement_stat_includes_anomalies | 1 |
| overstrict_entity_preserving_row_count_assertion | 16 |
| paired_default_fields_use_separate_missing_masks | 1 |
| pandas_chained_fillna_inplace | 2 |
| script_join_keys_violate_public_ir | 19 |
| script_join_type_violates_public_ir | 1 |
| script_missing_critical_ir_operator | 9 |
| split_expand_second_column_without_padding | 14 |
| split_source_column_retained_in_final_projection | 2 |
| strict_mapping_transform_should_not_passthrough | 8 |
| unguarded_high_cardinality_merge | 10 |
- IR 层 issue
| issue_code | count |
| --- | ---: |
| canonical_overlap_source_not_bound | 2 |
| derive_fragment_unrequested_preprocessing | 1 |
| missing_model_operation_plan | 1 |
| model_plan_missing_critical_operator | 5 |
| optimizer_script_syntax_error | 3 |
| script_join_keys_violate_public_ir | 19 |
| script_join_type_violates_public_ir | 1 |
| script_missing_critical_ir_operator | 9 |
| unguarded_high_cardinality_merge | 10 |
- 执行层 returncode
| returncode | count |
| --- | ---: |
| returncode=0 | 30 |
| returncode=1 | 12 |
| returncode=2 | 24 |

### v10
- 脚本层 issue
| issue_code | count |
| --- | ---: |
| append_groupby_agg_drops_payload_columns | 1 |
| canonical_overlap_source_not_bound | 1 |
| concat_without_unique_columns_guard | 5 |
| mandatory_execution_route_not_lowered | 1 |
| merge_suffix_reference_on_unsuffixed_column | 1 |
| raw_input_merge_without_overlap_projection | 1 |
| script_join_keys_violate_public_ir | 2 |
| split_expand_second_column_without_padding | 1 |
| strict_mapping_transform_should_not_passthrough | 1 |
| unguarded_high_cardinality_merge | 1 |
| unrequested_groupby_sort_false_for_public_pivot_summary | 1 |
- IR 层 issue
| issue_code | count |
| --- | ---: |
| canonical_overlap_source_not_bound | 1 |
| mandatory_execution_route_not_lowered | 1 |
| script_join_keys_violate_public_ir | 2 |
| unguarded_high_cardinality_merge | 1 |
- 执行层 returncode
| returncode | count |
| --- | ---: |
| returncode=0 | 3 |
| returncode=2 | 4 |

### v11
- 脚本层 issue
| issue_code | count |
| --- | ---: |
| concat_without_unique_columns_guard | 2 |
| literal_mapping_helper_strips_unmatched_values | 1 |
| mapping_merge_helper_column_leak | 2 |
| script_join_keys_violate_public_ir | 2 |
| split_expand_second_column_without_padding | 2 |
| strict_mapping_transform_should_not_passthrough | 2 |
| unguarded_high_cardinality_merge | 1 |
| unrequested_groupby_sort_false_for_public_pivot_summary | 1 |
- IR 层 issue
| issue_code | count |
| --- | ---: |
| script_join_keys_violate_public_ir | 2 |
| unguarded_high_cardinality_merge | 1 |
- 执行层 returncode
| returncode | count |
| --- | ---: |
| returncode=0 | 4 |
| returncode=2 | 1 |

## 5) 通用可泛化改进（非 task-specific runtime patch）

- 将以下脚本规则提升为通用 hygiene 规则（多轮高频）：`concat_without_unique_columns_guard`、`mapping_merge_helper_column_leak`、`overstrict_entity_preserving_row_count_assertion`、`split_expand_second_column_without_padding`。
- 在 IR 一致性闸门中强化：`script_join_keys_violate_public_ir`、`script_missing_critical_ir_operator`、`model_plan_missing_critical_operator`，并与脚本静态错误联动退回。
- schema_projection / pivot 统一约束：对于 `groupby/pivot` 与 `schema_projection` 家族新增“输出列保留”与“join key 对齐”前置检测。
- 执行层将 `returncode=2`（脚本转换类）与 `returncode=1`（运行时类）分桶，并建立复用修复模板，减少单任务修复次数。
- 当前三轮 provider 指标为 0，问题主因集中在脚本生成与 IR 对齐；建议将优先级集中在生成规则泛化，而非 task 特定 runtime 补丁。

## 6) Round 1 clean baseline 与 SSA 复测

| run | cohort | first-attempt Gold | retry-union Gold | runtime_success | unresolved infra |
| --- | ---: | ---: | ---: | ---: | ---: |
| clean baseline | 90 | 15 | 20 | 53 | 0 |
| SSA/latest-version bucket | 10 | 3 | 3 | 4 | 0 |

SSA 十题桶为 T025、T037、T043、T048、T054、T055、T057、T061、T074、T088。与 clean baseline 的同一批任务相比：

- 保持正确：T048、T088。
- W->C：T074。
- C->W：T057。
- 其余六题仍错，十题总分保持 3/10。

T074 又进行了三次相同配置的一次性在线复测，结果为 2 次正确、1 次错误，三次均无 provider、task timeout 或 scorer 故障。结论暂记为“SSA 绑定对该失败模式有收益，但生成稳定性不足”；需要在更大混合桶和完整 RIT90 上确认净收益。
