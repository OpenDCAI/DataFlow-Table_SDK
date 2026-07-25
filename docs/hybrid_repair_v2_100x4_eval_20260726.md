# Hybrid + Repair v2 最新版 100x4 正式评测

## 1. 评测目的

本次评测验证正式 SDK 项目最新取数代码在 HDR-Bench 上的完整表现。
此前已有一版 Hybrid `100x4`，但其运行时间早于 evidence-driven Repair v2、
自动候选提交和最新观测字段，因此不能代表当前代码。

本次被测 commit：

```text
86831c23b188cf71c4f6e038625e5a30b16fe25d
```

取数系统代码来自 `DataFlow-Table_SDK`，HDR-Bench 数据只读加载自旧项目保留的
`hdrbench_full150_v1` 目录。没有修改 benchmark、gold、datasource 构造或评分逻辑。

## 2. 实验设置

| 项目 | 设置 |
| --- | --- |
| Pipeline | Hybrid Direct + evidence-driven Repair v2 |
| Direct model | GLM-4-Flash |
| Repair orchestration | Claude Agent SDK，通过本地协议代理调用 GLM-4-Flash |
| Dataset | `hdrbench_full150_v1` |
| Cases | 排序后的前 100 个 case |
| Levels | `l0,l1,l2,l3` |
| Variant | A |
| Tasks | `100 x 4 = 400` |
| Direct attempts | 1 |
| Repair mode | `evidence_v2` |
| Auto candidate submission | 开启 |
| High-risk gate | 关闭，仅记录风险 |
| Semantic judge | 关闭 |
| Column mapping hints | 关闭 |
| l3 datasource | full-view 目录扫描，包含干扰文件 |
| l3 registry/top-k | 均关闭 |
| Case timeout | 180 秒 |
| Case delay | 1 秒 |
| SQL result cache | 未使用 |
| Native/benchmark fallback | 未使用 |

正式运行前使用完全相同口径完成 `1x4` smoke：

- 执行成功：4/4
- Exact match：3/4
- HTTP/MCP/认证错误：0

正式结果目录：

```text
HDRBench-Exp-Results/extraction_sdk/
glm_flash_latest_hybrid_repair_v2_100x4_20260726/
```

## 3. 总体结果

| 指标 | 最新 Repair v2 |
| --- | ---: |
| Tasks | 400 |
| 执行成功 | 322/400 (80.50%) |
| Exact match | 173/400 (43.25%) |
| 平均时延 | 15.46s |
| P50 | 8.49s |
| P90 | 40.82s |
| Input tokens | 1,636,401 |
| Output tokens | 123,717 |
| Total tokens | 1,760,118 |
| HTTP errors | 1 |
| Case timeout | 0 |
| GLM-4-Flash 当前费用 | $0 |
| GPT-4.1 价格敏感性 | 约 $4.26 |

结果类型：

| 类型 | 数量 |
| --- | ---: |
| `exact_match` | 173 |
| `row_count_mismatch` | 91 |
| `partial_match` | 58 |
| `result_empty` | 78 |

按任务记录时延求和约 103.1 分钟；再加 400 次 1 秒 case delay，完整命令墙钟时间约
110 分钟。

## 4. 分难度结果

| Level | 执行成功 | Exact | Avg | P50 | P90 | Tokens | HTTP error |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| l0 | 93% | 75% | 9.92s | 7.87s | 13.74s | 173,788 | 0 |
| l1 | 93% | 72% | 10.16s | 7.35s | 13.09s | 193,156 | 0 |
| l2 | 87% | 24% | 10.19s | 7.32s | 27.47s | 296,293 | 0 |
| l3 | 49% | 2% | 31.57s | 26.27s | 58.71s | 1,096,881 | 1 |

l0/l1 仍保持接近，说明这两个 clean-schema level 的输入和 pipeline 表现稳定。
l2 的主要错误是非空但语义错误的 row-count/partial mismatch。l3 的 full-view
干扰进一步放大 datasource 选择、脏列绑定和多跳 join 问题。

## 5. 与旧 Hybrid 100x4 对比

旧结果来自 `hybrid_production_100x4_eval_20260725.md`。

| 指标 | 旧 Hybrid | 最新 Repair v2 | 变化 |
| --- | ---: | ---: | ---: |
| 执行成功 | 73.25% | 80.50% | +7.25 points |
| Exact | 42.00% | 43.25% | +1.25 points |
| Avg | 23.27s | 15.46s | -33.6% |
| P50 | 10.72s | 8.49s | -20.8% |
| P90 | 48.69s | 40.82s | -16.2% |
| Total tokens | 10,688,373 | 1,760,118 | -83.5% |
| HTTP errors | 23 | 1 | -22 |
| Case timeout | 6 | 0 | -6 |
| Repair exact recovery | 6/112 (5.36%) | 14/125 (11.20%) | +5.84 points |

分难度 exact：

| Level | 旧 Hybrid | 最新 Repair v2 | 变化 |
| --- | ---: | ---: | ---: |
| l0 | 72% | 75% | +3 |
| l1 | 70% | 72% | +2 |
| l2 | 25% | 24% | -1 |
| l3 | 1% | 2% | +1 |

