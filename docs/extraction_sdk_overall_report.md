# DataFlow-Table_SDK 取数 SDK 阶段性汇报

## 1. 工作定位

本阶段正式工作全部落在 `DataFlow-Table_SDK` 仓库。旧 `Dataflow-Table` 仓库只作为历史实现、HDR-Bench harness、旧 core 逻辑和实验报告参考。

取数部分的定位是：**旧取数 core 的 Claude SDK 升级版**，不是重新写一个轻量 demo。新版保留 Claude SDK 主 agent 自主编排，同时把旧 core 中非 LangGraph 的功能模块迁移为可调用的 MCP tools。

当前主线结构：

```text
Claude SDK SQL agent
  -> extraction/tools/core_tools.py
  -> extraction/core/*
  -> DuckDB/native datasource execution
  -> HDR-Bench runner + proxy/cost/tool instrumentation
```

旧 LangGraph workflow、固定 pipeline、默认额外 LLM 调用逻辑没有进入正式 SDK 主路径。

## 2. 已完成的工程升级

### 2.1 正式取数 SDK 入口

- 新增 `extraction/` 包，与正式仓库已有 `analysis/` 并列。
- 新增 Claude SDK SQL agent，默认通过 MCP tools 调用 core 能力。
- 新增 HDR-Bench runner、cost report、Anthropic-compatible OpenAI proxy。
- 支持 `gpt-4.1` 通过旧 gateway 驱动 Claude SDK，即：

```text
Claude SDK -> local Anthropic-compatible proxy -> OpenAI-compatible gpt-4.1 gateway
```

### 2.2 Core tools 迁移

已迁入/改造旧 core 的主要能力：

- datasource 加载与 DuckDB 执行
- schema/profile 构建
- SQL 安全校验
- SQL error 分类
- question analysis / retrieval context / routing
- SQL result payload 与 diagnosis

暴露为 MCP tools：

- `analyze_question`
- `get_schema_context`
- `infer_column_semantics`
- `infer_query_semantics`
- `rank_datasources`
- `suggest_join_hints`
- `validate_sql`
- `execute_sql`
- `diagnose_sql_result`

### 2.3 Fair / Assisted 边界

默认 fair 评测不暴露：

- `gold.sql`
- `gold.csv`
- `column_mapping_by_split`
- l3 registry/oracle/trimmed datasource

以下能力只通过显式 ablation 开关使用，并在结果中标记：

- `--use-column-mapping-hints`
- `--l3-use-registry`
- `--semantic-judge llm`

## 3. 成本与用量优化

最初 Claude SDK proxy 小样本成本较高，主要原因不是 schema 本体大，而是 Claude SDK/Claude Code 固定上下文和多轮 tool protocol 带来的重复 input tokens。

已完成的成本优化：

- 默认 inline compact schema，减少一次 `get_schema_context` 往返。
- 默认关闭 StructuredOutput，runtime 直接从 `execute_sql` 捕获结果。
- schema/sample 压缩：默认 2 个 sample values、3 行 preview。
- MCP server 按 `tool_policy` 裁剪实际注册工具，避免发送不必要 tool schema。
- 增加 per-request trace、tool-call trace、cost report。

成本外推从早期约 `$81.84 / 400 tasks` 降到当前 core-tools fair 25x4 外推约：

```text
$9.954300 / 100 * 400 = $39.82
```

## 4. 主要实验结果

### 4.1 Core-tools fair 5x4 / 25x4

| Run | Mode | Tasks | Exact | Success | Cost |
| --- | --- | ---: | ---: | ---: | ---: |
| `gpt41_claude_proxy_coretools_fair_5x4` | fair | 20 | 12 | 20 | $2.185388 |
| `gpt41_claude_proxy_coretools_fair_25x4` | fair | 100 | 47 | 97 | $9.954300 |

25x4 分 level：

| Level | Tasks | Exact | Cost | 主要问题 |
| --- | ---: | ---: | ---: | --- |
| l0 | 25 | 20 | $2.119966 | 基本稳定 |
| l1 | 25 | 18 | $2.213646 | 基本稳定 |
| l2 | 25 | 8 | $2.321360 | 脏列名与语义映射困难 |
| l3 | 25 | 1 | $3.299328 | datasource 干扰、脏列、join path、过滤条件叠加 |

### 4.2 Assisted column-hint ablation

