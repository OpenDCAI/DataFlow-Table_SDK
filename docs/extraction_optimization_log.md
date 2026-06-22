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

## 2026-06-21 Push 3：工具调用可观测性与 Fair 推断降噪

### 本次范围

- 新增 `tool_call_history`，每个 Claude SDK MCP tool 被调用时都会记录：
  - tool 名称
  - 调用顺序
  - SQL 参数摘要
  - 返回 payload 摘要
  - 是否为 error
- runner 结果行新增 `tool_call_history`，summary 新增 `tool_call_breakdown`，用于回答“semantic/ranker/diagnosis 到底有没有被 agent 调用、调用后返回了什么”。
- `infer_column_semantics` 改为更保守：
  - `candidates` 只放高置信或少量必要 fallback。
  - 低置信候选放到 `uncertain_candidates`，并明确标注只能作为 hypothesis，不能直接当 column mapping 使用。
  - 继续只使用 fair 可见信息：表名、物理列名、dtype、样例值、row count。
- `rank_datasources` 增加跨 datasource join/value overlap：
  - 检查不同 datasource 之间的列名/token overlap。
  - 检查样例值 overlap。
  - 将 join evidence 写入 `join_candidates`，并小幅影响 datasource score。
- prompt 增加约束：高置信 semantic candidate 可直接使用，高风险候选必须验证后再用。

### 为什么做这一步

上一轮 5x4 ablation 没有提升，一个核心问题是我们无法从结果 JSON 里精确回答“工具是否被调用，以及调用后是否改变了 SQL”。旧的 `llm_request_trace` 只能看到 `tool_use_count`，看不到具体 tool name。  

这一轮先补可观测性，再降低 semantic tool 的噪声，并让 l3 ranking 看跨表 join/value 证据。这样下一轮实验可以分清：

- agent 没有调用工具；
- agent 调了工具但工具没给出有效证据；
- 工具给了证据但 agent 没采纳；
- agent 采纳了证据但证据本身误导。

### 验证

- `python -m compileall extraction` 通过。
- 本地非 LLM smoke 通过：对真实 l0/l2/l3 case 构造 `CoreToolContext`，调用 semantic/rank deterministic tools。
- fair 工具实现仍不读取 `column_mapping_by_split`、gold、l3 registry/oracle；这些只存在 runner 的评测或显式 ablation 路径。

### 下一步

- 用 `--tool-policy semantic/ranker/diagnosis/combined` 各跑小规模 5x4，重点查看 `tool_call_breakdown` 和每条 case 的 `tool_call_history`。
- 若 combined 的 l2/l3 exact 仍不提升，优先分析具体调用链，而不是继续盲目加 prompt。
- 只有当 5x4 gate 超过或至少不低于 `12/20` 且 l2/l3 有净改善时，再跑 25x4。

### 5x4 Instrumented 实验结果

Run:

```text
gpt41_claude_proxy_fair_combined_instrumented_5x4
```

配置：

- `--backend claude`
- `--claude-openai-proxy`
- `--openai-target-model gpt-4.1`
- `--l3-top-k 2`
- `--tool-policy combined`
- `evaluation_mode=fair`

结果：

| Metric | Value |
| --- | ---: |
| tasks | 20 |
| success | 17 |
| exact_match | 12 |
| cost | $2.239712 |
| total_tokens | 1,111,621 |
| request_count | 111 |

分 level：

| Level | Tasks | Exact | Success | Cost | 备注 |
| --- | ---: | ---: | ---: | ---: | --- |
| l0 | 5 | 5 | 5 | $0.416674 | 只调用 `execute_sql`，稳定 |
| l1 | 5 | 5 | 5 | $0.417218 | 只调用 `execute_sql`，稳定 |
| l2 | 5 | 2 | 4 | $0.591706 | aircraft 两个 exact；apartment 仍主要是 row_count/timeout |
| l3 | 5 | 0 | 3 | $0.814114 | 仍是 result_empty/partial/row_count mismatch |

工具调用：

| Tool | Calls |
| --- | ---: |
| `execute_sql` | 21 |
| `infer_column_semantics` | 8 |
| `validate_sql` | 4 |
| `diagnose_sql_result` | 4 |

