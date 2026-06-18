# processing_sdk_cc

`processing_sdk_cc` 是 DataFlow-Table 里 processing 任务的 Claude Agent SDK route 子项目外壳。

它的定位很明确：把目前已经跑过 RITBench / SpreadsheetBench 的 `sdk_processing`
实现整理成一个结构清晰、可以直接运行、方便汇报和后续整合的子项目。底层能力仍然复用
`tableflows.processing.sdk_runtime`，避免复制出第二套逻辑。

## 运行方式

先设置实验室或本地代理接口。不要把 key 写进代码。

```powershell
$env:DF_API_URL="http://127.0.0.1:18080/v1/messages"
$env:DF_API_KEY="<your-lab-key>"
$env:DF_PROCESSING_SDK_MODEL="claude-sonnet-4-6-thinking"
$env:DF_PROCESSING_SDK_EFFORT="low"
```

验证入口和参数，不调用模型：

```powershell
python -m processing_sdk_cc.bench.run_bench --dataset ritbench --tasks T001 T002 --dry-run
```

运行 RITBench 单个或多个任务：

```powershell
python -m processing_sdk_cc.bench.run_bench --dataset ritbench --tasks T001 T071 --max-workers 1
```

运行 SpreadsheetBench 任务：

```powershell
python -m processing_sdk_cc.bench.run_bench --dataset spreadsheetbench --tasks 118-50 --max-workers 1
```

批量任务可以通过 JSON/JSONL manifest 传入：

```powershell
python -m processing_sdk_cc.bench.run_bench --dataset ritbench --manifest configs/splits/rit_search_dev.json --max-workers 2
```

输出默认写入：

```text
artifacts/processing_sdk_cc/<dataset>_<timestamp>/
  config.json
  records.jsonl
  summary.json
  logs/
```

单个任务的完整运行目录仍沿用原 processing CLI：

```text
outcomes/<output_prefix>_<model>_<dataset_label>_rag/<task_id>_<timestamp>/
  run_summary.json
  sdk_processing/
    transcript.json
    usage.json
    result.json
    solution.py
```

## 子项目结构

```text
processing_sdk_cc/
  config.py                  # SDK route 配置、数据集 preset、环境变量映射
  entry.py                   # 单任务入口，调用 processing CLI 的 sdk_processing strategy
  adapters/
    sdk_runtime.py           # 对现有 tableflows.processing.sdk_runtime 的显式映射
  bench/
    run_bench.py             # 批量运行入口，写 records/summary
    summarize_results.py     # 汇总准确率、成本、cache hit 等
  docs/
    architecture.md          # 架构说明和数据流/控制流
```

## 关键实现关系

这个子项目本身是薄封装，真正的 Claude Agent SDK route 在：

```text
tableflows/processing/sdk_runtime/
  runtime.py                 # 从旧 TableState 进入 SDK runtime，再回填 ProcessingResult
  orchestrator.py            # ClaudeSDKClient 主控 agent
  subagents.py               # Claude SDK AgentDefinition 子 agent
  tools.py                   # in-process MCP table_processing 工具
  prompts.py                 # 主控 agent / 子 agent system prompt
  code_hygiene.py            # 稳定 Python 沙箱与代码卫生处理
  csv_public_finalizer.py    # CSV 公开后处理与保守修复
  workbook_public_finalizer.py
  experience_replay.py       # 通用经验回放和任务族提示
```

`processing_sdk_cc` 做的是把这条 route 对外整理成：

1. 可读的配置入口。
2. 可复现的 batch runner。
3. 可汇报的目录结构和架构说明。
4. 与现有 SDK runtime 的明确映射。

## 与 legacy workflow 的边界

运行时入口仍借用 `tableflows.processing.cli` 和 `ProcessingRunner`，原因是 benchmark
加载、输入文件整理、输出目录、trajectory、最终 eval.py 评分都已经在旧工程里稳定存在。

