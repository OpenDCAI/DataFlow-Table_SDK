# DataFlow-Table 取数 SDK

本目录是正式仓库中的取数模块。当前定位是：把旧版取数 Core 中可复用的 datasource 加载、schema 构建、SQL 校验、SQL 执行、错误诊断等能力迁移到正式仓库，然后用 Claude SDK 作为主 agent 自主调用这些 core tools 完成 HDR-Bench SQL 取数任务。

当前推荐主线是 `coretools fair baseline`。后续新增的 predicate、plancheck、LLM judge 等工具都保留为显式消融实验，不作为默认路径启用。

## 1. 当前结论

| System | Run | Tasks | Exact | Success | Cost |
| --- | --- | ---: | ---: | ---: | ---: |
| SDK Extraction | `gpt41_claude_proxy_coretools_fair_25x4` | 100 | 47 | 97 | $9.954300 |
| 旧 Core/LangGraph | `gpt41_core_25x4_nocache` | 100 | 29 | 92 | $0.722732 |
| SDK Predicate Combined | `gpt41_claude_proxy_fair_predicate_combined_25x4` | 100 | 44 | 95 | $12.667254 |

分 level 的 SDK baseline 结果：

| Level | Exact | Cost |
| --- | ---: | ---: |
| l0 | 20/25 | $2.119966 |
| l1 | 18/25 | $2.213646 |
| l2 | 8/25 | $2.321360 |
| l3 | 1/25 | $3.299328 |

结论：SDK baseline 比旧 Core 更准，但 Claude SDK/proxy/tool 协议带来明显更高成本。后续新增工具目前没有超过 baseline，因此默认能力和成本应通过 `--tool-policy baseline --semantic-judge off` 恢复到 baseline。

## 2. Pipeline

```text
HDR-Bench case
  -> extraction.bench.run_hdrbench
     读取 question、required columns、datasource specs、level
  -> extraction.agents.sql_agent.ClaudeSQLAgent
     构造 Claude SDK prompt、inline compact schema、tool policy
  -> Claude SDK + Anthropic-compatible endpoint
     实际目标模型由 EXTRACTION_SDK_MODEL / endpoint 映射决定
  -> extraction.tools.core_tools
     暴露 MCP tools 给 agent 调用
  -> extraction.core.*
     迁移后的 Core 功能：schema、routing、planning、validation、execution、diagnosis
  -> DuckDB/native execution
     本地执行 SQL，完整结果不喂回模型
  -> runner 本地评测
     和 gold.csv 比较，记录 exact/success/tokens/cost/tool history
```

这个设计和旧 Core/LangGraph 的主要区别是：旧版是固定 LangGraph pipeline；SDK 版保留旧 Core 的功能模块，但由 Claude SDK 主 agent 自主决定工具调用顺序。正式仓库不依赖旧仓库 import，旧仓库只作为历史实现和对比来源。

## 3. 目录结构

```text
extraction/
  agents/
    sql_agent.py          Claude SDK 主 agent、prompt、tool policy、token/cost 汇总
  bench/
    run_hdrbench.py       HDR-Bench 批量评测入口
    cost_report.py        汇总 cost/tokens/attempts/by-level
  core/
    native_engine.py      datasource 加载与 DuckDB 执行
    schema.py             schema context、table profile、join hints
    tooling.py            execute payload、结果 payload
    validation.py         SQL 安全校验和轻量 warning
    error_utils.py        SQL 错误分类
    planning.py           question intent 识别
    retrieval.py          fair schema/sample 检索和候选提示
    routing.py            复杂度和工具策略辅助
    finish.py             输出整理
  tools/
    core_tools.py         MCP tool wrapper 和 tool-call instrumentation
  config.py               运行配置
  extraction_entry.py     单任务入口
```

评测数据默认放在：

```text
data/hdrbench_full150_v1
```

该数据集不提交到 Git，`.gitignore` 已忽略 `data/hdrbench_full150_v1/`。实验 JSON 报告统一放在 `docs/experiment_results/`，避免和 Markdown 文档混在一起。

## 4. Baseline Tools

`--tool-policy baseline` 是当前正式推荐路径，会注册以下工具：

