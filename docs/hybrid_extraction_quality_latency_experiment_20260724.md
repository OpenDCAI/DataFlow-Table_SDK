# Hybrid Extraction 质量与时延对照实验

## 1. 目标

本实验验证一种不引入旧 Core/LangGraph 代码的混合取数方案：

1. 使用 OpenAI-compatible chat completion 完成一次低时延 SQL 生成和执行。
2. 仅当 fast 结果出现可观察失败时，启动 Claude Agent SDK 做定向修复。
3. 同时比较 exact match、执行成功率、平均时延、P50/P90、token 和费用。

实验实现是显式的 `hybrid` benchmark backend，默认不会改变正式
`ExtractionEntry -> ClaudeSQLAgent` 路径。

## 2. 代码框架

```text
HDR-Bench task
  -> HybridSQLAgent
     -> OpenAISQLAgent fast path
        单次模型请求
        本地 DuckDB 执行
     -> deterministic acceptance gate
        success
        non-empty result
        required columns present
     -> accepted: return fast result
     -> rejected: ClaudeSQLAgent repair
        注入 fast SQL、错误、结果列、行数和 preview
        capability_aggregated tools
          prepare_query_context
          execute_sql
        本地 acceptance gate 再校验
```

关键文件：

- `src/tableflow/extraction/agents/hybrid_sql_agent.py`
- `src/tableflow/extraction/agents/openai_sql_agent.py`
- `src/tableflow/extraction/agents/sql_agent.py`
- `src/tableflow/extraction/bench/run_hdrbench.py`

## 3. 公平性与数据口径

| 项目 | 设置 |
| --- | --- |
| 数据集 | HDR-Bench `hdrbench_full150_v1` |
| case | 排序后的前 15 个 case |
| level | `l0,l1,l2,l3` |
| 总任务 | `15 x 4 = 60` |
| variant | A |
| l0 | 原始 SQLite 全部 user tables |
| l1/l2 | manifest registry 相关表 |
| l3 | `universe_b/l3/full` 目录 full view |
| l3 top-k | 0，不裁剪干扰数据源 |
| column mapping | 不使用 |
| semantic judge | 关闭 |
| gold | 仅 runner 最终评分使用，不进入 agent 或升级判断 |
| required columns | 来自公开 `manifest_public.json`，三个 backend 一致使用 |

fast/hybrid/Claude baseline 使用相同 datasource specs、required columns 和结果比较逻辑。

## 4. 模型与运行设置

| 阶段 | 设置 |
| --- | --- |
| fast | `glm-4-flash` OpenAI-compatible API，temperature 0，最多一次请求 |
| repair | Claude Agent SDK，经本地 Anthropic-to-OpenAI proxy 调用同一 `glm-4-flash` |
| repair tools | `capability_aggregated` |
| repair max turns | 4 |
| case timeout | 120s |
| GLM token 费用 | 当前价格口径下记为 `$0` |

这里比较的是编排方式，不是不同底座模型。

Token 使用量采用请求级口径。Claude SDK 的最终 Result message 已经包含整段会话的
累计 usage，不能再与逐 turn usage 相加；旧汇总会因此重复计数。本轮报告对 SDK
请求使用本地 proxy 的 HTTP trace，对 hybrid 再加上 direct fast 请求的 usage。
代码已修正为后续运行优先使用 SDK 最终累计 usage。

## 5. 升级条件

fast 结果只有同时满足以下条件才直接返回：

- `success=true`
- 存在结构化 `query_result_data`
- `row_count > 0`
- 返回列完整覆盖公开 required columns，大小写不敏感

否则触发 Claude SDK repair，并记录：

- `hybrid_escalated`
- `hybrid_escalation_reasons`
- `hybrid_selected_phase`
- fast/repair 各自耗时、token 和费用
- 两阶段 SQL history 和 tool-call history

当前 gate 不检查 row count 是否正确，也无法识别所有“SQL 可执行但语义错误”的结果。
这是为了避免使用 gold 或增加每题 LLM judge。

## 6. Smoke 结果

### 6.1 baseline repair policy

