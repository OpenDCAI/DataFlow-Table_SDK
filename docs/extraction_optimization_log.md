# 取数 SDK 优化进展记录

本文档用于记录 `extraction/` 取数 SDK 每次 push 的主要改动、实验结果和下一步优化方向。

## 2026-06-21 Push 1：Core-Compatible Claude SDK 基线版

### 本次范围

- 在 `DataFlow-Table_SDK` 正式仓库中新增 `extraction/` 包。
- 明确取数模块定位：它是旧取数 core 的 Claude SDK 升级版，不是另起炉灶的轻量重写。
- 将旧仓库中非 LangGraph 的取数 core 工具迁入 `extraction/core/`。
- 通过 `extraction/tools/core_tools.py` 将迁移后的 core 能力包装成 Claude SDK 可调用的 MCP tools。
- 改造 Claude SDK SQL agent，使其默认使用 core tools。
- 保留 direct OpenAI backend，但仅作为诊断/对照路径，不作为正式 SDK 主线。
- 新增 HDR-Bench runner、Anthropic-compatible OpenAI proxy、cost report 等评测工具。
- 新增架构说明、fair/assisted 边界说明、迁移映射和 probe 结果报告。

### 当前架构

正式主线：

```text
Claude SDK main SQL agent
  -> extraction/tools/core_tools.py
  -> extraction/core/*
  -> DuckDB/native datasource execution
  -> HDR-Bench runner and cost instrumentation
```

旧 LangGraph workflow 不进入 SDK 主路径。Claude SDK 负责主编排，迁移后的 core 函数作为可调用工具能力存在。

### Fair 评测边界

默认评测模式是 `fair`。

fair run 不暴露：

- `gold.sql`
- `gold.csv`
- `column_mapping_by_split`
- l3 registry/oracle/trimmed datasource 信息

assisted/upper-bound 模式必须显式打开：

- `--use-column-mapping-hints`
- `--l3-use-registry`

runner 会在每条结果和 summary metadata 里写入 `evaluation_mode`，避免 fair 结果和 assisted 结果混淆。

### 主要实验结果

