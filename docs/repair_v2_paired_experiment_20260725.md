# Repair v2 质量与时延对照实验

## 1. 结论摘要

本轮使用同一批 HDR-Bench 前 15 个 case、`l0/l1/l2/l3` 四个难度，
比较 Hybrid 的 Legacy Repair 与 Evidence-driven Repair v2，共计每组
`15 x 4 = 60` 个任务。

主要结论：

- Repair v2 的执行成功数从 `39/60` 提升到 `41/60`，exact match 从
  `18/60` 提升到 `20/60`，没有 paired quality regression。
- 两个新增 exact match 都来自 Repair v2 的确定性机械修复，耗时分别约
  `0.108s` 和 `0.053s`。
- Claude Repair v2 共发起 37 次 `submit_repair`，没有成功接受的 SQL。
- Repair exact recovery 为 `2/21 = 9.5%`，低于预设的 `15%` 门槛。
- 全样本平均时延下降 19.2%，P90 下降 17.3%；但 Legacy 组包含 3 个
  timeout 和 9 个 HTTP 错误，这个速度优势受到基础设施异常污染。
- 排除任一侧 timeout/HTTP error 后的 55 个 clean paired case 中，
  v2 平均时延基本持平，P90 反而更高。因此不能认定 v2 已稳定降低
  端到端时延。
- v2 总 token 从 1,926,196 降到 360,053，下降 81.3%；Repair input
  token 从 1,506,020 降到 213,203，下降 85.8%。

当前建议是保留并启用确定性机械修复，但继续将 Claude evidence repair
置于实验开关后，不把完整 `evidence_v2` 设为默认。

## 2. 实验设置

| 项目 | 设置 |
| --- | --- |
| 数据集 | `hdrbench_full150_v1` |
| Case | 排序后的前 15 个 case |
| Variant | A |
| 难度 | `l0,l1,l2,l3` |
| 每组任务 | 60 |
| Pipeline | Hybrid |
| Direct model | GLM-4-Flash |
| Repair model | Claude Agent SDK 经本地 Anthropic-to-OpenAI proxy 调用 GLM-4-Flash |
| SQL cache | 未使用 |
| Column mapping | 未暴露 |
| l3 datasource | Full-view directory scan |
| Case timeout | 180s |
| Case delay | 2s |
| Repair v2 evidence budget | 1 |
| Repair v2 submission budget | 2 |
| High-risk gate | 关闭 |

Repair v2 结果来自：

```text
HDRBench-Exp-Results/extraction_sdk/
glm_flash_repair_v2_eval_15x4_20260725
```

Legacy 对照使用正式 `100 x 4` 结果中的相同前 15 个 case：

```text
HDRBench-Exp-Results/extraction_sdk/
glm_flash_hybrid_production_100x4_20260724

HDRBench-Exp-Results/extraction_sdk/
glm_flash_hybrid_production_l3_100_retry_20260725
```

在正式对照前还运行了同批 `3 x 4` fresh smoke。Fresh Legacy 的
`8 success / 5 exact / 0 repair recovery` 与历史 Legacy 对照中的相同
12 个任务一致，支持使用历史正式结果作为扩大样本对照。

## 3. 全样本结果

| 指标 | Legacy | Repair v2 | 变化 |
| --- | ---: | ---: | ---: |
| 执行成功 | 39/60 (65.0%) | 41/60 (68.3%) | +2 |
| Exact match | 18/60 (30.0%) | 20/60 (33.3%) | +2 |
| 平均时延 | 31.41s | 25.37s | -19.2% |
| P50 | 11.97s | 10.42s | -13.0% |
| P90 | 61.23s | 50.65s | -17.3% |
| Timeout | 3 | 0 | -3 |
| HTTP errors | 9 | 0 | -9 |
| Total tokens | 1,926,196 | 360,053 | -81.3% |
| Model requests | 132 | 127 | -3.8% |
| Repair triggers | 18 | 21 | +3 |
| Accepted Repair | 0 | 2 | +2 |
| Exact Repair recovery | 0/18 | 2/21 (9.5%) | +2 |

按难度拆分：

| 难度 | Legacy success/exact | v2 success/exact | Legacy avg | v2 avg |
| --- | ---: | ---: | ---: | ---: |
| l0 | 13/15, 8/15 | 14/15, 9/15 | 12.95s | 11.38s |
| l1 | 12/15, 7/15 | 13/15, 8/15 | 14.67s | 14.91s |
| l2 | 12/15, 3/15 | 12/15, 3/15 | 16.61s | 19.94s |
| l3 | 2/15, 0/15 | 2/15, 0/15 | 81.42s | 55.26s |

`l3` 的全样本平均时延改善主要来自 v2 没有发生 timeout/HTTP error，
并不代表有效恢复能力提升。两组 l3 exact 都是 0。