首版 repair 复用了完整 baseline 工具链。l2/l3 的 4 个 turn 被
`analyze_question/get_schema_context/rank_datasources/suggest_join_hints`
等分析工具耗尽，没有调用 `execute_sql`。

| 指标 | 结果 |
| --- | ---: |
| tasks | 4 |
| exact | 2 |
| success | 2 |
| 平均时延 | 28.04s |
| input tokens | 456,520 |

该配置被否决。

### 6.2 capability-aggregated repair policy

repair 工具收敛为 `prepare_query_context + execute_sql`。

| 指标 | 结果 |
| --- | ---: |
| tasks | 4 |
| exact | 2 |
| success | 3 |
| 平均时延 | 12.07s |
| P50 | 6.86s |
| P90 | 22.62s |
| input tokens | 43,800 |
| 实际 GLM 费用 | $0 |

l0/l1 由 fast 直接 exact；l2/l3 进入 repair。l3 从失败恢复为可执行结果，
但只是 partial match。

## 7. 4x15 对照结果

### 7.1 Direct fast baseline

| 指标 | 结果 |
| --- | ---: |
| tasks | 60 |
| exact | 22/60 (36.7%) |
| success | 37/60 (61.7%) |
| 平均时延 | 4.25s |
| P50 | 4.16s |
| P90 | 5.91s |
| total tokens | 79,614 |
| 实际 GLM 费用 | $0 |

分 level：

| level | exact | success | 平均时延 |
| --- | ---: | ---: | ---: |
| l0 | 11/15 | 14/15 | 4.57s |
| l1 | 11/15 | 14/15 | 4.33s |
| l2 | 0/15 | 3/15 | 3.91s |
| l3 | 0/15 | 6/15 | 4.17s |

### 7.2 Hybrid candidate

| 指标 | 结果 |
| --- | ---: |
| tasks | 60 |
| exact | 28/60 (46.7%) |
| success | 45/60 (75.0%) |
| 平均时延 | 12.84s |
| P50 | 12.78s |
| P90 | 25.45s |
| request-level total tokens | 691,366 |
| 实际 GLM 费用 | $0 |
| escalated | 36/60 (60.0%) |
| selected fast | 24 |
| selected repair | 21 |
| selected none | 15 |

分 level：

| level | exact | success | 平均时延 |
| --- | ---: | ---: | ---: |
| l0 | 14/15 | 15/15 | 7.12s |
| l1 | 14/15 | 15/15 | 6.40s |
| l2 | 0/15 | 11/15 | 18.53s |
| l3 | 0/15 | 4/15 | 19.32s |

相对 direct fast：

- exact 增加 6 个，`36.7% -> 46.7%`。
- success 增加 8 个，`61.7% -> 75.0%`。
- 平均时延增加 8.60s，`4.25s -> 12.84s`。
- 新增 exact 全部来自 l0/l1 的缺列或空结果修复。
- l2/l3 提高了可执行结果数量，但没有新增 exact。

### 7.3 Full Claude SDK baseline

该 baseline 使用同一批 60 个任务、同一底座模型、同一 datasource 和评分逻辑，
工具策略为原完整 `baseline`。为降低连续请求限流，任务间加入 5 秒 delay；
delay 位于计时区间之外，不计入 `execution_time`。

| 指标 | 结果 |
| --- | ---: |
| tasks | 60 |
| exact | 3/60 (5.0%) |
| success | 5/60 (8.3%) |
| 平均时延 | 57.95s |
| P50 | 31.08s |
| P90 | 125.08s |
| request-level total tokens | 6,198,239 |
| proxy requests | 303 |
| MCP tool calls | 179 |
| case timeout | 15 |
| 实际 GLM 费用 | $0 |

分 level：

| level | exact | success | 平均时延 |
| --- | ---: | ---: | ---: |
| l0 | 2/15 | 2/15 | 31.33s |
| l1 | 1/15 | 2/15 | 47.61s |
| l2 | 0/15 | 1/15 | 35.64s |
| l3 | 0/15 | 0/15 | 117.23s |