| Run | 模式 | Tasks | Exact | Success | Cost | 说明 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_coretools_fair_5x4` | fair | 20 | 12 | 20 | $2.185388 | 迁移 core tools 后的 5x4 fair 基线 |
| `gpt41_claude_proxy_coretools_fair_25x4` | fair | 100 | 47 | 97 | $9.954300 | 当前正式 no-hint probe |
| `gpt41_claude_proxy_opt_nostruct_top2_25x4` | assisted | 100 | 57 | 100 | $9.808574 | 使用 column hints，只能作为 upper bound |

core-tools fair 25x4 分难度结果：

| Level | Tasks | Exact | Cost | 主要问题 |
| --- | ---: | ---: | ---: | --- |
| l0 | 25 | 20 | $2.119966 | 基本稳定 |
| l1 | 25 | 18 | $2.213646 | 基本稳定 |
| l2 | 25 | 8 | $2.321360 | fair 模式下不能暴露 mapping，脏列语义推断不足 |
| l3 | 25 | 1 | $3.299328 | datasource 干扰、脏列、过滤/join 歧义叠加 |

基于当前 fair 25x4 的 400-task 线性成本外推：

```text
$9.954300 / 100 * 400 = $39.82
```

### 验证

- `python -m compileall extraction`
- `rg -n "tableflows\." extraction` 无命中。
- 本地非 LLM smoke：迁移后的 core 能加载 HDR-Bench datasource 并执行 gold SQL。
- Claude SDK + proxy + gpt-4.1 smoke：l0 `spider__aircraft__04821` exact match，token/cost 字段有效。

### 已知问题与下一步优化方向

- l2 在 fair 模式下准确率明显下降，核心原因是不能暴露 `column_mapping_by_split`，需要增强脏列语义推断。
- l3 仍是最大瓶颈，fair full-view datasource 中有干扰文件，当前 heuristic ranking 还不够强。
- Claude SDK 常见 case 仍约有 4 次模型请求；固定 SDK/tool protocol 上下文导致单次请求 input 约 20k tokens。
- 下一步优先做 fair dirty-column inference、l3 datasource ranking，以及减少不必要的 SDK 往返轮数，同时不能重新引入 oracle 信息。

## 2026-06-21 Push 2：Fair 工具增强与 5x4 Ablation

### 本次范围

- 新增 `infer_column_semantics` MCP tool，用 fair 可见信息推断 required columns 与物理列之间的可能对应关系。
- 强化 `rank_datasources`，输出 `likely_role`、`selected_reason`、`excluded_reason`、`risk` 等诊断字段。
- 强化 `diagnose_sql_result`，对空结果、required alias、join 放大、distinct/order 风险给出更具体的修复提示。
- 新增 `--tool-policy`，支持 `baseline`、`semantic`、`ranker`、`diagnosis`、`combined`、`all`。
- MCP server 现在会按 tool policy 裁剪实际注册的工具，避免只裁剪 allowed tools 但仍发送全量 tool schema。
- 默认 `tool_policy` 保持为 `baseline`，因为本轮增强策略没有通过 5x4 gate。

### Fair 边界检查

本轮新增工具只使用：

- question
- required columns
- 实际表名/列名
- dtype
- sample values
- row count
- schema/value overlap

未使用：

- `gold.sql`
- `gold.csv`
- `column_mapping_by_split`
- l3 registry/oracle/trimmed

### 5x4 Ablation 结果

| Run | Tool policy | Tasks | Exact | Success | Cost | 结论 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_coretools_fair_5x4` | old baseline | 20 | 12 | 20 | $2.185388 | 既有 fair 基线 |
| `gpt41_claude_proxy_fair_ranker_baseline_5x4` | baseline + new ranker prefilter | 20 | 12 | 19 | $2.380010 | exact 持平，成本上升 |
| `gpt41_claude_proxy_fair_semantic_5x4` | semantic | 20 | 12 | 17 | $2.384024 | l3 result_empty 增多 |
| `gpt41_claude_proxy_fair_diagnosis_5x4` | diagnosis | 20 | 12 | 19 | $2.279488 | exact 持平，成本略高于旧基线 |
| `gpt41_claude_proxy_fair_combined_tooltrim_5x4` | combined + MCP tool trimming | 20 | 11 | 19 | $2.304750 | 未通过 gate |

### Gate 判断

本轮没有策略超过旧 5x4 fair baseline 的 `12/20`，combined 策略还降到 `11/20`。因此不跑 25x4 fair probe，避免扩大无效成本。

### 观察

- MCP tool trimming 确实降低了 tool schema 数量：l0 smoke 的 `avg_tool_count` 从约 35 降到 29，但由于 Claude SDK 固定上下文仍很大，单 task 成本只小幅下降。
- 当前 `infer_column_semantics` 对脏列能给出候选，但低置信候选噪声较多，可能误导 agent，尤其在 l3。
- `diagnose_sql_result` 更可解释，但模型并不总会在错误时有效利用诊断，因此 exact 暂未提升。
- 强化 ranker 对前 5 个 case 没有带来 l3 exact 提升，说明 l3 问题不只是 top-k 选择，也包括脏列、join 和过滤条件。

### 下一步建议

- 不把 semantic/combined 设为默认主线，继续保留为显式实验开关。
- 下一轮优先离线分析 l2/l3 失败 case 的 schema/sample，先改进 column semantic scorer 的 precision，再重新跑 5x4。
- 可考虑把 `infer_column_semantics` 输出改为“少量高置信候选 + 明确 unsure”，避免把低置信列当 hint。
- l3 ranking 需要引入跨 datasource join/value overlap，而不是只看单 datasource 与 question overlap。