| Tool | 作用 | 来源/性质 |
| --- | --- | --- |
| `analyze_question` | 识别 join、aggregation、order、distinct、limit 等问题意图 | 迁移 Core 能力 |
| `get_schema_context` | 返回 compact schema、table profile、sample values、join hints | 迁移 Core 能力 |
| `rank_datasources` | 用 fair 信息给 datasource 排序，主要服务 l3 | 迁移并增强的 Core 能力 |
| `suggest_join_hints` | 基于列名和样例值 overlap 给 join 候选 | 迁移 Core 能力 |
| `validate_sql` | 拦截非只读 SQL，给明显 SQL 风险 warning | 迁移 Core 能力 |
| `execute_sql` | 本地执行 SQL，返回短 preview，完整结果由 runner 保存和比较 | baseline 核心执行工具 |
| `diagnose_sql_result` | 对空结果、缺 alias、distinct/order/join 风险做诊断 | 迁移并增强的 Core 能力 |
| `describe_image` | 用视觉模型给出图片（图表/表格/图形）的中文描述 | 图片支持，与 analysis 模块共用视觉网关 |
| `extract_image_table` | 把表格图片抽取成 GitHub-flavored markdown 表格 | 图片支持，非表格图片返回空字符串 |
| `image_metadata` | 返回图片基本信息（字节数、扩展名、分辨率） | 图片支持 |

baseline 的关键约束：

- 不使用 `gold.sql`、`gold.csv`、`column_mapping_by_split`。
- 不使用 l3 registry/oracle/trimmed datasource。
- 不启用 LLM judge。
- 不启用 plan checker 强约束。
- 结果 JSON 中应保持 `evaluation_mode=fair`。

### 4.1 图片取数支持

取数模块支持把图片作为数据源。图片 datasource 不会进入 SQL 执行路径，而是通过三个 MCP 工具处理：

- `describe_image`：用视觉模型给出图片中文说明，覆盖图表类型、横纵轴、关键趋势。用于图表/图形类图片。
- `extract_image_table`：把表格图片抽成 GitHub-flavored markdown 表格，保留列顺序和单位。Agent 拿到 markdown 表格后即可直接回答取数问题。
- `image_metadata`：返回图片元信息，便于做存在性/尺寸校验。

	视觉模型与 analysis 模块共用同一套 Anthropic-compatible endpoint：

| 环境变量 | 用途 | 默认 |
| --- | --- | --- |
| `TABLEFLOW_VISION_MODEL` | 视觉模型名 | `claude-sonnet-4-6` |
| `DF_API_KEY` / `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` | API key | — |
| `DF_API_URL` / `ANTHROPIC_BASE_URL` | base URL | — |

datasource 识别规则：扩展名属于 `.png / .jpg / .jpeg / .bmp / .webp` 或 `spec.type == "image"` 时，会被标记为 image datasource，跳过 native SQL 引擎，仅暴露给 vision 工具。`get_schema_context` 返回的 `tables` 中对图片数据源会附带 `note` 字段提示 agent 使用 `extract_image_table` / `describe_image`。

通过 `ExtractionConfig.enable_image_tools=False` 可以关闭图片工具注册（默认开启）。

## 5. 新增 Ablation Tools

这些工具是后续优化尝试，不删除代码，但默认不启用。

| Tool / Flag | 作用 | 当前结论 |
| --- | --- | --- |
| `infer_column_semantics` | 用列名、dtype、sample values 推断 required column 对应的 physical column | 对部分 dirty schema 有帮助，但 agent 不稳定采纳 |
| `infer_query_semantics` | 进一步推断 predicate、filter、order、distinct、aggregation 需求 | 成本增加，25x4 未超过 baseline |
| `infer_query_plan_hints` | 合并 output/predicate/datasource hints，减少多工具调用 | 作为 plancheck 实验输入保留 |
| `prepare_query_context` | Agent 按需调用；一次返回 compact intent、semantics、datasource/join 证据，只返回候选和风险，不生成 SQL | capability aggregation 主实验工具 |
| `plan_datasource_set` | l3 下按 datasource set 做 coverage planning | 5x4 未带来净提升 |
| `validate_query_plan` | 执行前检查 SELECT alias、physical columns、predicate columns、join keys | 能发现部分坏 SQL，但 agent 修复后未提升 exact |
| `--semantic-judge llm` | 用额外 LLM rerank semantic candidates，只作 ablation | 不进入默认 fair 主线 |
| `--use-column-mapping-hints` | 暴露 benchmark mapping，辅助 dirty column | assisted/upper-bound，不是 fair |
| `--l3-use-registry` | 用 l3 registry/oracle 缩小 datasource | assisted/upper-bound，不是 fair |

后续如果这些工具不能在 25x4 上超过 baseline，就继续保持禁用状态。代码可以留着用于分析和消融，不影响 baseline。

## 6. 消融实验怎么做

消融实验的原则是：同一批 case、同一模型、同一 fair 边界，只改一个 tool policy 或开关。

常用 policy：