baseline 的 proxy trace 中有 `220` 个 HTTP 200、`74` 个 429 和 `9` 个 500。
这些错误主要发生在 l3 full-view 的大上下文请求，因此 overall 时延和 l3 质量受到
当前网关限额影响。为避免把限流收益误写成纯编排收益，另取完全没有非 200 trace、
且没有 timeout 的 43 个 baseline task，与 Hybrid 的相同 task 做配对比较：

| 指标 | Full SDK | Hybrid |
| --- | ---: | ---: |
| tasks | 43 | 43 |
| exact | 3 | 27 |
| success | 5 | 39 |
| 平均时延 | 32.42s | 10.54s |
| P90 | 52.62s | 21.82s |

即使排除受限流/超时污染的 case，Hybrid 仍同时显著提高质量并降低时延。

### 7.4 三方总览与价格敏感性

| 路线 | exact | success | 平均时延 | P90 | model requests | request-level tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct fast | 22/60 | 37/60 | 4.25s | 5.91s | 60 | 79,614 |
| Hybrid | 28/60 | 45/60 | 12.84s | 25.45s | 169 | 691,366 |
| Full Claude SDK | 3/60 | 5/60 | 57.95s | 125.08s | 303 | 6,198,239 |

GLM-4-Flash 当前实际价格为 `$0`。如果只按 GPT-4.1 的
`$2/M input + $8/M output` 对本轮 token 做静态价格敏感性估算：

| 路线 | 估算费用 |
| --- | ---: |
| Direct fast | `$0.186` |
| Hybrid | `$1.444` |
| Full Claude SDK | `$12.419` |

这不是 GPT-4.1 的实测账单；更换模型后生成行为和 token 数可能变化，只用于比较
当前三种编排方式的上下文开销量级。

## 8. 结论与决策

与 direct fast 相比，hybrid 已证明能够用条件式 repair 换取真实 exact 增益，
并且不会覆盖 gate 已接受的 fast 结果。

与本次 fresh Full Claude SDK baseline 相比，Hybrid：

- exact 从 `3` 提高到 `28`，执行成功从 `5` 提高到 `45`。
- observed 平均时延降低 `77.8%`，P90 降低 `79.7%`。
- 在 43 个无 HTTP 错误/超时的配对 case 上，平均时延仍降低 `67.5%`，
  P90 降低 `58.5%`，同时 exact 为 `27 vs 3`。
- request-level token 比 Full SDK 降低约 `88.8%`。
- model requests 从 `303` 降到 `169`；Hybrid repair 的 SDK turns 为 117，
  Full SDK 为 224。
- Hybrid 运行没有新增认证失败、MCP 初始化失败、HTTP 非 200 或 case timeout。

因此 Hybrid 通过本轮“质量不降低、平均时延至少下降 15%、P90 至少下降 10%”
的准入门槛，可以进入更大样本验证。它不是对旧 Core/LangGraph 的导入：
fast 和 repair 都在正式 SDK 项目中，分别复用现有 direct agent 与 Claude SDK
业务工具。

但当前仍有两个重要限制：

- Hybrid 相对 Direct fast 的 exact 提高 10 个百分点，但平均时延约为其 3 倍；
  这是本轮用质量换取的受控额外成本。
- l2/l3 的 exact 都仍为 0。repair 提高了部分可执行结果，但没有解决脏列语义和
  full-view 数据源选择；下一轮应针对升级判定与 repair 能力，而不是继续扩大
  Full SDK 的通用工具链。

本轮不修改正式 `ExtractionEntry -> ClaudeSQLAgent` 默认路径。建议先保留 Hybrid
为实验 backend，在确认更大样本结果后再决定是否切换生产默认。

## 9. 结果位置

- `HDRBench-Exp-Results/extraction_sdk/glm_flash_openai_fast_15x4_20260724`
- `HDRBench-Exp-Results/extraction_sdk/glm_flash_hybrid_capability_15x4_20260724`
- `HDRBench-Exp-Results/extraction_sdk/glm_flash_claude_baseline_15x4_delay5_20260724`

首次无 delay 的 baseline 因连续 429 在 l0 阶段终止，未纳入结果。
