# processing_sdk_cc 架构说明

## 1. 目标

`processing_sdk_cc` 把 DataFlow-Table processing 任务中的 Claude Agent SDK route 整理成一个
可运行、可复现、可说明的子项目。

它的目标不是重写所有底层逻辑，而是把已经验证过的 SDK route 形成稳定边界：

- 外层：清晰入口、配置、batch runner、summary。
- 中层：沿用 processing CLI 的任务加载、输出目录、trajectory、最终评分。
- 内层：Claude Agent SDK 主控 agent、子 agent、MCP 工具、稳定沙箱、公开 finalizer。

## 2. 总体控制流

```mermaid
flowchart TD
  A["processing_sdk_cc.bench.run_bench"] --> B["ProcessingSDKEntry.run_task"]
  B --> C["tableflows.processing.cli"]
  C --> D["ProcessingRunner"]
  D --> E["sdk_processing strategy"]
  E --> F["SDK workspace copy + manifest"]
  F --> G["ClaudeSDKClient orchestrator"]
  G --> H["MCP table_processing tools"]
  G --> I["Task subagents"]
  H --> G
  I --> G
  G --> J["SDKProcessingPayload final_script"]
  J --> K["stable Python sandbox"]
  K --> L["CSV / workbook public finalizer"]
  L --> M["final artifact"]
  M --> N["offline benchmark eval after finalization"]
  N --> O["run_summary + usage + trajectory"]
```

## 3. 数据流

### 3.1 输入

每个 benchmark task 通常包含：

```text
task_meta.json
raw/
  input files
eval.py
```

`ProcessingRunner` 读取任务文本、score_rule、raw files 和 eval.py。

进入 SDK runtime 后，`runtime.py` 会：

1. 创建隔离 workspace。
2. 复制公开 raw input。
3. 写入 workspace manifest。
4. 构造 `task_objective`、`score_rule`、`workbook_task_contract`、`data_profiling`。
5. 调用 `run_processing_orchestrator`。

### 3.2 Agent 上下文

主控 agent 看到的是公开上下文：

```text
task_objective
public_score_rule_text
workspace_manifest
workbook_task_contract
data_profiling
experience_replay
repair_context（仅公开失败信息）
```

它不能看到 benchmark gold，也不能看到官方 evaluator 的正确答案。官方 evaluator 只在最终
artifact 生成后用于报告。

### 3.3 输出

主控 agent 输出固定结构：

```json
{
  "summary": "...",
  "task_contract": {},
  "operation_plan": [],
  "final_script": "...",
  "output_files": ["gt.csv"],
  "self_checks": [],
  "assumptions": []
}
```

`final_script` 必须保留 processing benchmark 的 CLI 约定：

```text
--input <one-or-more-public-input-files>
--output_path_dir <directory>
```

CSV 任务通常写 `gt.csv`；SpreadsheetBench 写目标 workbook。

## 4. 主控 Agent

主控 agent 由 `tableflows.processing.sdk_runtime.orchestrator` 创建。

它负责：

- 读取 task payload。
- 调用 MCP 工具检查真实表格/workbook。
- 必要时调用子 agent 获取专职审查。
- 合成最终 Python 脚本。
- 在 parse 失败时做 JSON repair。
- 在公开 feedback 下进行有限 repair。

系统 prompt 位于：

```text
tableflows/processing/sdk_runtime/prompts.py
```

## 5. 子 Agent

子 agent 在 `tableflows.processing.sdk_runtime.subagents` 里定义，使用 Claude Agent SDK 的
`AgentDefinition`。

这些 agent 并不是独立进程，而是 Claude SDK 主控 agent 可通过 `Task` tool 调度的专职
上下文。

| 子 agent | 职责 |
| --- | --- |
| `intent_profiler` | 抽取任务意图、必需列、输出约束和歧义点 |
| `plan_decomposer` | 把公开证据组织成操作计划 |
| `csv_rule_binder` | 绑定 CSV 规则、列生命周期、join/groupby 粒度 |
| `csv_schema_projector` | 检查最终列投影、列顺序、helper 列清理 |
| `csv_numeric_order_reviewer` | 检查数值定义、rounding、排序、pivot 方向 |
| `workbook_editor` | 判断 workbook 的公式/value/style/range 编辑策略 |
| `code_generator` | 根据计划和证据生成最终脚本 |
| `artifact_finalizer` | 检查输出文件、路径、schema/range 和提交格式 |

