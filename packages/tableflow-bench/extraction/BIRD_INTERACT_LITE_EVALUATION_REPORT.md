# DataFlow-Table Extraction BIRD-Interact Lite 评测报告

## 0. 2026-09-04 阶段性进度：Claude-Sonnet-5 / a-interact

本节记录当前可复核的 CC 分组阶段性结果，便于先更新项目评测文档。它**不是**最终
`a-interact + c-interact`、多模型、多 replicate 的总表：当前完成的是 `a-interact`
固定 manifest 的 300 个任务，每个 backend 一次有效运行（共 900 backend-task
records）。后续 GPT 分组、其余 replicate 与 Spider2-DBT 结果不得与本节混合汇总。

恢复运行产生的重复 JSONL 行按 `task_id` 去重，选择每题最后一条非
`infra_failure` 记录；因此下表每个 backend 均为 300 个唯一任务，最终没有遗留的
基础设施失败。`agent_failure` 仍按质量失败保留，不会被恢复逻辑掩盖。

| Backend | P1 | P2 | Reward | Avg reward | Mean / P50 / P90 latency | Avg actions | bird-coins | agent failures |
| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |
| Our | 86/300 (28.7%) | 58/300 (19.3%) | 77.6 | 0.259 | 93.00 / 83.05 / 153.33 s | 8.69 | 3,947 | 12 |
| Claude Code | 29/300 (9.7%) | 19/300 (6.3%) | 26.0 | 0.087 | 195.58 / 176.29 / 300.84 s | 7.39 | 3,360 | 12 |
| Codex | 41/300 (13.7%) | 24/300 (8.0%) | 35.9 | 0.120 | 147.67 / 131.89 / 242.23 s | 7.80 | 3,474 | 16 |

模型记录为 `claude-sonnet-5`。本轮前 175 题来自原团队网关
`123.129.219.111:3000`；后续运行切换到 ZCloud/本地协议桥以完成恢复。模型名保持
一致，但网关切换会影响时延、缓存和实际账单，故这批数据可用于阶段性效果观察，
不宜作为跨网关成本比较或最终冻结的对外结论。

已记录 token 总量如下；它们是 provider/CLI 返回的 usage，**不是** ZCloud 控制台的
实际扣费记录。由于该批次跨网关，且 Codex/Claude Code 的后段经 localhost 协议桥
转发，不能把不同网关定价直接相加为一个可信美元总额。

| Backend | Input tokens | Output tokens | Cached input tokens |
| --- | ---: | ---: | ---: |
| Our | 27,595,267 | 4,794,638 | 33,206,336 |
| Claude Code | 31,375,405 | 4,598,668 | 15,626,191 |
| Codex | 22,323,973 | 6,209,675 | 40,754,331 |

阶段性观察：在相同 `a-interact` task set 上，Our 的 P1、P2、reward 均高于两个
CLI baseline，且平均端到端时延更低。该结论仍需在固定代码、单一网关、完整双 mode
和预先声明的 replicate 设置下重跑确认。

## 1. 设置与指标

本实验只评测 Extraction，不调用顶层 `DataFlowSystem`、Processing、Analysis 或
Visualization。Our、Claude Code、Codex 均使用团队网关实际返回的
`claude-sonnet-5`。每条路线在 `a-interact` 和 `c-interact` 各跑固定 150 个任务，
总规模为 `3 x 2 x 150 = 900` backend-task runs。

| 项目 | 设置 |
| --- | --- |
| Benchmark | BIRD-Interact Lite 官方数据库环境、用户模拟器与 scorer |
| 采样 | 每 mode 150 tasks，seed `20260810` |
| 隔离 | 每任务独立 PostgreSQL 初始化、执行、评分与清理；无跨任务 cache/history |
| 数据边界 | adapter 仅见 public task view；GT SQL、test cases、Oracle knowledge 只给 scorer |
| 主指标 | 官方平均 reward |
| 次指标 | 官方 P1/P2、端到端 mean/P50/P90 latency、交互次数、bird-coins |
| 成本 | 记录 provider token usage；基于网关公开价给出估算区间，非账单金额 |

费用估算（2026-08-17 查询团队网关 `/api/pricing`）：`claude-sonnet-5` 的
`model_ratio=1`、`completion_ratio=5`；在 `default` 或 `claude_default` 分组
（`group_ratio=1`）下，对应输入 `$2/M`、输出 `$10/M`。因此，不计缓存的下界为：

```text
lower_bound_usd = (input_tokens * 2 + output_tokens * 10) / 1,000,000
```

定价接口未公布 cached-input 的读写倍率，故不能将区间当作最终账单；保守上界把
`cached_input_tokens` 按普通输入 `$2/M` 计费。若实际团队 key 属于
`claude_high_quality`（`group_ratio=4`），以下全部估算需乘以 4。

## 2. 兼容性工作与实现

原 Extraction 主要服务于自主 one-shot 取数：内部执行 SQL、校验并按需 repair。BIRD
要求外部 runner 逐步授予 action、限制预算，并把 `ask_user` 回答或 `submit_sql` 拒绝
反馈交回待测 agent。为适配这一通用的交互式数据库运行时，本次新增：

