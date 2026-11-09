# Extraction 最新实验结果：三模型、两种 Benchmark、三份运行记录

整理日期：2026-11-08（香港时间）。本次只汇总已有结果，不发起模型调用。

下表对比新版 Our 与 Claude Code/Codex，保留各轮结果、均值和波动范围。基线来源与可比性说明集中列在文末，不展开中间调试过程。

## 汇总

| Benchmark | 模型 | 新版 Our | Claude Code | Codex |
|---|---|---|---|---|
| BIRD-Interact | Claude Sonnet 5 | 25.9% / 17.2% | 9.9% / 6.7% | 11.9% / 7.7% |
| BIRD-Interact | GPT-5.6-Terra | 24.8% / 17.1% | 12.4% / 7.4% | 12.1% / 7.2% |
| BIRD-Interact | DeepSeek V4 Flash | 26.3% / 17.6% | 4.2% / 3.3% | 7.7% / 6.7% |
| Spider2-DBT | Claude Sonnet 5 | 30.3% | 12.9% | 8.5% |
| Spider2-DBT | GPT-5.6-Terra | 30.3% | 15.9%† | 13.4%† |
| Spider2-DBT | DeepSeek V4 Flash | 26.4% | 23.4% | 13.4% |

BIRD 为三份记录的平均 P1 / P2；Spider 为平均全任务准确率。按当前记录，新版 Our 在六组均值上均较高，但不能据此断言所有单轮都更好，或完全排除环境差异的影响。

† 该组基线包含补充测量，来源说明见文末附注。

## 指标口径

- BIRD 固定分母为 300；P1/P2 使用官方两阶段通过数，Reward 为累计 reward / 300。
- Spider 固定分母为 67；正确数使用官方 DuckDB matcher，提交候选不等于答对。未评分项不从分母剔除，也不冒充已评分错误。
- Mean 为对应结果记录的平均耗时，不是整批墙钟时间；NR 表示缺少可核实值。极差为三份结果的最大值减最小值，不是置信区间。
- Our 使用 20 次实际求解模型调用上限。原始有效错误、协议失败和基础设施记录均保留；最近小试不拼入下表。

## 1. BIRD-Interact × Claude Sonnet 5

| Run | 新版 Our | Claude Code | Codex |
|---|---|---|---|
| R1 | P1 29.0%；P2 19.0%；Reward 0.260；Mean 86.0 s | P1 9.7%；P2 6.3%；Reward 0.087；Mean 195.6 s | P1 13.7%；P2 8.0%；Reward 0.120；Mean 147.7 s |
| R2 | P1 24.3%；P2 17.0%；Reward 0.221；Mean 156.9 s | P1 11.0%；P2 8.0%；Reward 0.101；Mean 193.1 s | P1 12.7%；P2 9.3%；Reward 0.117；Mean 218.2 s |
| R3 | P1 24.3%；P2 15.7%；Reward 0.217；Mean 110.9 s | P1 9.0%；P2 5.7%；Reward 0.080；Mean 178.9 s | P1 9.3%；P2 5.7%；Reward 0.082；Mean 217.8 s |
| 三份记录均值 | P1 **25.9%**；P2 **17.2%**；Reward 0.233；Mean 117.9 s | P1 **9.9%**；P2 **6.7%**；Reward 0.089；Mean 189.2 s | P1 **11.9%**；P2 **7.7%**；Reward 0.106；Mean 194.6 s |

三份结果极差：新版 Our：P1 4.7 pp; P2 3.3 pp；Claude Code：P1 2.0 pp; P2 2.3 pp；Codex：P1 4.3 pp; P2 3.7 pp。

Our 各轮有效任务结果 / 未评分任务：R1 300/0；R2 300/0；R3 300/0。

## 2. BIRD-Interact × GPT-5.6-Terra