## 4. Clean Paired Subset

为避免把网关错误误判成系统能力变化，排除任一侧出现 timeout 或 HTTP
错误的 case，得到 55 个 clean paired tasks。

| 指标 | Legacy | Repair v2 | 变化 |
| --- | ---: | ---: | ---: |
| 执行成功 | 39/55 | 41/55 | +2 |
| Exact match | 18/55 | 20/55 | +2 |
| 平均时延 | 20.90s | 21.13s | +1.1% |
| P50 | 11.40s | 9.55s | -16.2% |
| P90 | 38.66s | 49.11s | +27.0% |
| Total tokens | 1,481,618 | 266,897 | -82.0% |
| Repair 平均时延 | 37.55s | 34.66s | -7.7% |
| Repair P90 | 97.81s | 55.99s | -42.8% |

Clean subset 表明：

- v2 的 token 和 Repair 尾时延明显优于 Legacy。
- v2 对正常快路径的 P50 有改善。
- v2 触发 Repair 的 case 更多，导致整体 P90 没有改善。
- 因此当前不能宣称 v2 已稳定降低端到端时延。

## 5. Quality 变化来源

Repair v2 新增的两个 exact case 是：

| 难度 | Case | Legacy | v2 | 恢复方式 | Repair 时延 |
| --- | --- | --- | --- | --- | ---: |
| l0 | `spider__apartment_rentals__01239` | result_empty | exact_match | deterministic mechanical repair | 0.108s |
| l1 | `spider__apartment_rentals__01239` | result_empty | exact_match | deterministic mechanical repair | 0.053s |

没有 exact regression。两个恢复都没有启动 Claude，也没有 evidence/tool
调用。它们来自 SQL 限定符的安全规范化并立即重执行。

本轮 Claude evidence repair 的工具结果：

| 工具结果 | 次数 |
| --- | ---: |
| 成功 `find_semantic_evidence` | 10 |
| 成功 `explain_empty_result` | 4 |
| 成功 `verify_join_path` | 1 |
| 失败 `submit_repair` | 37 |

`submit_repair` 主要失败原因：

| 原因 | 次数 |
| --- | ---: |
| `unchanged_repair_sql` | 17 |
| `repair_static_validation_failed` | 14 |
| `repair_budget_exhausted` | 3 |
| 其它 | 3 |

这说明证据工具本身大多能运行，但 GLM-4-Flash 在 Claude SDK Repair
协议下经常重复 Direct SQL，或生成无法通过 AST 静态校验的新 SQL。
当前瓶颈已经从“缺少证据”转移为“模型不能稳定把证据转换成合法差异化
SQL”。

## 6. Token 与价格敏感性

GLM-4-Flash 当前实际费用为 `$0`。若按 GPT-4.1 的
`$2/M input + $8/M output` 做敏感性估算：

| 配置 | 60-task 估算 | 线性外推 400-task |
| --- | ---: | ---: |
| Legacy | $3.95 | $26.33 |
| Repair v2 | $0.84 | $5.62 |

该外推只反映当前 token 结构，不代表 GPT-4.1 会产生相同的 SQL、turns
或 Repair 触发率。

## 7. 验收判断

| 门槛 | 结果 | 判断 |
| --- | --- | --- |
| Repair exact recovery >= 15% | 9.5% | 未通过 |
| 可接受结果不低于 Legacy | 2 vs 0 | 通过 |
| Repair 平均时延 < 30s | 37.66s；clean 34.66s | 未通过 |
| Repair P90 <= 60s | 全样本 75.63s；clean 55.99s | 部分通过 |
| Repair input tokens 至少下降 50% | -85.8% | 通过 |
| Overall exact 不降低 | +2 | 通过 |
| 执行成功不降低 | +2 | 通过 |
| 无新增认证/MCP/结果丢失错误 | v2 为 0 | 通过 |
| 平均与 P90 稳定下降 | clean subset 未下降 | 未通过 |

Repair v2 尚未通过全部门槛，不能整体切为默认。

## 8. 建议

1. 将安全机械修复从 Repair v2 中独立出来，默认放在 Direct rejection
   之后。它本轮用近乎零额外时延稳定增加了两个 exact。
2. Claude evidence repair 继续保持 feature flag，不运行 `100 x 4`
   正式替换实验。
3. 下一轮优先解决 `unchanged_repair_sql` 和
   `repair_static_validation_failed`，而不是增加 turns 或 submission
   budget。
4. 将 evidence 输出改为可引用的候选 ID/结构化变更，让模型选择
   “绑定哪个列、使用哪条 Join、删除哪个 Predicate”，再由工具层
   确定性改写 SQL，减少模型自由生成非法 SQL。
5. l3 单独设计实验。当前 v2 在 15 个 l3 case 中仍为 0 exact，不能把
   l3 时延下降解释为质量改善。