结论：

- 没有提升不是因为 agent 完全没有调用新工具；`infer_column_semantics` 和 `diagnose_sql_result` 确实被调用了。
- l2 aircraft 的 dirty-column 场景中，agent 能在 fair schema 下写出正确 SQL，说明基础迁移方向是有效的。
- l2/l3 apartment 失败说明当前 semantic tool 只围绕 required output columns 推断，不足以覆盖过滤条件列，例如 bedroom/bathroom/room_count 这类 predicate column。
- l3 ranker 能给出 join/value overlap evidence，但 top-k 仍可能只选到“看起来相关”的表，不能保证过滤字段和 join path 同时完整。
- diagnosis 当前能指出 empty result 的一般原因，但它看不到 gold row count/result，因此无法判断 partial/row_count mismatch 的真实修复方向。

下一步优化应从“required-column semantic inference”扩展到“question predicate semantic inference”：从 question 中抽取过滤/聚合/排序字段需求，给 agent 明确的 candidate predicate columns 和风险提示。

## 2026-06-21 Push 4：Predicate Semantics 与 LLM Judge Ablation

### 本次范围

- 新增 `infer_query_semantics` MCP tool，把语义推断从 required output columns 扩展到 query-level semantics。
- 新增 predicate semantic inference：从 question 中抽取比较、过滤、distinct、ordering 等需求，并基于 fair schema/sample 给出候选 predicate columns。
- 强化 `rank_datasources`：加入 predicate coverage、join/value overlap evidence 和 `coverage_summary`。
- 强化 `diagnose_sql_result`：empty result 时返回 predicate-aware candidates，提示 agent 检查具体过滤列。
- 新增 `--semantic-judge off|llm`，默认 `off`。`llm` 只作为 ablation：它只能重排/标注 deterministic candidates，不生成 SQL，不读取 gold/mapping/oracle。
- 新增 `semantic_judge_history` 和 `semantic_judge_breakdown`，记录 judge 调用次数、token 和成本。

### Fair 边界

本轮 deterministic tools 与 LLM judge 输入都只使用：

- question
- required columns
- 表名、物理列名、dtype
- row count、sample values
- deterministic candidates / coverage summary

未使用：

- `gold.sql`
- `gold.csv`
- `column_mapping_by_split`
- l3 registry/oracle/trimmed datasource

### 5x4 实验结果