| Run | Mode | Tasks | Exact | Success | Cost |
| --- | --- | ---: | ---: | ---: | ---: |
| `gpt41_claude_proxy_opt_nostruct_top2_25x4` | assisted | 100 | 57 | 100 | $9.808574 |

该结果使用 column hints，只能作为 upper bound。它说明 l2 的主要瓶颈确实是 dirty-column semantic mapping，而不是 SQL executor 本身。

### 4.3 Tool-policy ablation

| Run | Tool policy | Tasks | Exact | Success | Cost |
| --- | --- | ---: | ---: | ---: | ---: |
| old fair baseline | baseline | 20 | 12 | 20 | $2.185388 |
| `gpt41_claude_proxy_fair_semantic_5x4` | semantic | 20 | 12 | 17 | $2.384024 |
| `gpt41_claude_proxy_fair_diagnosis_5x4` | diagnosis | 20 | 12 | 19 | $2.279488 |
| `gpt41_claude_proxy_fair_combined_tooltrim_5x4` | combined | 20 | 11 | 19 | $2.304750 |

结论：简单增加 semantic/ranker/diagnosis tools 没有提升；combined 甚至略降。

### 4.4 Instrumentation run

| Run | Tasks | Exact | Success | Cost |
| --- | ---: | ---: | ---: | ---: |
| `gpt41_claude_proxy_fair_combined_instrumented_5x4` | 20 | 12 | 17 | $2.239712 |

工具调用统计：

| Tool | Calls |
| --- | ---: |
| `execute_sql` | 21 |
| `infer_column_semantics` | 8 |
| `validate_sql` | 4 |
| `diagnose_sql_result` | 4 |

结论：新工具确实被 agent 调用了，因此未提升不是因为 tool 没被使用，而是工具给出的证据还不足以约束 agent 选择正确列和 join path。

### 4.5 Predicate semantics 与 LLM judge ablation

本轮新增 `infer_query_semantics`，把推断范围扩展到 predicate/filter/order/distinct，并增加 LLM-as-judge 显式 ablation。

| Run | Mode | Tasks | Exact | Success | Cost |
| --- | --- | ---: | ---: | ---: | ---: |
| `gpt41_claude_proxy_fair_predicate_combined_5x4` | predicate deterministic | 20 | 11 | 19 | $2.522156 |
| `gpt41_claude_proxy_fair_predicate_judge_5x4` | predicate + LLM judge | 20 | 11 | 19 | $2.448988 |
| `gpt41_claude_proxy_fair_predicate_combined_25x4_*` | predicate deterministic | 100 | 44 | 95 | $12.667254 |
| `gpt41_claude_proxy_fair_plancheck_fastpath_5x4` | plancheck fast path | 20 | 12 | 19 | $2.510438 |

LLM judge 调用统计：

| Metric | Value |
| --- | ---: |
| judge calls | 8 |
| judge errors | 0 |
| extra cost | $0.036992 |

最新 predicate combined 25x4 按 level 分开跑出，结果如下：

| Level | Tasks | Exact | Success | Cost |
| --- | ---: | ---: | ---: | ---: |
| l0 | 25 | 20 | 25 | $2.211568 |
| l1 | 25 | 18 | 25 | $2.213816 |
| l2 | 25 | 5 | 21 | $4.172960 |
| l3 | 25 | 1 | 24 | $4.068910 |

结论：LLM judge 确实成功调用，但没有带来 exact match 提升。predicate combined 补跑到 25x4 后也没有超过 core-tools fair baseline：`44/100` vs `47/100`，且成本更高：`$12.667254` vs `$9.954300`。随后尝试的 plancheck 系列 5x4 也只持平 baseline，且成本更高。当前问题不是“能不能生成候选/风险提示”，而是 agent 没有稳定把这些工具证据转化成更高 exact。

### 4.6 旧 Core/LangGraph 25x4 对比

为回应“SDK 版是否真的优于旧 core”的问题，本轮补跑了旧仓库传统 Core/LangGraph pipeline 的 `gpt-4.1 25x4`。该实验使用旧仓库 `Dataflow-Table` 的 `bench/test_two_strategies.py`，关闭 fallback 和 SQL cache，模型走同一个 gpt-4.1 网关。

旧 Core 25x4 汇总：

| System | Tasks | Exact | Success | Input tokens | Output tokens | Cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Old Core/LangGraph + gpt-4.1 | 100 | 29 | 92 | 329,770 | 7,899 | $0.722732 |
| SDK core-tools fair + gpt-4.1 proxy | 100 | 47 | 97 | 4,927,334 | 12,454 | $9.954300 |
| SDK predicate combined fair + gpt-4.1 proxy | 100 | 44 | 95 | 6,280,695 | 13,233 | $12.667254 |