| Run | 新版 Our | Claude Code | Codex |
|---|---|---|---|
| R1 | P1 24.7%；P2 17.3%；Reward 0.225；Mean 85.5 s | P1 14.3%；P2 8.7%；Reward 0.126；Mean 476.1 s | P1 13.7%；P2 8.0%；Reward 0.120；Mean 282.0 s |
| R2 | P1 24.7%；P2 16.3%；Reward 0.222；Mean 74.0 s | P1 12.7%；P2 8.0%；Reward 0.113；Mean 180.8 s | P1 9.3%；P2 5.7%；Reward 0.082；Mean 191.4 s |
| R3 | P1 25.0%；P2 17.7%；Reward 0.228；Mean 77.7 s | P1 10.3%；P2 5.7%；Reward 0.089；Mean 196.7 s | P1 13.3%；P2 8.0%；Reward 0.117；Mean 194.7 s |
| 三份记录均值 | P1 **24.8%**；P2 **17.1%**；Reward 0.225；Mean 79.1 s | P1 **12.4%**；P2 **7.4%**；Reward 0.109；Mean 284.6 s | P1 **12.1%**；P2 **7.2%**；Reward 0.106；Mean 222.7 s |

三份结果极差：新版 Our：P1 0.3 pp; P2 1.3 pp；Claude Code：P1 4.0 pp; P2 3.0 pp；Codex：P1 4.3 pp; P2 2.3 pp。

Our 各轮有效任务结果 / 未评分任务：R1 299/1；R2 300/0；R3 300/0。

## 3. BIRD-Interact × DeepSeek V4 Flash

| Run | 新版 Our | Claude Code | Codex |
|---|---|---|---|
| R1 | P1 29.0%；P2 17.7%；Reward 0.256；Mean 89.1 s | P1 7.3%；P2 4.7%；Reward 0.065；Mean 252.6 s | P1 10.3%；P2 7.3%；Reward 0.093；Mean 265.8 s |
| R2 | P1 28.0%；P2 18.7%；Reward 0.252；Mean 84.7 s | P1 4.7%；P2 4.7%；Reward 0.047；Mean 123.5 s | P1 9.0%；P2 9.0%；Reward 0.090；Mean 171.7 s |
| R3 | P1 22.0%；P2 16.3%；Reward 0.203；Mean 81.9 s | P1 0.7%；P2 0.7%；Reward 0.007；Mean 102.9 s | P1 3.7%；P2 3.7%；Reward 0.037；Mean 126.0 s |
| 三份记录均值 | P1 **26.3%**；P2 **17.6%**；Reward 0.237；Mean 85.2 s | P1 **4.2%**；P2 **3.3%**；Reward 0.040；Mean 159.7 s | P1 **7.7%**；P2 **6.7%**；Reward 0.073；Mean 187.8 s |

三份结果极差：新版 Our：P1 7.0 pp; P2 2.3 pp；Claude Code：P1 6.7 pp; P2 4.0 pp；Codex：P1 6.7 pp; P2 5.3 pp。

Our 各轮有效任务结果 / 未评分任务：R1 300/0；R2 300/0；R3 300/0。

## 4. Spider2-DBT × Claude Sonnet 5

| Run | 新版 Our | Claude Code | Codex |
|---|---|---|---|
| R1 | 18/67（26.9%）；提交 56；Mean 386.3 s | 8/67（11.9%）；提交 48；Mean 289.1 s | 7/67（10.4%）；提交 43；Mean 240.6 s |
| R2 | 23/67（34.3%）；提交 56；Mean 317.4 s | 13/67（19.4%）；提交 52；Mean 593.4 s | 5/67（7.5%）；提交 36；Mean 515.9 s |
| R3 | 20/67（29.9%）；提交 57；Mean 389.1 s | 5/67（7.5%）；提交 50；Mean 395.4 s | 5/67（7.5%）；提交 32；Mean 441.5 s |
| 三份记录均值 | 准确率 **30.3%**；Mean 364.3 s | 准确率 **12.9%**；Mean 426.0 s | 准确率 **8.5%**；Mean 399.3 s |

三份结果极差：新版 Our：准确率 7.5 pp；Claude Code：准确率 11.9 pp；Codex：准确率 3.0 pp。