最新版整体同时提高了准确率和执行成功率，并显著降低了时延与 token。l2 的 1 case
下降属于需要关注的小幅质量波动，不能宣称所有 level 都提升。

旧实验 l3 受到 23 次 HTTP error 和 6 次 timeout 污染；本次只有一个可恢复 HTTP
500，且没有 timeout，因此本次结果更能代表 pipeline 本身。

## 6. Direct 与 Repair 贡献

| 最终 phase | Tasks | 执行成功 | Exact | Avg | Tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Direct | 275 | 275 | 159 | 7.91s | 417,884 |
| Repair | 47 | 47 | 14 | 13.69s | 172,871 |
| 无可接受结果 | 78 | 0 | 0 | 43.15s | 1,169,363 |

共有 125/400 (31.25%) 任务触发 Repair：

- 47/125 (37.6%) 恢复为可接受的非空结果。
- 14/125 (11.2%) 恢复为 exact。
- 78/125 (62.4%) 最终仍无可接受结果。
- 未触发 Repair 的 275 个任务平均 7.91 秒。
- 触发 Repair 的 125 个任务平均 32.07 秒。

Repair input tokens 为 941,550，占全部 input tokens 的 57.53%。旧版 Repair input
tokens 为 9,356,218；Repair v2 在该项下降约 89.9%。

按恢复来源：

| 来源 | 可接受结果 | Exact |
| --- | ---: | ---: |
| 安全机械修复 | 6 | 6 |
| 确定性 evidence candidate | 34 | 5 |
| Claude free repair | 7 | 3 |
| 未恢复 | 78 | 0 |

机械修复规模小但可靠。确定性 candidate 明显提高执行恢复率，但很多候选仍是语义错误。
Claude free repair 只有少数成功结果，同时产生大量失败 submission，仍不是稳定主力。

## 7. 按错误类型分析 Repair

| Failure class | 触发 | 可接受 | Exact |
| --- | ---: | ---: | ---: |
| `empty_result` | 42 | 12 | 0 |
| `column_provider_mismatch` | 34 | 15 | 8 |
| `weak_join_path` | 19 | 5 | 1 |
| `missing_output_contract` | 11 | 5 | 4 |
| `ambiguous_column_binding` | 8 | 4 | 1 |
| `type_mismatch` | 7 | 6 | 0 |
| `syntax_or_binding` | 4 | 0 | 0 |

结论：

- `column_provider_mismatch` 和 `missing_output_contract` 是当前最有效的 Repair 类别。
- `empty_result` 和 `type_mismatch` 可以恢复执行，但本次没有贡献 exact。
- `weak_join_path` 仍然较弱，尤其无法解决 l3 多跳 join。
- `syntax_or_binding` 既没有恢复执行，也没有贡献质量。

工具共调用 394 次，其中 `submit_repair` 237 次、记录错误 230 次。这说明没有确定性
candidate 时，模型自由提交仍存在大量 AST 等价、静态无效或执行失败的 SQL。

## 8. 语义风险观察

High-risk gate 保持关闭，400 个任务中 `semantic_risk_gate_triggered=0`。

对 275 个最终接受 Direct 的结果：

| Risk | Tasks | Exact | Exact rate |
| --- | ---: | ---: | ---: |
| low | 223 | 132 | 59.2% |
| medium | 30 | 16 | 53.3% |
| high | 22 | 11 | 50.0% |

风险等级与错误方向相关，但区分度还不足以安全启用自动 Repair。部分 null 风险也会命中
gold 本身允许 null 的 exact case，存在假阳性。因此继续保持 observe-only 是合理的。

## 9. 可靠性与结论边界

唯一 HTTP error 出现在 l3 `spider__driving_school__06689` 的一次 Repair 请求。后续请求
恢复为 HTTP 200，runner 未中断；该 case 最终仍为 `result_empty`。

本次可以确认：

1. 最新 Hybrid + Repair v2 已完成完整 `4x100`，不是 smoke 或外推。
2. 相比旧 Hybrid，整体准确率、执行成功率、平均时延、P90 和 token 同时改善。
3. Repair exact recovery 已从 5.36% 提高到 11.20%，但仍未达到计划中的 15% 门槛。
4. l0/l1 稳定，l2 基本持平，l3 仍是最主要的质量、时延和 token 瓶颈。
5. 当前 high-risk 规则还不适合默认开启。

本次不能宣称：

- Repair v2 已解决 l3。
- 所有 failure class 都得到改善。
- 执行恢复等于语义正确。
- 4x15 中观察到的 Repair 提升可以无损外推到完整 4x100。

下一轮如果继续优化，应优先处理：

1. 对 `empty_result` 和 `type_mismatch` 收紧无效 Repair，避免花费大量时间只得到非 exact。
2. 为 l3 开发更可靠的 datasource shortlist 和多跳 join evidence，而不是增加通用 turns。
3. 改进 observe-only 风险特征并做 paired gate 实验，未通过质量门槛前继续默认关闭。