| Policy | 含义 |
| --- | --- |
| `baseline` | 当前正式推荐主线 |
| `latency_fast` | 时延消融：复用 inline compact schema，只保留 `execute_sql`；非图片任务执行 SQL 后直接使用 runtime 结果，不再发起最终总结请求 |
| `latency_adaptive` | 时延诊断消融：外部 heuristic 在 fast 与 baseline 间选择；保留但不作为默认 |
| `capability_aggregated` | Agent 自主决定是否请求聚合 evidence，然后自行生成/修复 SQL；只暴露 `prepare_query_context` 与 `execute_sql` |
| `semantic` | 只测试 column semantic inference |
| `predicate` / `coverage` | 测 predicate/query coverage 类工具 |
| `diagnosis` | 只测试增强诊断 |
| `combined` | semantic + predicate + ranker + diagnosis 的组合实验 |
| `plancheck_only` | 只加 SQL plan checker |
| `plancheck_semantic` | plan checker + query plan hints |
| `plancheck_l3_setplanner` | plan checker + l3 datasource set planner |
| `plancheck_fastpath` | l0/l1 走 fast path，l2/l3 才启用 plancheck |

5x4 gate 建议先用小样本：

```powershell
python -m extraction.bench.run_hdrbench `
  --backend claude `
  --claude-openai-proxy `
  --openai-api-base $env:EVAL_API_BASE `
  --openai-api-key $env:EVAL_API_KEY `
  --openai-target-model gpt-4.1 `
  --bench-root data\hdrbench_full150_v1 `
  --model claude-sonnet-4-5 `
  --limit 5 `
  --levels l0,l1,l2,l3 `
  --run-name gpt41_claude_proxy_fair_plancheck_fastpath_5x4 `
  --max-turns 4 `
  --l3-top-k 2 `
  --tool-policy plancheck_fastpath `
  --semantic-judge off `
  --no-structured-output
```

只有当 5x4 不低于 baseline `12/20` 且 l2/l3 有净提升时，才值得扩大到 25x4。当前所有新增工具实验都没有超过 baseline。

## 7. 推荐命令

### 7.1 SDK baseline 25x4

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

### 7.2 生成 JSON cost report

```powershell
python -m extraction.bench.cost_report `
  --run-dir HDRBench-Exp-Results\extraction_sdk\gpt41_claude_proxy_coretools_fair_25x4 `
  --out docs\experiment_results\hdrbench_gpt41_claude_proxy_coretools_fair_25x4_report.json
```

### 7.3 导出逐任务、模型请求和工具调用时延

```powershell
python -m tableflow.extraction.bench.latency_report `
  --run-dir HDRBench-Exp-Results\extraction_sdk\YOUR_RUN_NAME
```

命令会在 run 目录生成：

- `task_timing.csv`：每个任务的总耗时、准确性、请求数、工具数和最终 policy。
- `request_timeline.csv`：每次模型请求的开始时间、真实网关耗时、token 和结束原因。
- `tool_timeline.csv`：每次本地 MCP 工具 handler 的开始时间和执行耗时。
- `latency_summary.json`：任务数、模型请求数、工具调用数和平均任务耗时。

### 7.4 旧 Core 对比命令

旧 Core/LangGraph 对比实验在旧仓库中运行，正式 SDK 仓库只保存对比结论，不依赖旧仓库代码。

```cmd
set EVAL_STRATEGY=core
set EVAL_LEVELS=l0,l1,l2,l3
set EVAL_CASES_LIMIT=25
set EVAL_RUN_SUFFIX=gpt41_core_25x4_nocache
set EVAL_ALLOW_FALLBACK=0
set EVAL_DISABLE_SQL_CACHE=1
set EVAL_MODEL=gpt-4.1
set EVAL_API_BASE=http://123.129.219.111:3000/v1
python bench\test_two_strategies.py
```

## 8. 已完成实验摘要

| Run | Tasks | Exact | Success | Cost | 是否推荐 |
| --- | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_coretools_fair_25x4` | 100 | 47 | 97 | $9.954300 | 是 |
| `gpt41_claude_proxy_fair_predicate_combined_25x4` | 100 | 44 | 95 | $12.667254 | 否 |
| `gpt41_claude_proxy_fair_plancheck_only_5x4` | 20 | 12 | 19 | $2.822236 | 否 |
| `gpt41_claude_proxy_fair_plancheck_semantic_5x4` | 20 | 12 | 19 | $3.009626 | 否 |
| `gpt41_claude_proxy_fair_plancheck_fastpath_5x4` | 20 | 12 | 19 | $2.510438 | 否 |
| `gpt41_claude_proxy_fair_plancheck_l3_setplanner_5x4` | 20 | 12 | 19 | $2.937764 | 否 |

## 9. 当前建议

- 代码保留新增工具，但默认运行必须使用 `--tool-policy baseline --semantic-judge off`。
- 不建议现在跑 400 tasks，因为当前 25x4 的 l2/l3 还没有足够稳定，且成本外推较高。
- 下一轮优化应先在 5x4 中超过 `12/20`，再跑 25x4；25x4 必须超过 `47/100` 且成本不明显高于 baseline，才考虑替换默认主线。
- 文档和实验 JSON 分离：Markdown 报告放 `docs/`，JSON 结果放 `docs/experiment_results/`。