Our 各轮有效任务结果 / 未评分任务：R1 61/6；R2 60/7；R3 59/8。

## 5. Spider2-DBT × GPT-5.6-Terra

| Run | 新版 Our | Claude Code | Codex |
|---|---|---|---|
| R1 | 20/67（29.9%）；提交 52；Mean 174.6 s | 14/67（20.9%）†；提交 48；Mean 144.2 s | 7/67（10.4%）†；提交 41；Mean 162.7 s |
| R2 | 20/67（29.9%）；提交 56；Mean 159.8 s | 9/67（13.4%）；提交 45；Mean 411.1 s | 12/67（17.9%）；提交 54；Mean 632.0 s |
| R3 | 21/67（31.3%）；提交 56；Mean 160.0 s | 9/67（13.4%）；提交 39；Mean 773.5 s | 8/67（11.9%）；提交 35；Mean 759.6 s |
| 三份记录均值 | 准确率 **30.3%**；Mean 164.8 s | 准确率 **15.9%**†；Mean 443.0 s | 准确率 **13.4%**†；Mean 518.1 s |

三份结果极差：新版 Our：准确率 1.5 pp；Claude Code：准确率 7.5 pp；Codex：准确率 7.5 pp。

Our 各轮有效任务结果 / 未评分任务：R1 55/12；R2 59/8；R3 59/8。

## 6. Spider2-DBT × DeepSeek V4 Flash

| Run | 新版 Our | Claude Code | Codex |
|---|---|---|---|
| R1 | 20/67（29.9%）；提交 42；Mean 414.8 s | 16/67（23.9%）；提交 57；Mean NR | 8/67（11.9%）；提交 44；Mean NR |
| R2 | 16/67（23.9%）；提交 42；Mean 414.2 s | 16/67（23.9%）；提交 57；Mean 414.3 s | 10/67（14.9%）；提交 40；Mean 280.0 s |
| R3 | 17/67（25.4%）；提交 39；Mean 380.4 s | 15/67（22.4%）；提交 54；Mean 376.3 s | 9/67（13.4%）；提交 39；Mean 249.8 s |
| 三份记录均值 | 准确率 **26.4%**；Mean 403.2 s | 准确率 **23.4%**；Mean 395.3 s（仅 2 轮） | 准确率 **13.4%**；Mean 264.9 s（仅 2 轮） |

三份结果极差：新版 Our：准确率 6.0 pp；Claude Code：准确率 1.5 pp；Codex：准确率 3.0 pp。

Our 各轮有效任务结果 / 未评分任务：R1 60/7；R2 62/5；R3 61/6。

## 附注：来源与可比性

DeepSeek 的三轮是已有正式记录，可作为当前报告结果；BIRD 三轮中分别有 21/21/66 个结构化输出失败任务，它们仍在原成绩中，没有删除或以重试成功覆盖。历史 DS BIRD CC/Codex 的后两轮存在较短时限及大量超时，因此这部分差距不能全部解释为求解能力差异。按当前要求不再重跑旧版 DS。

GPT Spider 的 CC/Codex R1 为补充测量，R2/R3 复用历史数据；原始 R1 文件未恢复。补测使用修正后的桥接/工具配置，因此不能称为完全同期同配置的三轮。两条基线各补测 67 项，各有 4 项官方参考数据缺口。只比较原 R2/R3 对应轮次时，Our 为 30.6%，CC 为 13.4%，Codex 为 14.9%。

DeepSeek Spider 的 CC 已复核：R2 官方逐题评分为 16/67，R3 为 15/67，评分文件中无重复任务；R3 追加日志的重复项是基础设施失败后的恢复，没有在正确数中重复累加。R1 目前可访问的依据为历史汇总 16/67，尚未取得对应逐题评分；故三份记录均值为 23.4%，仅 R2/R3 可逐题核实部分为 23.1%。R2/R3 的候选通过率分别为 28.1% 和 27.8%，未被误作全任务准确率。

