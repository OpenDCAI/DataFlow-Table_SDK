# DataFlow-Table SDK 取数模块阶段性进展汇报

## 1. 背景与目标

本阶段工作围绕正式仓库 `DataFlow-Table_SDK` 中的取数模块展开。此前我们在旧仓库 `Dataflow-Table` 中已经有传统 Core/LangGraph 取数流程，以及一个早期 Claude SDK 尝试版本。进入正式仓库后，目标不是另起炉灶，而是把旧 Core 中可复用的取数能力迁移到 SDK 仓库，并升级为：

```text
Claude SDK 主 agent + 迁移后的 Core tools + HDR-Bench 评测 runner
```

这样做的核心思路是：

- 旧 Core/LangGraph 提供稳定的功能模块，例如 datasource 加载、schema 构建、SQL 校验、SQL 执行、错误诊断。
- Claude SDK 不再复刻固定 workflow，而是作为主 agent 自主规划工具调用顺序。
- 正式评测必须区分 fair 和 assisted：默认 fair 不暴露 gold、`column_mapping_by_split`、l3 registry/oracle/trimmed 信息。
- 主要评测模型是通过 Claude SDK proxy 调用网关中的 `gpt-4.1`。

## 2. 当前代码结构

正式取数代码全部落在 `DataFlow-Table_SDK/extraction/`，不依赖旧仓库 import。

```text
extraction/
  agents/
    sql_agent.py          Claude SDK 主 agent、prompt、tool policy、token/cost 汇总
  bench/
    run_hdrbench.py       HDR-Bench 批量评测入口
    cost_report.py        cost/token/attempt/by-level 汇总
  core/
    native_engine.py      datasource 加载与 DuckDB 执行
    schema.py             schema context、table profile、join hints
    tooling.py            SQL 执行 payload 和结果 payload
    validation.py         SQL 安全校验和轻量 warning
    error_utils.py        SQL 错误分类
    planning.py           question intent 识别
    retrieval.py          fair schema/sample 检索和候选提示
    routing.py            复杂度和工具策略辅助
    finish.py             输出整理
  tools/
    core_tools.py         MCP tools wrapper 和工具调用 instrumentation
```

当前 pipeline：

```text
HDR-Bench case
  -> run_hdrbench 读取 question / required columns / datasource specs / level
  -> ClaudeSQLAgent 构造 prompt、inline compact schema 和 tool policy
  -> Claude SDK 经 proxy 调用 gpt-4.1
  -> agent 调用 core MCP tools
  -> core tools 在本地加载 datasource 并执行 SQL
  -> runner 本地和 gold.csv 比较，记录 exact / success / tokens / cost / tool history
```

## 3. 已迁移和新增的能力

### 3.1 Baseline core tools

当前正式推荐路径是 `--tool-policy baseline --semantic-judge off`，会启用：

| Tool | 作用 |
| --- | --- |
| `analyze_question` | 识别 join、aggregation、order、distinct、limit 等问题意图 |
| `get_schema_context` | 返回 compact schema、table profile、sample values、join hints |
| `rank_datasources` | 用 fair 信息给 datasource 排序，主要服务 l3 |
| `suggest_join_hints` | 基于列名和样例值 overlap 给 join 候选 |
| `validate_sql` | 拦截非只读 SQL，给明显 SQL 风险 warning |
| `execute_sql` | 本地执行 SQL，返回短 preview，完整结果由 runner 保存和比较 |
| `diagnose_sql_result` | 对空结果、缺 alias、distinct/order/join 风险做诊断 |

这一路径对应目前最强正式 fair 结果。

### 3.2 后续 ablation 工具

为了提升 l2/l3，我们还尝试加入了若干新工具，但它们目前不作为默认主线：

| Tool / Flag | 目的 | 当前结论 |
| --- | --- | --- |
| `infer_column_semantics` | 根据列名、dtype、sample values 推断 dirty column 语义 | 有观测价值，但 agent 不稳定采纳 |
| `infer_query_semantics` | 推断 predicate、filter、order、distinct、aggregation 需求 | 成本增加，25x4 未超过 baseline |
| `infer_query_plan_hints` | 合并 output/predicate/datasource hints，减少多工具调用 | 作为 plancheck 输入保留 |
| `plan_datasource_set` | l3 下按 datasource set 做 coverage planning | 5x4 未带来净提升 |
| `validate_query_plan` | SQL 执行前检查 alias、physical columns、predicate columns、join keys | 能发现部分坏 SQL，但未转化为 exact 提升 |
| `--semantic-judge llm` | 用额外 LLM rerank semantic candidates | 只作为 ablation，不进入默认 fair 主线 |

因此当前代码中保留这些工具，但默认禁用。恢复 baseline 能力和成本时，只需要使用默认配置或显式指定：

```powershell
--tool-policy baseline --semantic-judge off
```

## 4. Fair / Assisted 边界

默认 fair 评测不暴露：

- `gold.sql`
- `gold.csv`
- `column_mapping_by_split`
- l3 registry/oracle/trimmed datasource

以下开关只作为 assisted 或 upper-bound ablation，不作为正式 fair 结果：

- `--use-column-mapping-hints`
- `--l3-use-registry`
- `--semantic-judge llm`

runner 中虽然会读取 gold 文件用于结果比较，但这些信息不会进入默认 agent prompt 或 tools。

## 5. 实验结果

### 5.1 旧 Core/LangGraph 对比

为了和正式 SDK 版对比，我们补跑了旧仓库传统 Core/LangGraph 的 `gpt-4.1 25x4`。