`explicit_subagent_prepass` 会让部分高风险专职 agent 在主控生成代码前先给出报告。

## 6. MCP 工具层

工具白名单位于：

```text
tableflows/processing/sdk_runtime/tools.py
```

工具都是公开输入只读工具：

| 工具 | 用途 |
| --- | --- |
| `list_input_files` | 枚举 workspace 里的公开输入文件 |
| `describe_tabular_input` | 读取 CSV/TSV/XLSX 等表格 schema、null、unique、head |
| `preview_rows` | 查看少量样例行 |
| `column_stats` | 查看某列类型、缺失、唯一值、数值统计 |
| `value_counts` | 查看类别分布 |
| `infer_join_keys` | 根据列名和值重叠推断候选 join key |
| `inspect_workbook` | 查看 workbook sheet 结构 |
| `inspect_sheet` | 查看指定 sheet 的 used range 预览 |
| `formula_cells` | 枚举公式单元格 |

这层工具的作用是把“看真实文件”的能力交给 Claude Agent SDK，而不是让模型只依赖 prompt
里的短 preview。

## 7. 代码生成与执行

当前主路径仍然是 coding 型表格处理：

```text
公开文件检查 -> 计划/专职审查 -> 生成完整 Python 脚本 -> 沙箱执行 -> 检查产物
```

SDK agent 不直接用 Bash/Edit/Write 修改仓库文件。它只输出 `final_script`，由 runtime 写入
任务运行目录后执行。

稳定沙箱负责：

- 固定 Python 执行入口。
- 捕捉 stdout/stderr/returncode。
- 约束 output path。
- 减少 Windows 路径、编码和临时目录问题。

## 8. Public Finalizer

finalizer 是公开、可审计的后处理层，分 CSV 和 workbook：

```text
csv_public_finalizer.py
workbook_public_finalizer.py
```

它解决的是通用工程细节错误，例如：

- 输出文件名或位置不符合 benchmark 约定。
- helper 列泄漏。
- 公开任务文本明确要求的列投影或 workbook range 细节没有落实。
- Excel 公式缓存需要通过真实 Excel COM 重新计算。

这层不能使用 gold，不能读取 evaluator 失败差异，也不能写 task-id fallback。

## 9. Benchmark 边界

运行时边界：

```text
Agent / tools / subagents / sandbox / public finalizer
```

报告边界：

```text
official eval.py / OfflineBenchmarkScorer / score summary
```

官方 evaluator 只在 final artifact 之后运行，用于写 `run_summary.json` 和 batch summary。它不
进入 agent prompt，不进入 repair context。

## 10. 当前子项目文件职责

| 文件 | 职责 |
| --- | --- |
| `processing_sdk_cc/config.py` | 数据集 preset、环境变量读取、runtime env 映射 |
| `processing_sdk_cc/entry.py` | 单任务运行入口，构造 CLI 命令，解析 run summary 和 usage |
| `processing_sdk_cc/bench/run_bench.py` | 批量运行、并发、manifest、dry-run、记录 JSONL |
| `processing_sdk_cc/bench/summarize_results.py` | 汇总 accuracy、成本、token、cache hit |
| `processing_sdk_cc/adapters/sdk_runtime.py` | 标明本子项目和已有 SDK runtime 的对应关系 |
| `processing_sdk_cc/README.md` | 使用说明和面向汇报的结构说明 |

## 11. 后续整合建议

1. 保持 `processing_sdk_cc` 作为 SDK route 的演示和实验入口。
2. 后续若要提交到独立仓库，可以把 `tableflows.processing.sdk_runtime` 移入该子项目，再由旧
   processing CLI 反向调用它。
3. 若继续对齐 DataFlow-Table_SDK 项目，可补：
   - `agents/orchestrator.py` 真正外移；
   - `agents/subagents.py` 真正外移；
   - `tools/processing_tools.py` 真正外移；
   - `bench/score_runner.py` 独立化；
   - `bench/cost_report.py` 独立化。
4. 当前阶段不建议大搬迁，因为已有 benchmark 结果和旧 runner 的 artifact 结构绑定较深。