Spider 允许新版 Our 复用合法的官方初始结果表，成绩不全等于重新生成 SQL 的能力。CLI 补测沿用编辑并物化的交付要求，不自动提交未修改的初始数据库；它与 Our 的交付机制并非完全同构。

基线属于历史测量，不是与新版 Our 同期重测；少数未评分项及缺失时延仍保留。Claude Spider R2 的 Reddit 同一候选补评分为错误，未增加正确数；DS Spider R3 基础设施补跑后正确数仍为 17。

## Token 与费用

以下 token 是有效结果轨迹的报告字段，不覆盖所有失败尝试，也不替代账户计费日志。Cached 是 Input 的子集，不应再次相加。

| Benchmark | 模型 | Run | Input | Output | Cached |
|---|---|---|---:|---:|---:|
| bird-interact | claude-sonnet-5 | R1 | 62,737,828 | 482,810 | 35,973,590 |
| bird-interact | claude-sonnet-5 | R2 | 84,924,902 | 998,667 | 53,004,939 |
| bird-interact | claude-sonnet-5 | R3 | 81,488,067 | 1,231,158 | 56,701,893 |
| bird-interact | gpt-5.6-terra | R1 | 87,854,105 | 691,486 | 62,267,679 |
| bird-interact | gpt-5.6-terra | R2 | 89,146,060 | 692,148 | 63,247,642 |
| bird-interact | gpt-5.6-terra | R3 | 90,200,669 | 702,557 | 63,696,045 |
| bird-interact | deepseek-v4-flash | R1 | 44,884,274 | 2,378,221 | 40,157,096 |
| bird-interact | deepseek-v4-flash | R2 | 44,168,781 | 2,288,145 | 38,780,270 |
| bird-interact | deepseek-v4-flash | R3 | 38,479,309 | 1,888,498 | 33,242,615 |
| spider2-dbt | claude-sonnet-5 | R1 | 46,180,455 | 227,260 | 27,781,597 |
| spider2-dbt | claude-sonnet-5 | R2 | 12,422,724 | 202,659 | 2,152,141 |
| spider2-dbt | claude-sonnet-5 | R3 | 14,888,967 | 277,182 | 529,757 |
| spider2-dbt | gpt-5.6-terra | R1 | 14,056,166 | 100,287 | 12,501,471 |
| spider2-dbt | gpt-5.6-terra | R2 | 14,787,379 | 114,591 | 12,952,184 |
| spider2-dbt | gpt-5.6-terra | R3 | 15,037,001 | 104,977 | 13,337,493 |
| spider2-dbt | deepseek-v4-flash | R1 | 10,858,237 | 1,068,673 | 9,223,547 |
| spider2-dbt | deepseek-v4-flash | R2 | 10,404,238 | 1,047,695 | 8,838,447 |
| spider2-dbt | deepseek-v4-flash | R3 | 9,151,058 | 881,030 | 7,923,161 |

GPT 在独立补测闭合时，原模型周期累计扣额为 344.288986 站点单位，包含此前两种 benchmark、失败尝试、诊断及本次基线补测，不是本次 134 项单独费用。

已有成本记录无法可靠拆成六组 × 三个 agent 的独立实际美元账单，因此不填造成本对比。站点扣额不是已核实的美元现金支出，重叠周期不能相加，未知用量不能当作免费。

## 可核对来源

- [分组明细与来源 SHA256](extraction_latest_3models_2bench_3runs_20261108.json)
- [此前完整证据检查点](extraction_resolution_six_groups_checkpoint02_20261108.md)
- [GPT 独立补测官方结果](../packages/tableflow-bench/extraction/evaluation_artifacts/extraction_anomaly_resolution_20261108/gpt_spider_cli_reconstruction_closed_v2.json)
- [历史基线核验结果](../packages/tableflow-bench/extraction/evaluation_artifacts/latest_our_campaign_20261105/historical_cli_baselines_verified_20261107.json)

- [DeepSeek Spider Claude Code 逐项复核](../packages/tableflow-bench/extraction/evaluation_artifacts/extraction_anomaly_resolution_20261108/deepseek_spider_claude_code_audit_v1.json)