| System | Run | Tasks | Exact | Success | Cost |
| --- | --- | ---: | ---: | ---: | ---: |
| 旧 Core/LangGraph + gpt-4.1 | `gpt41_core_25x4_nocache` | 100 | 29 | 92 | $0.722732 |
| SDK coretools fair baseline + gpt-4.1 proxy | `gpt41_claude_proxy_coretools_fair_25x4` | 100 | 47 | 97 | $9.954300 |

旧 Core 成本明显更低，但准确率较弱，尤其是 l2/l3。SDK baseline 准确率更高，但 Claude SDK/proxy/tool protocol 带来更高 input token 成本。

### 5.2 SDK baseline 25x4

| Level | Exact | Cost |
| --- | ---: | ---: |
| l0 | 20/25 | $2.119966 |
| l1 | 18/25 | $2.213646 |
| l2 | 8/25 | $2.321360 |
| l3 | 1/25 | $3.299328 |
| **Total** | **47/100** | **$9.954300** |

### 5.3 新工具消融结果

| Run | Tasks | Exact | Success | Cost | 结论 |
| --- | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_coretools_fair_25x4` | 100 | 47 | 97 | $9.954300 | 当前推荐 baseline |
| `gpt41_claude_proxy_fair_predicate_combined_25x4` | 100 | 44 | 95 | $12.667254 | 低于 baseline 且更贵 |
| `gpt41_claude_proxy_fair_plancheck_only_5x4` | 20 | 12 | 19 | $2.822236 | 持平 5x4 baseline，但更贵 |
| `gpt41_claude_proxy_fair_plancheck_semantic_5x4` | 20 | 12 | 19 | $3.009626 | 持平 5x4 baseline，但更贵 |
| `gpt41_claude_proxy_fair_plancheck_fastpath_5x4` | 20 | 12 | 19 | $2.510438 | 成本下降一些，但仍高于 baseline |
| `gpt41_claude_proxy_fair_plancheck_l3_setplanner_5x4` | 20 | 12 | 19 | $2.937764 | 持平 5x4 baseline，但更贵 |

结论：新增工具目前没有超过 coretools fair baseline，因此不建议切换默认主线，也不建议现在跑 400-task full run。

## 6. 主要问题分析

### 6.1 成本问题

SDK 版成本高的主要原因不是 schema 本身，而是 Claude SDK 单 task 会产生多次模型请求，并且每次请求包含较大的固定上下文、工具协议和历史上下文。即使 SQL attempts 看起来只有 1 次，底层也可能有多次非零 token 请求。

当前已做的成本控制：

- inline compact schema，减少额外 schema tool 往返。
- preview rows 从较大值压到 3。
- sample values 压到 2。
- execute_sql 只把短 preview 喂回模型，完整结果只在 runner 本地保存和比较。
- 默认禁用 predicate/plancheck/judge 等更贵的实验工具。

### 6.2 l2/l3 准确率问题

l0/l1 相对稳定，主要瓶颈在 l2/l3：

- l2 的 dirty column 需要从物理列名、dtype、sample values 推断真实语义，agent 有时会忽略工具证据，选择自然但错误的列。
- l3 需要在干扰 datasource 中选择正确数据源和 join path，当前 ranking/set planning 仍不够稳定。
- predicate combined 和 plancheck 能暴露一部分错误，但 agent 修复 SQL 时可能把 baseline 原本正确的 dirty SQL 改坏。

因此下一步如果继续优化，不能只堆 prompt 或候选提示，需要更强的计划约束、可验证 join/value evidence，或者减少 Claude SDK 的固定上下文成本。

## 7. 文档和仓库整理

已整理：

- 新增 `extraction/README.md`，说明当前系统 pipeline、结构、baseline tools、新增 ablation tools、实验命令和结果。
- 新增/更新总体报告、优化日志、probe report、迁移说明。
- 将 `docs/` 根目录中的 JSON 实验结果统一移动到 `docs/experiment_results/`。
- 大数据目录 `data/hdrbench_full150_v1/` 不提交到 Git，只保留 `data/README.md` 说明数据放置方式。
- 当前正式仓库取数代码没有旧仓库 `tableflows.*` import。

## 8. 当前推荐命令

```powershell
python -m extraction.bench.run_hdrbench `
  --backend claude `
  --claude-openai-proxy `
  --openai-api-base $env:EVAL_API_BASE `
  --openai-api-key $env:EVAL_API_KEY `
  --openai-target-model gpt-4.1 `
  --bench-root data\hdrbench_full150_v1 `
  --model claude-sonnet-4-5 `
  --limit 25 `
  --levels l0,l1,l2,l3 `
  --run-name gpt41_claude_proxy_coretools_fair_25x4 `
  --max-turns 4 `
  --l3-top-k 2 `
  --tool-policy baseline `
  --semantic-judge off `
  --no-structured-output
```

## 9. 下一步建议

短期建议：

- 保持 `coretools fair baseline` 作为默认正式结果。
- 不直接跑 400 tasks，避免在 l2/l3 尚未突破时扩大成本。
- 后续任何新策略先跑 5x4 gate：不低于 baseline `12/20`，且 l2/l3 有净提升，再跑 25x4。
- 25x4 必须超过当前 baseline `47/100`，且成本不明显高于 `$9.954300`，才考虑替换默认主线。

可能的优化方向：

- 降低 Claude SDK 固定上下文和多轮 tool 协议成本。
- 对 l2 dirty schema 做更可靠的 deterministic semantic alignment，而不是只给 agent 候选提示。
- 对 l3 做更强的 datasource set-level planning 和 join/value overlap 验证。
- 将 plan checker 从“提示工具”升级为更硬的执行前约束，但需要避免把正确 SQL 修坏。