| Run | Mode | Tasks | Exact | Success | Cost | 结论 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_coretools_fair_5x4` | baseline | 20 | 12 | 20 | $2.185388 | 既有 fair baseline |
| `gpt41_claude_proxy_fair_combined_instrumented_5x4` | instrumentation | 20 | 12 | 17 | $2.239712 | 持平，证明工具确实被调用 |
| `gpt41_claude_proxy_fair_predicate_combined_5x4` | predicate deterministic | 20 | 11 | 19 | $2.522156 | 未过 gate |
| `gpt41_claude_proxy_fair_predicate_judge_5x4` | predicate + LLM judge | 20 | 11 | 19 | $2.448988 | judge 调用成功但未提升 |

judge ablation 额外统计：

| Metric | Value |
| --- | ---: |
| judge calls | 8 |
| judge applied | 8 |
| judge errors | 0 |
| judge input tokens | 6,852 |
| judge output tokens | 2,911 |
| judge extra cost | $0.036992 |

### 观察

- `infer_query_semantics` 确实被 agent 调用：deterministic run 中调用 8 次，judge run 中调用 8 次。
- LLM judge 也确实被调用且无错误，但没有带来 exact match 提升。
- l0/l1 仍稳定，都是 `5/5`。
- l2 从 baseline 的 `2/5` 降到 `1/5`，主要因为 apartment case 中 agent 仍会把 `apt_type_code`、错误 join path 或错误 dirty field 当成有效路径。
- l3 仍为 `0/5`，失败集中在 `result_empty`、`partial_match`、`row_count_mismatch`。
- 当前 predicate tool 解决了“看见 predicate 候选”的问题，但没有解决“如何强制 agent 按正确证据选择 predicate/join path”的问题。

### Gate 判断

本轮两个新策略都没有超过 5x4 baseline `12/20`，且 l2/l3 没有净改善，因此不跑 25x4，不建议跑 400-task full run。

### 下一步建议

- 不把 predicate/LLM judge 策略设为默认主线，继续保留为显式实验开关。
- 下一轮应从“给候选”转向“验证候选”：例如新增 deterministic query plan checker，在执行 SQL 前检查 SELECT aliases、WHERE predicate columns、JOIN keys 是否全部来自高置信候选。
- 对 l3 需要进一步做 datasource set-level search，而不是让 agent 只看 top-k 单表排序。

## 2026-06-22 补充：Predicate Combined 25x4 实测复盘

### 25x4 结果

应同旧 Core/LangGraph 25x4 做同规模对比，本轮补跑最新版 deterministic predicate combined 策略。该策略仍为 fair 模式，未启用 `column_mapping_by_split`、l3 registry/oracle 或 LLM judge。

| Run | Tasks | Exact | Success | Cost |
| --- | ---: | ---: | ---: | ---: |
| old Core/LangGraph gpt-4.1 | 100 | 29 | 92 | $0.722732 |
| SDK core-tools fair baseline | 100 | 47 | 97 | $9.954300 |
| SDK predicate combined fair | 100 | 44 | 95 | $12.667254 |

predicate combined 分 level：

| Level | Exact | Success | Cost | Tool calls |
| --- | ---: | ---: | ---: | ---: |
| l0 | 20/25 | 25/25 | $2.211568 | 28 |
| l1 | 18/25 | 25/25 | $2.213816 | 28 |
| l2 | 5/25 | 21/25 | $4.172960 | 88 |
| l3 | 1/25 | 24/25 | $4.068910 | 81 |

### 为什么新版不如 baseline

损失集中在 l2。相对 `coretools fair baseline`，predicate combined 在 l2 中有 5 个 case 的 exact 状态发生变化：

| Case | Baseline | Predicate combined | 主要现象 |
| --- | --- | --- | --- |
| `spider__aircraft__04822` | exact | partial | 把正确 dirty column `MATCH.col_887` 换成了更自然但错误的 `MATCH.Country` |
| `spider__assets_maintenance__03144` | exact | partial | 跳过 `Parts` 表，用 `Part_Faults.fault_short_name` 冒充 part name |
| `spider__bike_1__00163` | exact | partial | 把正确输出列 `trip.field_642` 换成 `trip.k0` |
| `spider__body_builder__01158` | exact | partial | 把正确 join key `body_builder.k0` 换成自然列名 `Body_Builder_ID` |
| `spider__behavior_monitoring__03116` | partial | exact | 新工具帮助选对 `Addresses.col_134` |

净效果是 4 个 case 从 exact 变错，只救回 1 个 case，因此总 exact 从 `47/100` 降到 `44/100`。

成本上升的原因也集中在 l2/l3：

- l0/l1 仍基本只调用 `execute_sql`，准确率与 baseline 一样。
- l2 启用 `infer_column_semantics`、`infer_query_semantics`、`validate_sql`、`diagnose_sql_result` 后，tool calls 从简单执行变为 88 次，成本从 baseline l2 的 `$2.321360` 增至 `$4.172960`。
- l3 tool calls 为 81 次，成本从 baseline l3 的 `$3.299328` 增至 `$4.068910`，但 exact 仍为 `1/25`。

结论：当前 predicate/semantic tools 的问题不是“没有被调用”，而是它们给出的候选证据没有成为硬约束。Agent 仍会偏向自然语言列名、自然 join key 或看起来语义更强的字段，导致把 baseline 原本写对的 dirty SQL 改坏。

### 下一步更值得做的优化

短期不建议继续扩大 predicate combined 或 LLM judge。更值得做的是把工具从“提示候选”升级为“约束计划”：

1. 新增 deterministic plan checker。
   - 在执行 SQL 前解析 SELECT、WHERE、JOIN、ORDER BY。
   - 检查输出列是否来自高置信 output candidates。
   - 检查 predicate columns 是否来自高置信 predicate candidates。
   - 检查 join keys 是否有实际 schema/value overlap evidence。
   - 若 SQL 使用低置信自然列名，应返回 warning 或阻止执行。

2. 对 dirty schema 增加 anti-natural-name 规则。
   - l2/l3 中自然列名不一定可靠。
   - 当 dirty key 如 `k0/k1/field_*/col_*` 与 sample/value evidence 更强时，应优先使用 dirty physical columns。
   - 对 `Body_Builder_ID` 这类自然列名，如果 join evidence 弱，应提示不要替代 `k0/k1`。

3. 做 result-sensitive self-check，而不是只做 empty-result diagnosis。
   - 当前成功执行但 partial/row_count mismatch 的 case 没有被有效修复。
   - 可以让 runner 本地返回更多 fair signal：输出列名、row_count、duplicate risk、join expansion risk、selected column value distribution。
   - 不用 gold，也能提示“输出列可能是 id/key 而不是 requested semantic value”。

4. l3 做 datasource set-level planning。
   - 现在 top-k ranking 仍像是单 datasource 排序。
   - 应改成搜索 datasource set 是否同时覆盖 output columns、predicate columns、join keys。
   - 先生成 datasource set plan，再让 agent 生成 SQL，减少干扰文件和不完整 join path。

5. 降低工具成本。
   - predicate/semantic tools 不应默认在所有 l2/l3 case 前置调用。
   - 可以先用 deterministic cheap router 判断是否需要调用。
   - 对明显简单或 baseline 可一次执行的 case，走 baseline fast path。

当前建议：默认主线继续使用 `coretools fair baseline`；predicate combined 保留为 ablation，不作为默认策略。

## 2026-06-22 补充：Plancheck Ablation 与默认策略恢复

### 实现内容

本轮新增了 plancheck 相关实验工具，但不设为默认：

- `validate_query_plan`：执行 SQL 前检查 required aliases、output columns、predicate/join 风险。
- `infer_query_plan_hints`：合并 output/predicate/datasource hints，减少分散工具调用。
- `plan_datasource_set`：尝试对 l3 datasource set 做覆盖评估。
- 新增 tool policy：`plancheck_only`、`plancheck_semantic`、`plancheck_l3_setplanner`、`plancheck`、`plancheck_fastpath`。

这些代码保留为 ablation，不删除；默认正式主线仍为 `--tool-policy baseline`。

### 5x4 实验结果

| Run | Tasks | Exact | Success | Cost | 结论 |
| --- | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_coretools_fair_5x4` | 20 | 12 | 20 | $2.185388 | baseline |
| `gpt41_claude_proxy_fair_plancheck_only_5x4` | 20 | 12 | 19 | $2.822236 | 持平但更贵 |
| `gpt41_claude_proxy_fair_plancheck_semantic_5x4` | 20 | 12 | 19 | $3.009626 | 持平但更贵 |
| `gpt41_claude_proxy_fair_plancheck_fastpath_5x4` | 20 | 12 | 19 | $2.510438 | 成本下降一些，但仍高于 baseline |
| `gpt41_claude_proxy_fair_plancheck_l3_setplanner_5x4` | 20 | 12 | 19 | $2.937764 | 持平但更贵 |

分 level 观察：

- l0/l1 仍稳定，基本为 `5/5`。
- l2 仍为 `2/5`，没有超过 baseline。
- l3 仍为 `0/5`，没有净提升。
- plancheck 可以挡住部分已知翻车 SQL，例如 `MATCH.Country AS Location` 和 `Body_Builder_ID = k1`，但 agent 没有稳定把这些 warning 转化为更高 exact。

### Gate 判断

Plancheck 系列没有通过 5x4 gate：

- exact 没有超过 baseline `12/20`。
- l2/l3 没有净改善。
- 成本全部高于 baseline，其中 semantic/setplanner 明显更贵。

因此不跑 25x4，不跑 400-task full run。正式推荐恢复并固定为 `coretools fair baseline`。

### 当前默认策略

- README、推荐命令和汇报口径统一使用 `--tool-policy baseline`。
- predicate、plancheck、LLM judge 只保留为显式 ablation。
- 这些实验工具不删除，后续如需继续研究可以打开对应 policy，但不得替代默认主线。