| 层级 | 内容 | 默认影响 |
| --- | --- | --- |
| Product | `InteractiveSQLAgent`：调用方提供 schema/知识、合法 action、历史和预算；agent 仅决定下一 action | 仅显式使用时生效 |
| Product | `ExternalFeedbackRepairPolicy`：基于用户回答/外部拒绝构造 repair packet，阻止等价 SQL 重提 | 默认关闭，one-shot 不变 |
| Product | `SemanticContractPolicy`：可选语义、join 和输出契约检查 | 默认关闭，one-shot 不变 |
| Bench | `BirdRunner`：统一官方 action、预算、phase、评分、usage 和 cleanup | 评测专用 |
| Bench | Our/Claude Code/Codex adapter、预检和可恢复执行器 | 评测专用 |

中途探索的 native-MCP CLI loop、one-shot diagnostic、临时 schema 审计和阶段性 smoke
报告未进入正式对比，已从最终 PR 移除。保留的可选 repair 能力均默认关闭，只有需要外部
交互反馈的调用方显式开启时才会改变行为。

## 3. 结果

六个结果文件均有 150 个唯一 `task_id`。中断后的记录按 task 的最后有效记录去重；最终
900 条有效记录无 `infra_failure`。

### a-interact

| Backend | P1 | P2 | Reward | Avg reward | Mean / P50 / P90 | Avg actions | bird-coins | agent failures |
| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |
| Our | 44/150 (29.3%) | 29/150 (19.3%) | 39.5 | 0.263 | 76.18 / 74.05 / 112.11 s | 8.81 | 1,969.0 | 5 |
| Claude Code | 20/150 (13.3%) | 15/150 (10.0%) | 18.5 | 0.123 | 177.67 / 167.60 / 276.16 s | 7.40 | 1,653.5 | 2 |
| Codex | 22/150 (14.7%) | 13/150 (8.7%) | 19.3 | 0.129 | 147.33 / 122.07 / 241.17 s | 7.61 | 1,735.0 | 3 |

### c-interact

| Backend | P1 | P2 | Reward | Avg reward | Mean / P50 / P90 | Avg actions | bird-coins | agent failures |
| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |
| Our | 51/150 (34.0%) | 31/150 (20.7%) | 42.1 | 0.281 | 64.84 / 62.83 / 98.47 s | 3.62 | 0.0 | 0 |
| Claude Code | 39/150 (26.0%) | 24/150 (16.0%) | 33.4 | 0.223 | 129.44 / 122.49 / 195.93 s | 2.99 | 0.0 | 0 |
| Codex | 34/150 (22.7%) | 21/150 (14.0%) | 28.2 | 0.188 | 100.63 / 79.38 / 191.15 s | 3.12 | 0.0 | 1 |

### Overall (300 tasks/backend)

| Backend | P1 | P2 | Reward | Avg reward | Mean latency | Input / Output / Cached tokens | agent failures |
| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |
| Our | 95 (31.7%) | 60 (20.0%) | 81.6 | 0.272 | 70.51 s | 3,941,739 / 6,833,064 / 33,787,004 | 5 |
| Claude Code | 59 (19.7%) | 39 (13.0%) | 51.9 | 0.173 | 153.56 s | 2,437,808 / 6,128,559 / 20,895,997 | 2 |
| Codex | 56 (18.7%) | 34 (11.3%) | 47.5 | 0.158 | 123.98 s | 3,924,367 / 6,828,268 / 33,638,464 | 4 |

### 3.1 API 费用估算

| Backend | 不计缓存下界 | 缓存按普通输入计费的上界 | 说明 |
| --- | ---: | ---: | --- |
| Our | $76.21 | $143.79 | 300 tasks |
| Claude Code | $66.16 | $107.95 | 300 tasks |
| Codex | $76.13 | $143.41 | 300 tasks |
| 三方合计 | $218.51 | $395.15 | 900 backend-task runs |

上述为默认/`claude_default` 分组的离线估算。`bird-coins` 仅是 benchmark 内的
交互动作预算，不能替代或相加到 API 美元成本；`c-interact` 的 coins 为 0 不表示
没有 API 调用或费用。

## 4. 分析与限制

1. Our 在两个 mode 的 P1、P2、reward 均最高；整体 mean latency 比 Claude Code
   低约 54%，比 Codex 低约 43%。
2. `a-interact` 对所有路线都更难、更慢：约 7--9 次 action 且消耗 bird-coins；
   `c-interact` 约 3 次 action 且不消耗 coins。
3. 11 个 `agent_failure` 保留为质量失败，未伪装为基础设施错误。
4. 本次长跑曾因中断进行恢复，并修复 runner 的协议/恢复健壮性。因此它是完整的集成
   结果；对外发布前应冻结当前 commit，在新结果目录以同样配置重跑 900 次，形成严格
   frozen-code baseline。

## 5. 交付边界

PR 仅包含评测 package、数据无关 manifest、预检/恢复脚本、单元测试、README 和本报告。
不得提交 dataset、GT、test cases、密钥、Docker volume、原始 trajectory 或结果 JSONL。