旧 Core 25x4 分 level：

| Level | Tasks | Exact | Success | Cost | 主要问题 |
| --- | ---: | ---: | ---: | ---: | --- |
| l0 | 25 | 15 | 25 | $0.086826 | aliases/required columns 对齐仍有错误 |
| l1 | 25 | 11 | 25 | $0.088528 | required columns 与部分 join/aggregation 错误 |
| l2 | 25 | 3 | 25 | $0.101000 | dirty-column mapping 很弱 |
| l3 | 25 | 0 | 17 | $0.446378 | full datasource 干扰下几乎无法完成，empty result 较多 |

旧 Core 5x4 cost probe 历史小样本参考：

| Run | Tasks | Exact | Success | Cost |
| --- | ---: | ---: | ---: | ---: |
| Old Core/LangGraph + gpt-4.1 5x4 | 20 | 8 | 17 | $0.159742 |
| SDK core-tools fair + gpt-4.1 proxy 5x4 | 20 | 12 | 20 | $2.185388 |

结论：旧 Core 的固定 pipeline 非常省 token，25x4 成本只有 `$0.722732`；但准确率只有 `29/100`，l2/l3 明显不足。SDK core-tools fair 的 25x4 准确率提升到 `47/100`，说明 Claude SDK 自主编排 + migrated core tools 有实际收益；代价是 Claude SDK/proxy/tool protocol 带来大量重复 input tokens，成本约为旧 Core 的 13.8 倍。最新版 predicate combined 没有进一步提升，25x4 为 `44/100`，且成本升至 `$12.667254`。

## 5. 当前瓶颈

### l0/l1

l0/l1 基本稳定。当前 5x4 多轮实验中，l0/l1 通常都是 `5/5`。

### l2

l2 的主要问题是 dirty-column mapping。aircraft case 中模型已经可以在 fair schema 下写出正确 dirty-column SQL，但 apartment case 仍容易出错：

- 把 `apt_type_code` 错当成 `facility_code`
- 错选 bedroom/bathroom/room_count 对应字段
- join key 或 join 粒度错误导致 row_count mismatch

### l3

l3 是最大瓶颈：

- full-view datasource 有干扰文件
- top-k ranking 只能保证“看起来相关”，不能保证 query path 完整
- output columns、predicate columns、join keys 必须同时正确
- diagnosis 能发现 empty result，但不能在 fair 条件下知道 gold row count/value

## 6. 当前结论

- 默认 fair 主线目前最可靠结果仍是 `gpt41_claude_proxy_coretools_fair_25x4`：`47/100`，成本 `$9.954300`。
- 与旧 Core/LangGraph 25x4 相比，SDK 准确率更高：`47/100` vs `29/100`；但成本也显著更高：`$9.954300` vs `$0.722732`。
- 最新 predicate combined 25x4 为 `44/100`，成本 `$12.667254`，低于默认主线且更贵，因此不建议作为默认 fair 主线。
- 最新 plancheck 系列 5x4 没有超过 baseline，最好结果为 `12/20`，但成本仍高于 baseline，因此也不建议作为默认 fair 主线。
- assisted column hints 可以把 25x4 提到 `57/100`，说明语义信息有明显价值，但该结果不能作为 fair 主结果。
- predicate semantics 和 LLM judge 本轮没有通过 5x4 gate，不建议升级为默认主线。
- 当前不建议跑 400-task full run；按 fair 25x4 外推约 `$39.82`，但 l2/l3 准确率仍需提升后再跑更合理。

## 7. 下一步建议

下一步不建议继续单纯增加 prompt 或候选，而应增加 deterministic plan validation：

- 在执行 SQL 前检查 SELECT aliases 是否来自高置信 output candidates。
- 检查 WHERE predicate columns 是否来自高置信 predicate candidates。
- 检查 JOIN keys 是否有 name/value overlap evidence。
- 对 l3 做 datasource set-level search，评估一组 datasource 是否同时覆盖 output、predicate、join，而不是只对单 datasource 排序。
- 将 LLM judge 继续保留为 ablation，不进入默认 fair 主线。

如果 plan validation 能在 5x4 中达到不低于 `12/20` 且 l2/l3 有净改善，再考虑跑 25x4；否则继续小样本定位失败类型。
