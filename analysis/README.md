# Insight SDK CC — 基于 Claude Code SDK 的多源异构数据洞察框架

> 在保留原 DataFlow-Table（`newDM/insight`）多阶段分析思想的同时，把底层 agent 执行机制替换为 Claude Code SDK，并补齐工具安全、异构数据、批测追踪、失败修复与可视化报告能力。

---

## 目录

- [1. 项目背景与目标](#1-项目背景与目标)
- [2. 框架总体架构](#2-框架总体架构)
- [3. 核心方法与设计调整](#3-核心方法与设计调整)
- [4. 安装与依赖](#4-安装与依赖)
- [5. 快速上手](#5-快速上手)
- [6. 命令行与脚本一览](#6-命令行与脚本一览)
- [7. 输出格式与产物](#7-输出格式与产物)
- [8. 实验与评测](#8-实验与评测)
- [9. 与原框架的关键差异](#9-与原框架的关键差异)
- [10. 常见问题与注意事项](#10-常见问题与注意事项)

---

## 1. 项目背景与目标

原 DataFlow-Table 中 `newDM/insight` 的实现依赖显式 LangGraph 节点和自定义 agent 基类（`AgentBase` / `DataSourceAgent`），流程控制较重、扩展和调试成本高。新增数据源或修改交叉规则都需要同时改动多个 Python 类。

Claude Code SDK 已经提供了：

- 主控 / 子 agent 调度（`Task` 工具 + `AgentDefinition`）
- 内置工具白名单与权限模式（`allowed_tools` / `disallowed_tools` / `permission_mode`）
- in-process MCP server（`create_sdk_mcp_server`）
- 统一的 transcript / usage / cost 上报

因此本次改造的目标可以概括为：

> **保留原 Insight 的多阶段分析思想，替换底层 agent 执行机制，并补齐工具安全、异构数据、批测追踪、失败修复与可视化报告能力。**

---

## 2. 框架总体架构

### 2.1 目录结构

```text
analysis/
├── insight_entry.py          # 对外入口：InsightEntry.analyze_folder
├── config.py                 # 运行配置（模型、路径、turn 数、白名单、安全配置）
├── __init__.py               # 暴露 InsightEntry
│
├── agents/
│   ├── orchestrator.py       # ClaudeSDKClient 驱动 6 阶段 pipeline
│   └── subagents.py          # datasource / crossover 两个子 agent 定义
│
├── prompts/
│   └── system_prompts.py     # 主控 + 子 agent + REPAIR_PROMPT
│
├── tools/
│   ├── insight_tools.py      # in-process MCP server：表格 / SQLite / 文本 / 图片
│   ├── chart_tools.py        # 8 类图表渲染 + 5 个 MCP plot 工具
│   ├── citation.py           # 证据登记表 + 置信度自动评分
│   └── vision.py             # OpenAI 兼容的视觉模型调用
│
├── utils/
│   └── data_reader.py        # 输入文件分类（tabular / sqlite / text / image）
│
├── reports/
│   └── report_builder.py     # 把 result.json + charts + citations 渲染成 markdown
│
└── bench/
    ├── run_bench.py          # DataCrossBench 批量运行
    ├── score_runner.py       # 对接 Benchmark 打包/eval_with_stratification.py
    ├── cost_report.py        # token / cost / duration 汇总
    ├── rerun_failed.py       # 自动重跑解析失败的样本
    └── merge_results.py      # 合并多个 results-root
```

### 2.2 运行链路

```text
InsightEntry.analyze_folder(folder)
    │
    ├── utils/data_reader.py · folder_signature / list_inputs / resolve_flag_dir
    │       └── 分类 tabular / sqlite / text / image
    │
    └── agents/orchestrator.run_orchestrator
            │
            ├── _build_options → ClaudeAgentOptions
            │       ├── system_prompt = ORCHESTRATOR_SYSTEM (6-stage pipeline)
            │       ├── mcp_servers   = {"insight": build_insight_mcp_server()}
            │       ├── agents        = {"datasource", "crossover"}
            │       ├── allowed_tools = Task + mcp__insight__*
            │       └── disallowed   = Bash / Edit / Write / WebFetch / WebSearch / NotebookEdit
            │
            ├── ClaudeSDKClient
            │       ├── 主控 orchestrator agent（按 6 阶段调用 MCP 工具）
            │       └── 通过 Task 分发到 datasource / crossover 子 agent
            │
            ├── _drain → 收集 transcript / tool_calls / usage / cost / num_turns
            ├── _try_parse → fenced JSON → 失败则 REPAIR_PROMPT 二次解析
            └── 解析失败 fallback：把截断的原始文本塞进 detailed_appendix.unparsed_text
    │
    └── 写入 result.json / transcript.json / usage.json
```

### 2.3 6 阶段 pipeline

主控 agent 在 `ORCHESTRATOR_SYSTEM` 中被约束按以下顺序执行：

| 阶段 | 名称 | 行为 |
| --- | --- | --- |
| 1 | **PROFILE** | `list_flag_inputs` 枚举输入；对表格调 `describe_table` / `list_columns`；对 SQLite 调 `list_sqlite_tables` / `read_sqlite_table`；文本调 `read_text_file`；图片调 `describe_image`（必要时 `extract_image_table`）|
| 2 | **EXPLORATION** | 对每个表格 / SQLite / 抽取表，经 `Task` 分发到 `datasource` 子 agent，输出 3-5 条证据型洞察 |
| 3 | **ANNOTATE** | 把数据源标为 Primary / Secondary（直接度量目标 vs 维度/上下文）|
| 4 | **BG-CROSS** | 把文本与图片背景与表格发现交叉，记录一致 / 矛盾 / 缺失上下文 |
| 5 | **NUM-CROSS** | 选 1-2 个跨源数值问题（比例 / 共享 key 联表 / 前后对比），经 `crossover` 子 agent 校核每个数字 |
| 6 | **VIEW-CROSS** | 合成 4-6 条最终洞察（`Trend / Comparison / Extreme / Attribution`），加上 1-2 句中文摘要 |

> 这相当于把原先的"代码级 workflow"重写成"prompt 约束下的 agent workflow"。流程语义不变，但执行链路改由 Claude SDK 主控 agent 按工具调用和子 agent 调度驱动。

---

## 3. 核心方法与设计调整

### 3.1 内部执行机制：LangGraph → Claude SDK 主控 agent

`InsightEntry` 的对外签名保持向后兼容：

```python
from analysis import InsightEntry

entry  = InsightEntry(model_name="claude-sonnet-4-6", base_savedir="./_results")
result = entry.analyze_folder("/path/to/flag-1")
```

但返回值从旧版的 tuple 风格，统一升级为结构化 dict（见 §7）。

底层不再手写状态机：主控 agent 在 `ORCHESTRATOR_SYSTEM` 中通过 prompt 约束执行 6 阶段；`run_orchestrator` 负责构造 `ClaudeAgentOptions`、消费消息流、解析结果、必要时发起 repair。

### 3.2 引入 Claude SDK 子 agent

`agents/subagents.py` 定义了两个 `AgentDefinition`：

- **`datasource`** — 单数据源分析专家。检查一个 tabular / sqlite / 抽取表，仅允许使用表格类 MCP 工具，输出 3-5 条带 `evidence` 字段的洞察。
- **`crossover`** — 跨数据源数值分析专家。回答比例 / 占比 / 共享 key / 前后对比类问题，每个数字必须通过额外的工具调用验证。

主控 agent 的 `allowed_tools` 包含 `Task`，因此可经 Claude SDK 内置 Task 工具把子任务分发出去，避免单 agent 单线程处理所有细节。子 agent 的 `tools` 字段同时限制了它们能看到的 MCP 工具子集。

### 3.3 工具层：in-process MCP server

`tools/insight_tools.py` 通过 `create_sdk_mcp_server` 注册了一组白名单工具，构成"安全工具调用环境"。它们都是只读 / 计算原语，避免让 LLM 直接生成并执行任意代码。

| 类别 | 工具 | 说明 |
| --- | --- | --- |
| 文件枚举 | `list_flag_inputs` | 列出 flag 文件夹的全部输入并按类别分桶 |
| 表格概览 | `describe_table` / `list_columns` | 行列结构、dtype、样本 |
| 表格计算 | `pandas_query` / `groupby_agg` / `value_counts` / `topk` / `corr` / `time_series` | 经过 cap（默认 50k 行）的只读查询 |
| SQLite | `list_sqlite_tables` / `read_sqlite_table` | 只允许 SELECT 查询 |
| 文本 | `read_text_file` | 字符数预算 `TEXT_FILE_MAX_CHARS=8000` |
| 图片 | `describe_image` / `extract_image_table` / `image_metadata` | 通过 OpenAI 兼容视觉模型描述/抽表 |
| 图表 | `plot_line` / `plot_bar` / `plot_pie` / `plot_scatter` / `plot_hist` | seaborn 主题，每张图同步落 PNG + JSON |
| 证据 | `cite_evidence` | 把 insight ↔ 图表 / 来源 / 工具 / 方法 / 置信度登记进 citation store |

危险工具默认进黑名单（`config.DISALLOWED_TOOLS_DEFAULT`）：
`Bash` / `Edit` / `Write` / `WebFetch` / `WebSearch` / `NotebookEdit`。

### 3.4 异构数据的显式分类

`utils/data_reader.py` 把 flag 文件夹下的 `output/` 输入统一分桶为：

- **tabular**：`.csv / .xlsx / .xls / .json / .jsonl / .ndjson / .parquet`
- **sqlite**：`.db / .sqlite / .sqlite3`
- **text**：`.txt / .md`
- **image**：`.png / .jpg / .jpeg / .bmp / .webp`

主控 agent 在 PROFILE 阶段根据这个分类选择对应工具，避免把 SQLite 当文本读、把 JSON 当 CSV 解析这类常见错误。

### 3.5 输出契约：固定 JSON schema + 两层修复

最终输出必须是一个 fenced JSON block，schema 固定为：

```json
{
  "synthesized_insights": ["Trend: ...", "Comparison: ...", "Extreme: ...", "Attribution: ..."],
  "raw_insights": ["Trend: ..."],
  "summary": "1-2 sentence executive summary in Chinese.",
  "detailed_appendix": {
    "per_source": {"<source name>": {"summary": "...", "insights": ["..."]}},
    "image_findings": ["..."],
    "cross_findings": ["..."]
  }
}
```

`agents/orchestrator.py` 中做了两层解析：

1. **优先解析 fenced JSON**（``` ```json``` ``` 包裹）。
2. **宽松正则兜底**：从全文中扫描包含 `synthesized_insights` 的 JSON 片段。

如果首轮都未匹配到合法 schema，会在同一个 SDK session 内发送 `REPAIR_PROMPT`：

> Your previous final message did not contain a parseable fenced JSON block… STOP CALLING TOOLS. Re-emit the answer as a single fenced ```json``` block following exactly this schema…

若 repair 后仍失败，进入 fallback：

```json
{
  "synthesized_insights": [],
  "raw_insights": [],
  "summary": "<截断后的原始文本>",
  "detailed_appendix": { "unparsed_text": "..." }
}
```

并在 `_meta.artifacts.parse_error` 中记录原因，确保 batch 跑批不会因为单个样本崩掉。

### 3.6 可观测性 & 报告

- 每个 flag 落盘三份文件：`result.json` / `transcript.json` / `usage.json`。
- `cost_report.py` 聚合 token / cost / duration / turns / tool_calls / repaired / parse_error。
- `reports/report_builder.py` 把 `result.json` + `charts/` + `citations.json` 渲染为一份带 KPI / TL;DR / 执行摘要 / 各 prefix 章节 / 跨源发现 / 图片证据 / 风险盲区 / 行动建议 / 数据源汇总 / 输入清单 / 运行元信息 / 引用索引的 markdown 报告。
- `tools/citation.py` 提供 0-5 分的置信度自动评分（样本量 / 直接聚合 / 跨工具一致 / 效应强度 / 窗口稳健），保证每条结论都能找到溯源。

### 3.7 可视化层（chart_tools.py）

视觉系统统一采用 seaborn `whitegrid + talk` 主题，固定一套色板（主蓝 `#2563eb` / 强调绿 `#10b981` / 暖橙 `#f59e0b` / 紫 `#8b5cf6` / 警示红 `#ef4444` + Set2 序列色 + RdBu 发散色），中文字体跨平台回退（PingFang SC → Hiragino → Heiti → Microsoft YaHei → Noto），dpi=160 + `bbox_inches="tight"` 直接嵌 markdown / PPT。

| 类型 | 函数 | 关键改进 |
| --- | --- | --- |
| 折线 | `render_line` | 自动标注峰值/低点；支持双 y 轴；填充阴影 |
| 柱状 | `render_bar` | `highlight_top` 红/橙高亮 1-2 名；条上值标签；横向自适应 |
| 分组柱 | `render_grouped_bar` | A/B 对比专用 |
| 堆叠面 | `render_stacked_area` | 构成随时间演化 |
| 饼/donut | `render_pie` | 默认 donut + 高亮主色；<3% 自动隐藏标签 |
| 散点 | `render_scatter` | 叠加 OLS 趋势线 + 角标 `r` 值 |
| 直方 | `render_hist` | 自带 KDE 曲线 |
| 热力 | `render_heatmap` | RdBu_r 发散色 + 单元格内嵌数值 |

每张图同步落一份 JSON（图表 ID / 标题 / 类型 / 数据来源 / caption / 原始数据切片），引用即可复核数据来源。

---

## 4. 安装与依赖

### 4.1 Python 依赖

主要依赖：

- `claude-agent-sdk`（提供 `ClaudeSDKClient` / `ClaudeAgentOptions` / `AgentDefinition` / `create_sdk_mcp_server` / `tool` 装饰器）
- `pandas` / `numpy`
- `matplotlib` + `seaborn`（图表）
- `openai`（视觉模型调用，可选）
- `Pillow`（`image_metadata` 中的尺寸读取，可选）

### 4.2 环境变量

| 变量 | 用途 | 默认 |
| --- | --- | --- |
| `INSIGHT_SDK_MODEL` | 主控模型 | `claude-sonnet-4-6` |
| `INSIGHT_SDK_FALLBACK_MODEL` | fallback 模型 | `claude-haiku-4-5-20251001` |
| `INSIGHT_SDK_VISION_MODEL` | 视觉模型 | `gpt-4o` |
| `QDF_API_KEY` / `QDF_API_URL` | OpenAI 兼容网关（视觉调用） | — |
| `INSIGHT_SDK_CHART_DIR` | 图表落盘目录 | `./_charts` |
| `INSIGHT_SDK_CITATION_PATH` | citation store 路径 | `./_charts/citations.json` |

> 当 `QDF_API_KEY` / `OPENAI_API_KEY` 都没设时，`describe_image` 会返回 stub 描述，pipeline 不会因此崩溃。

---

## 5. 快速上手

### 5.1 单 flag 分析

```python
from analysis import InsightEntry

entry = InsightEntry(
    model_name="claude-sonnet-4-6",
    base_savedir="./_results",
    max_turns=40,
    subagent_max_turns=12,
)
result = entry.analyze_folder("./DataCrossBench/flag-1")

print(result["summary"])
for ins in result["synthesized_insights"]:
    print("-", ins)
```

产物落在 `./_results/flag-1/`：

```text
flag-1/
├── result.json       # 结构化输出（synthesized_insights / raw_insights / summary / detailed_appendix / meta / _meta）
├── transcript.json   # 全部 assistant 文本 + 工具调用
└── usage.json        # token / cost / duration / num_turns / repaired / parse_error
```

### 5.2 通过 CLI 跑单 flag

```bash
python -m analysis.insight_entry ./DataCrossBench/flag-1 \
    --model claude-sonnet-4-6 --output-mode detailed
```

### 5.3 渲染 markdown 报告

```bash
python -m analysis.reports.report_builder \
    --savedir ./_results/flag-1 \
    --charts-dir ./_charts \
    --out ./_results/flag-1/report.md
```

---

## 6. 命令行与脚本一览

> 下面的命令默认在仓库根目录执行；通过 `python -m analysis.bench.<name>` 触发。

### 6.1 批量跑 DataCrossBench

```bash
python -m analysis.bench.run_bench \
    --bench-root ./DataCrossBench \
    --results-root ./DataCrossBench-Exp-Results/insight_sdk_cc \
    --model claude-sonnet-4-6 \
    --max-turns 40 --subagent-max-turns 12 \
    --max-workers 4 \
    --all
```

flag 选择：`--first N` / `--range START END` / `--flags 1 3 5` / `--all`（互斥）。

### 6.2 评分（对接 GPT-4o judge）

`bench/score_runner.py` 把每个 `flag-*/result.json` 收集成一份 `detailed_results.json`，再调用项目根的 `Benchmark打包/eval_with_stratification.py` 进入既有评测链路：

```bash
python -m analysis.bench.score_runner \
    --results-root ./DataCrossBench-Exp-Results/insight_sdk_cc \
    --score-script ../Benchmark打包/eval_with_stratification.py \
    --out ./detailed_results.json
```

> 也就是说：**生成洞察走 Claude，评分走 GPT-4o。** 评分脚本本身保持不动，确保结果与原 DataFlow-Table 在同一口径下可比。

### 6.3 重跑失败样本

```bash
python -m analysis.bench.rerun_failed \
    --bench-root ./DataCrossBench \
    --results-root ./DataCrossBench-Exp-Results/insight_sdk_cc
```

判定为 failed 的标准：缺 `usage.json`、`usage.json` 解析失败、或 `parse_error` 非空。

### 6.4 合并多个 results-root

```bash
python -m analysis.bench.merge_results \
    --sources ./run-A ./run-B ./run-C \
    --dest ./merged
```

后给的 source 优先级更高。

### 6.5 token / cost / duration 汇总

```bash
python -m analysis.bench.cost_report \
    --results-root ./DataCrossBench-Exp-Results/insight_sdk_cc \
    --out ./cost_summary.json
```

输出每个 flag 的 usage 行 + 一份汇总（总 cost、总 duration、总 turns、总 tool_calls、repaired flags、parse_error flags、各类 token 累计）。

---

## 7. 输出格式与产物

### 7.1 `result.json`

```jsonc
{
  "synthesized_insights": ["Trend: ...", "Comparison: ...", "Extreme: ...", "Attribution: ..."],
  "raw_insights": ["Trend: ...", ...],
  "summary": "<1-2 句中文执行摘要>",
  "detailed_appendix": {
    "per_source": { "<filename>": { "summary": "...", "insights": ["..."] } },
    "image_findings": ["..."],
    "cross_findings": ["..."],
    "report":  { "tldr": [...], "kpis": [...], "drivers": [...], "impacts": [...], "risks": [...], "recommendations": [...] }
  },
  "meta":  { "goal": "...", "classifier_cn": "...", ... },
  "_meta": {
    "flag": "flag-1",
    "model": "claude-sonnet-4-6",
    "fallback_model": "claude-haiku-4-5-20251001",
    "output_mode": "detailed",
    "permission_mode": "bypassPermissions",
    "duration_seconds": 53.21,
    "inputs": [ { "path": "...", "name": "...", "category": "tabular|sqlite|text|image", "size_bytes": 0 }, ...],
    "artifacts": {
      "tool_calls": [...],
      "tool_call_count": 14,
      "usage": { "input_tokens": ..., "output_tokens": ... },
      "cost_usd": 0.0123,
      "duration_ms": 53210,
      "num_turns": 6,
      "repaired": false,
      "parse_error": null,
      "final_text_chars": 2387
    }
  }
}
```

### 7.2 强制约束

- 每条 insight 必须以 `Trend:` / `Comparison:` / `Extreme:` / `Attribution:` 之一开头。
- `synthesized_insights` 是最终的 4-6 条结论；`raw_insights` 可包含早期的单源发现。
- `summary` 必须是中文，1-2 句。
- 主控不允许在 fenced JSON 之外输出散文，避免把摘要塞到 fence 外。

### 7.3 markdown 报告章节（`reports/report_builder.py`）

1. 标题 + 🎯 分析目标
2. KPI 行（HTML 表格）
3. ✨ 核心结论（TL;DR）
4. 📝 执行摘要
5. 🔍 增长驱动 / 🌐 行业影响（可选）
6. `Trend / Comparison / Extreme / Attribution` 四大章节，每条带溯源 blockquote（数据来源 / 方法 / 工具 / 置信度 + 子分项）
7. 🔁 跨数据源发现 / 🖼️ 图片证据
8. ⚠️ 风险与盲区 / 🚀 行动建议
9. 📁 数据源汇总 + 🗂️ 输入文件清单
10. ⚙️ 运行元信息（轮数 / 工具调用 / 成本 / 耗时 / 是否触发 repair）
11. 🔗 引用索引

---

## 8. 实验与评测

### 8.1 评测口径

- **题库**：DataCrossBench（异构多模态多源数据 case）。
- **生成模型**：Claude（默认 `claude-sonnet-4-6`，可通过 `modelOverrides` 映射到 GPT-4o 进行同模对比）。
- **评分模型**：GPT-4o（评分链路沿用 `Benchmark打包/eval_with_stratification.py`，未做改动）。
- **网关**：统一 `http://172.96.141.132:3001/v1`，目标基础模型 `gpt-4o`。
- **并发**：Codex worker = 4，Claude worker = 8。单 case 超时 600 秒。
- **指标**：`Factuality / Completeness / Logic / Insightfulness`。
  - `Factuality = 0.5 × 数值一致性 + 0.5 × 语义事实性`
  - `Overall = 0.30 × Factuality + 0.25 × Completeness + 0.20 × Logic + 0.25 × Insightfulness`
- 解析失败 / 超时 case 一律按 `0` 分计入，避免漏评导致均分虚高。

### 8.2 与原 DataFlow-Table 的对比（DataCrossBench · GPT-4o judge）

| 模型/CLI | Overall Avg. | Overall Hard | 备注 |
| --- | --- | --- | --- |
| DataCross (GPT-4o，原框架) | 基线 | — | LangGraph 显式状态机 |
| **Codex CLI (GPT-4o)** | **0.5211** | 0.4677 | 单次非交互、容错重试 ≤4 轮 |
| **Claude CLI (GPT-4o)** | 略低于 Codex | **0.5354** | 主控 + 子 agent + MCP 白名单 |

主要观察：

- 在基础模型同为 GPT-4o 时，**Codex CLI、Claude CLI、原 DataCross 在异构多模态 benchmark 上差距并不大**，原 DataCross 略高于 Claude CLI。
- **Claude CLI 在"Hard"子集上更稳**：`Overall Hard = 0.5354 > Codex CLI 的 0.4677`，说明在难任务的成功样本上限更高。
- **Codex CLI 的端到端 Overall 略胜**：单次非交互形态在 benchmark 大规模并发下更稳定。
- Claude CLI 通过 `modelOverrides` 把 `claude-sonnet-4-6` 映射到 `gpt-4o`，可在同模型口径下做对照实验。
- Codex 使用 `--image` 真正上传图片；Claude 当前通过 prompt 中的图片绝对路径进行约束。

### 8.3 改造前后的可观测性增益

| 维度 | 原 `newDM/insight` | 新 `analysis/insight_sdk_cc` |
| --- | --- | --- |
| 编排方式 | LangGraph 显式状态机 | Claude SDK 主控 agent + prompt pipeline |
| agent 结构 | Python `DataSourceAgent` + `AgentBase` | SDK `AgentDefinition` 子 agent（datasource / crossover）|
| 工具调用 | AgentBase / LangChain 侧执行 | in-process MCP server 白名单工具 |
| 数据读取 | 读成 DataFrame 或 background knowledge | 显式分类 tabular / sqlite / text / image |
| 图片处理 | 偏 background knowledge | vision tool + 图片表格抽取 |
| 输出格式 | tuple 或 detailed appendix | 固定 JSON schema + `_meta` |
| 失败处理 | 依赖调用链异常 | JSON repair + fallback text |
| 可观测性 | 日志为主 | per-flag transcript / usage / cost / tool stats |
| Benchmark | 脚本较分散 | `run / score / cost / rerun / merge` 成套化 |
| 可视化 | 散落在分析 notebook | 统一 8 类图表 + JSON 数据切片 + citation store |

### 8.4 HDR-Bench 相关说明（取数场景）

`HDR-Bench` 的 holdout 子集共 **56 个 case**，仅评估变体 A，full 视图，每个 case 覆盖 4 个难度档位，**共 56 × 4 = 224 条任务记录**。

CC + GPT-4o 实验设定的两种模式：

1. **代码生成式（codegen）**：模型生成一段执行脚本，沙箱中运行并产出结果；若报错 / 空结果允许带错误摘要**重试 ≤ 4 轮**；偏单次规划的鲁棒性。
2. **交互式 Agent**：允许使用终端 / Python 环境多轮逐步推理；需单列最大轮数与超时。

提示词约束（决定输出是否"可评"）：

- 只读权限，严禁修改原始数据目录
- 结果必须写入指定的单一相对路径 CSV，表头列顺序与交付规格**完全一致**
- 默认按 multiset 严格对应行数与行内容（除非要求去重）
- SQLite / Parquet 必须通过程序库读取，**严禁作为纯文本打开**
- 不得调用任何外部 API 或联网检索

实测表现：在 56 case · 变体 A · full 视图 · codegen 模式下，CC + GPT-4o 在低难度（l0-l1）下表现良好；高难度（l2-l3）出现断崖式下跌，原因在于 codegen 在复杂检索场景下容易产生空表。这部分能力的进一步增强放在后续 skill / benchmark mode 拆解中。

### 8.5 Skill 化（`multi-source-cross-analysis`）

为了在 Claude Code / Codex 中直接复用本框架的分析方法，已经把核心流程沉淀为一个 skill：

```text
multi-source-cross-analysis/
├── SKILL.md                # 技能总说明：定义、职责、触发场景、执行步骤
├── references/             # 标准规范：input-format / analysis-method / output-standard / content-standard
├── assets/                 # 模板：meta-info / analysis-result / final-report
├── scripts/                # 工具脚本：validate_inputs / prepare_workspace / render_report_skeleton
└── (工作区输出)
    ├── input/              # 原始数据
    ├── work/               # 中间分析记录
    └── deliverables/       # analysis_result.json + final_report.md
```

目前该 skill 在 Claude Code / Codex 直接运行 OK，但试跑 Bench 时出现超时——主因是 skill 较"流程代理化"，会诱导 Codex 去做规划 / 验证 / 生成 deliverables / 请求额外输入。在 `codex exec` 这种"单次、非交互、受限工具集"的执行命令下并不适配。

后续准备给它拆一个 **benchmark mode**：只保留 skill 的分析思想，不允许计划工具、用户输入、脚本工作流，方便进入 benchmark 评测。

---

## 9. 与原框架的关键差异

简短对照表（详见 §8.3）：

| 维度 | 原框架 | 新框架 |
| --- | --- | --- |
| 编排 | LangGraph 节点 | 主控 agent + 6 阶段 prompt pipeline |
| 子 agent | Python class | `AgentDefinition` |
| 工具 | LangChain / 自定义 | in-process MCP server 白名单 |
| 异构数据 | 读成 DataFrame | 显式分类 + 专用工具 |
| 输出 | tuple / appendix | 固定 JSON schema + `_meta` |
| 失败 | 依赖异常 | JSON repair + fallback |
| 可观测 | 日志 | transcript / usage / cost / tool stats |
| Benchmark | 脚本分散 | run / score / cost / rerun / merge |
| 报告 | — | KPI / TL;DR / 多章节 + 证据溯源 |

---

## 10. 常见问题与注意事项

- **模型回退**：`DEFAULT_FALLBACK_MODEL = claude-haiku-4-5-20251001`。当主模型不可用时由 SDK 内置回退；不会自动跨厂商切换。
- **图表中文乱码**：`chart_tools._setup_theme()` 已经预置字体回退链，仍出现乱码时可手动安装 `Noto Sans CJK SC`。
- **`pandas_query`/`read_sqlite_table` 行数上限**：默认 `PANDAS_QUERY_ROW_CAP = 50_000`；如需放开请同时评估输出膨胀。
- **`read_sqlite_table` 只允许 SELECT**：传入 `query` 时会校验前缀；否则只能通过 `table` 参数读全表。
- **`describe_image` 无 API key 时**：返回 stub 描述（`[no vision backend] image at <name>`），不阻塞 pipeline。
- **批量并发**：`run_bench.py` 通过 `ProcessPoolExecutor` 实现 flag 级并发；单个 flag 内部仍是单 SDK session。
- **结果落盘目录**：默认 `./DataCrossBench-Exp-Results/insight_sdk_cc`，可通过 `--results-root` 覆盖。
- **图表与 citation 共用目录**：默认 `./_charts`，`INSIGHT_SDK_CHART_DIR` / `INSIGHT_SDK_CITATION_PATH` 可分别覆盖。

---

> 本 README 对应 `analysis/` 目录内的 `insight_sdk_cc` 框架，主要替换并补强原 DataFlow-Table 中 `newDM/insight` 的实现，对外接口与既有 benchmark 评测保持兼容。


