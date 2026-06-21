# DataFlow-Table SDK 取数评测与优化计划

## 目标

后续正式代码、评测脚本和文档都落在 `DataFlow-Table_SDK` 仓库。旧 `Dataflow-Table` 仓库只作为 HDR-Bench 数据、历史 runner、旧 Core/SDK 实现和报告参考。

本分支目标是把取数能力整理成正式 SDK 路径，并支持 HDR-Bench 上的 gpt-4.1 成本采样、失败分析和迭代优化。

## 与分析 SDK 的关系

正式仓库已有 `analysis/`。分析部分的形态是主 orchestrator 调度 datasource/crossover 等子 agent，并通过 tools 做数据访问和结构化输出。

取数部分 v1 放在 `extraction/`，与 `analysis/` 并列。当前不引入子 agent，采用更轻的结构：

- `extraction/extraction_entry.py`：同步入口，接收 question、datasource specs、required columns，返回 SQL、结果和 usage。
- `extraction/agents/sql_agent.py`：Claude Agent SDK transport 的主 SQL agent，当前可通过本地 Anthropic-compatible proxy 接旧仓库原 gpt-4.1 网关/API。
- `extraction/agents/openai_sql_agent.py`：旧仓库原 gpt-4.1 网关/API 的 direct transport，保留作轻量对照。
- `extraction/tools/sql_tools.py`：in-process MCP tools，提供 `get_schema_context` 和 `execute_sql`。
- `extraction/bench/run_hdrbench.py`：HDR-Bench 批量评测入口。
- `extraction/bench/cost_report.py`：汇总 token、cost、duration、attempts 和失败类型。

旧 LangGraph workflow 不在正式 SDK 路径中继续运行。必要能力会迁移为普通工具函数或 bench utility。

## 当前架构口径

取数 SDK v1 是 “主 SQL agent + SQL MCP tools”：

1. Agent 先调用 `get_schema_context` 获取紧凑 schema、required columns、datasource hints。
2. Agent 生成只读 SQL，并调用 `execute_sql`。
3. Tool 在本进程用 DuckDB 注册 csv/parquet/sqlite datasource 并执行查询。
4. Agent 遇到结构化 SQL 错误或空结果时，在 max turns 内修复。
5. Runner 负责和 gold.csv 做结果比对，并落盘 token/cost/attempts/sql_history。

当前有效 gpt-4.1 SDK 评测主线是 `--backend claude --claude-openai-proxy`：runner 使用 Claude Agent SDK，SDK 请求打到本地 Anthropic-compatible proxy，proxy 再调用旧仓库原有的 OpenAI-compatible gpt-4.1 gateway/API。

## 评测输出字段

每条 task 结果统一包含：

- `success`
- `result_match`
- `match_detail`
- `attempts`
- `execution_time`
- `llm_input_tokens`
- `llm_output_tokens`
- `llm_total_tokens`
- `cost`
- `sql_history`
- `datasource_source`
- `datasource_count`

其中 `success` 表示 SDK 至少成功执行一次 SQL；`result_match` 表示与 HDR-Bench gold.csv 比对通过。

## 运行命令

先做静态检查：

```powershell
python -m compileall extraction
```

运行 25 cases x 4 levels 的 gpt-4.1 probe：

```powershell
python -m extraction.bench.run_hdrbench `
  --bench-root ..\Dataflow-Table\hdrbench_full150_v1 `
  --settings ..\Dataflow-Table\bench\_claude_settings.json `
  --model gpt-4.1 `
  --limit 25 `
  --run-name gpt41_sdk_probe
```

使用 gpt-4.1 驱动 Claude Agent SDK 的评测命令：

```powershell
python -m extraction.bench.run_hdrbench `
  --backend claude `
  --claude-openai-proxy `
  --bench-root ..\Dataflow-Table\hdrbench_full150_v1 `
  --model claude-sonnet-4-5 `
  --limit 5 `
  --run-name gpt41_claude_proxy_probe_5x4
```

使用旧仓库原 gpt-4.1 网关/API 的 direct 对照命令：

```powershell
python -m extraction.bench.run_hdrbench `
  --backend openai `
  --bench-root ..\Dataflow-Table\hdrbench_full150_v1 `
  --model gpt-4.1 `
  --limit 25 `
  --run-name gpt41_openai_probe_25x4
```

生成成本报告：

```powershell
python -m extraction.bench.cost_report `
  --run-dir HDRBench-Exp-Results\extraction_sdk\gpt41_sdk_probe `
  --out docs\hdrbench_gpt41_sdk_probe_report.json
```

如果 probe 的 token 字段有效且成本可控，再跑满 100 cases x 4 levels：

```powershell
python -m extraction.bench.run_hdrbench `
  --bench-root ..\Dataflow-Table\hdrbench_full150_v1 `
  --settings ..\Dataflow-Table\bench\_claude_settings.json `
  --model gpt-4.1 `
  --limit 100 `
  --run-name gpt41_sdk_full
```

## Probe 验收标准

- runner 能正常调用 SDK agent 和 MCP tools。
- 每条有效样本 `attempts > 0`。
- `llm_total_tokens` 和 `cost` 不应全为 0；如果全为 0，先修 modelOverrides/gateway/usage 捕获，不继续 full run。
- 100-task probe 后统计失败类型，重点看：
  - `result_empty`
  - `missing_required_columns`
  - `row_count_mismatch`
  - `partial_match`

## 第一轮优化方向

低风险优先项：

- 保持 `get_schema_context` 紧凑，减少 schema token。
- prompt 明确禁止编造列名，要求 required columns 对齐。
- `execute_sql` 返回结构化 `error_type`，辅助 agent 修复 SQL。
- 空结果时提示先放宽过滤、重检 join 和 datasource 选择。
- l2 暴露列名、dtype、少量样例值和必要 table hints。
- l3 在 schema context 里给出 datasource selection hint，降低干扰文件误选。

## 交付

本分支建议命名为 `feat/extraction-sdk-hdrbench`。周日前优先交付：

- 可运行的正式取数 SDK 路径。
- 25 cases x 4 levels 的 gpt-4.1 probe。
- 第一轮失败分析和优化记录。
- 如果成本和时间允许，再补 100 cases x 4 levels full report。
# Core-to-Claude-SDK Migration Update

新版 `extraction/` 的定位已经调整为旧取数 core 的 Claude SDK 升级版，而不是另起炉灶的轻量重写。

当前主线是：

```text
Claude SDK main SQL agent
  -> extraction/tools/core_tools.py
  -> extraction/core/*
  -> DuckDB/native datasource execution
  -> HDR-Bench runner/cost instrumentation
```

已从旧仓库迁入非 LangGraph 功能模块，包括 datasource/native engine、schema、tooling、validation、error classification、planning、retrieval、routing、finish/state/examples。`graph.py`、`nodes.py`、旧 `InternalSQLBotAgent` 固定 pipeline、默认额外 LLM 调用步骤不进入正式 SDK 主路径。

Claude SDK agent 仍是唯一主 agent。core tools 是它可以自主调用的能力集合，不是强制 workflow。

公平评测默认不暴露 `column_mapping_by_split` 或 l3 registry/oracle 信息。任何使用 `--use-column-mapping-hints` 或 `--l3-use-registry` 的结果都必须标为 assisted/upper-bound ablation。详细迁移映射见 `docs/extraction_core_tools_migration.md`。