真正求解路径由 `--execution-strategy sdk_processing` 切换到 SDK runtime：

```text
Processing CLI
  -> ProcessingRunner
  -> sdk_processing strategy
  -> SDK workspace copy/profile
  -> ClaudeSDKClient orchestrator
  -> MCP table tools + Task subagents
  -> final Python script
  -> stable sandbox execution
  -> public finalizer
  -> final benchmark scoring after runtime
```

这里的 evaluator/gold 不进入 SDK agent 上下文。评分只在最终产物生成后用于报告。

## 主 agent 和子 agent（pending）

主控 agent 在 `orchestrator.py` 里创建，负责总体流程、工具调用和最终脚本产出。

子 agent 来自 Claude Agent SDK 的 `AgentDefinition`，由主控 agent 通过 `Task` 工具调用：

```text
intent_profiler               # 任务意图和表格画像
plan_decomposer               # 操作计划拆解
csv_rule_binder               # CSV 规则绑定、列生命周期、join/groupby 粒度
csv_schema_projector          # 最终列投影和 helper 列清理
csv_numeric_order_reviewer    # 数值定义、排序、rounding、pivot 方向等
workbook_editor               # xlsx sheet/range/formula/value/style 路线
code_generator                # 根据证据和计划产出最终 Python 脚本
artifact_finalizer            # 检查输出位置、文件名、schema/range
```

部分高风险任务会先跑显式 subagent prepass，把专职报告作为主 agent 的输入，减少主 agent
自由发挥。

## MCP 工具

工具由 `tools.py` 通过 `create_sdk_mcp_server` 暴露给 Claude Agent SDK：

```text
list_input_files
describe_tabular_input
preview_rows
column_stats
value_counts
infer_join_keys
inspect_workbook
inspect_sheet
formula_cells
```

这些工具只读公开输入文件，负责让 agent 看到真实文件状态。最终文件修改不通过 Claude 的
通用 Bash/Edit/Write 工具完成，而是让 agent 输出完整 Python 脚本，再由稳定沙箱执行。

## 稳定沙箱和后处理

SDK route 默认启用稳定 Python 沙箱：

```text
DF_PROCESSING_STABLE_SANDBOX=1
```

它解决的是评测中常见的工程不稳定问题：编码、路径、输出文件名、Windows 环境差异、
pandas/openpyxl 版本细节等。

CSV 和 workbook finalizer 是公开、通用、可审计的后处理层。它们不读取 gold，不读取
evaluator 结果，只基于任务文本、公开输入、生成脚本和输出 artifact 做保守修复。

## 配置项

常用环境变量：

```text
DF_API_URL
DF_API_KEY
DF_PROCESSING_SDK_MODEL
DF_PROCESSING_SDK_FALLBACK_MODEL
DF_PROCESSING_SDK_EFFORT
DF_PROCESSING_SDK_MAX_TURNS
DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS
DF_PROCESSING_SDK_REPAIR_ROUNDS
DF_PROCESSING_SDK_COMPACT_CONTEXT
DF_PROCESSING_STABLE_SANDBOX
DF_SPREADSHEET_EXCEL_RECALC
```

命令行参数可以覆盖这些配置：

```powershell
python -m processing_sdk_cc.bench.run_bench `
  --dataset ritbench `
  --tasks T001 T002 `
  --model claude-sonnet-4-6-thinking `
  --effort low `
  --max-turns 24 `
  --subagent-max-turns 10 `
  --max-workers 2
```

## 当前评测口径

这个子项目只是入口整理；分数仍来自当前 SDK route 的正式 artifact。

已知较稳定结果：

```text
RITBench search-dev/non-holdout 66: 47/66 = 71.21%
SpreadsheetBench aligned 100:      86/100 = 86.00%
SpreadsheetBench expanded 100:    selected 86/100, union upper bound 86/100
```

这些结果包含完整 run summary、usage、transcript 和 artifact hash，可继续用于后续对齐、
消融和报告。
