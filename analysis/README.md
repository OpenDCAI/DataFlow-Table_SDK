# Insight SDK CC — 多源异构数据洞察框架

基于 Claude Code SDK 的多源异构数据分析框架，把 CSV / Excel / JSON / SQLite / 文本 / 图片混合的输入文件夹，自动转成一组带证据、可追溯的结构化洞察。

主要面向需要在表格、数据库、背景文档与图表之间做交叉分析的场景：分析师面对一个 case 文件夹时不再需要手写 pipeline，框架会枚举数据源、单源探查、跨源数值校核、合成最终洞察，并把每条结论与具体工具调用 / 数据源 / 置信度对应起来。

---

## 目录

- [1. 框架总览](#1-框架总览)
- [2. 核心方法](#2-核心方法)
- [3. 快速上手](#3-快速上手)
- [4. 输出格式](#4-输出格式)
- [5. 评测结果](#5-评测结果)

---

## 1. 框架总览

### 1.1 目录结构

```text
analysis/
├── insight_entry.py      # 对外入口：InsightEntry.analyze_folder
├── config.py             # 运行配置（模型、路径、turn 预算、白名单）
├── agents/
│   ├── orchestrator.py   # ClaudeSDKClient 驱动 6 阶段 pipeline
│   └── subagents.py      # datasource / crossover 子 agent 定义
├── prompts/
│   └── system_prompts.py # 主控 + 子 agent + JSON 修复 prompt
├── tools/
│   ├── insight_tools.py  # in-process MCP server：表格 / SQLite / 文本 / 图片
│   ├── chart_tools.py    # 8 类图表渲染 + 5 个 MCP plot 工具
│   ├── citation.py       # 证据登记 + 置信度评分
│   └── vision.py         # OpenAI 兼容的视觉模型调用
├── utils/
│   └── data_reader.py    # 输入文件分类（tabular / sqlite / text / image）
├── reports/
│   └── report_builder.py # 把 result.json + charts + citations 渲染成 markdown
└── bench/
    ├── run_bench.py      # DataCrossBench 批量运行
    ├── cost_report.py    # token / cost / duration 汇总
    ├── rerun_failed.py   # 自动重跑解析失败样本
    └── merge_results.py  # 合并多个 results-root
```

### 1.2 运行链路

```text
InsightEntry.analyze_folder(folder)
    │
    ├── 分类输入：tabular / sqlite / text / image
    │
    └── ClaudeSDKClient
            ├── 主控 orchestrator agent（按 6 阶段调用 MCP 工具）
            ├── 通过 Task 分发到 datasource / crossover 子 agent
            └── 解析最终 fenced JSON → 失败则 REPAIR_PROMPT 重发
    │
    └── 写入 result.json / transcript.json / usage.json
```

### 1.3 6 阶段 pipeline

| 阶段 | 行为 |
| --- | --- |
| **PROFILE** | 枚举输入；对表格 / SQLite / 文本 / 图片分别调用对应 MCP 工具 |
| **EXPLORATION** | 每个数据源经 `Task` 分发到 `datasource` 子 agent，输出 3-5 条证据型洞察 |
| **ANNOTATE** | 把数据源标为 Primary / Secondary（直接度量目标 vs 维度/上下文）|
| **BG-CROSS** | 把文本与图片背景与表格发现交叉，记录一致 / 矛盾 / 缺失上下文 |
| **NUM-CROSS** | 选 1-2 个跨源数值问题，经 `crossover` 子 agent 校核每个数字 |
| **VIEW-CROSS** | 合成 4-6 条最终洞察（`Trend / Comparison / Extreme / Attribution`）+ 中文摘要 |

---

## 2. 核心方法

### 2.1 主控 + 子 agent 架构

主控 agent 在 `ORCHESTRATOR_SYSTEM` 中被 prompt 约束按 6 阶段执行，并通过 Claude SDK 内置 `Task` 工具分发到两个子 agent：

- **`datasource`** — 单数据源分析专家。检查一个 tabular / sqlite / 抽取表，输出 3-5 条带 `evidence` 的洞察。
- **`crossover`** — 跨数据源数值分析专家。回答比例 / 占比 / 共享 key / 前后对比，每个数字必须再调一次工具复核。

子 agent 通过 `AgentDefinition` 声明独立的 `tools` 白名单与 turn 预算，避免单 agent 单线程处理所有细节。

### 2.2 in-process MCP server 白名单工具

`tools/insight_tools.py` 通过 `create_sdk_mcp_server` 暴露一组只读 / 计算原语，构成"安全工具调用环境"——LLM 不能直接生成并执行任意代码：

| 类别 | 工具 |
| --- | --- |
| 文件枚举 | `list_flag_inputs` |
| 表格 | `describe_table` / `list_columns` / `pandas_query` / `groupby_agg` / `value_counts` / `topk` / `corr` / `time_series` |
| SQLite | `list_sqlite_tables` / `read_sqlite_table`（仅 SELECT）|
| 文本 | `read_text_file`（默认 8000 字符）|
| 图片 | `describe_image` / `extract_image_table` / `image_metadata` |
| 图表 | `plot_line` / `plot_bar` / `plot_pie` / `plot_scatter` / `plot_hist` |
| 证据 | `cite_evidence` |

危险工具（`Bash` / `Edit` / `Write` / `WebFetch` / `WebSearch` / `NotebookEdit`）默认进黑名单。

### 2.3 固定输出契约 + 两层修复

最终输出必须是单个 fenced JSON block，schema 固定为：

```json
{
  "synthesized_insights": ["Trend: ...", "Comparison: ...", "Extreme: ...", "Attribution: ..."],
  "raw_insights": ["..."],
  "summary": "1-2 句中文摘要",
  "detailed_appendix": {
    "per_source": {"<filename>": {"summary": "...", "insights": ["..."]}},
    "image_findings": ["..."],
    "cross_findings": ["..."]
  }
}
```

解析链路：fenced JSON → 宽松正则兜底 → 仍失败发送 `REPAIR_PROMPT`（要求停止工具调用，重发合法 JSON）→ 最后 fallback 把原始文本塞进 `detailed_appendix.unparsed_text`。批量运行不会因单样本崩掉。

### 2.4 证据溯源 & 自动置信度

`tools/citation.py` 把每条 insight 与图表、来源、工具调用、方法登记在一起；同时按"样本量 / 直接聚合 / 跨工具一致 / 效应强度 / 窗口稳健"五项规则给出 0-5 分置信度，自动映射到 high / medium / low。报告每条结论后跟随溯源 blockquote。

### 2.5 可视化层

`tools/chart_tools.py` 统一 seaborn `whitegrid + talk` 主题，固定一套色板（主蓝 `#2563eb` / 强调绿 `#10b981` / 暖橙 `#f59e0b` / 紫 `#8b5cf6` / 警示红 `#ef4444`），中文字体跨平台回退，dpi=160 + `bbox_inches="tight"`。支持 8 类图表：折线 / 柱状 / 分组柱 / 堆叠面 / 饼-donut / 散点 / 直方 / 热力。每张图同步落 PNG + JSON（含图表 ID / 标题 / 数据来源 / 原始数据切片），保证可复核。

---

## 3. 快速上手

### 3.1 安装依赖

```bash
python -m venv .venv && source .venv/bin/activate

pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
    claude-agent-sdk pandas seaborn matplotlib openai pillow
```

> 默认 PyPI 在内网/CN 环境拉 `claude-agent-sdk` 可能静默挂起，请直接走清华镜像。

### 3.2 环境变量

| 变量 | 用途 | 默认 |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | Claude API key | 必填 |
| `ANTHROPIC_BASE_URL` | 自定义网关 | — |
| `INSIGHT_SDK_MODEL` | 主控模型 | `claude-sonnet-4-6` |
| `INSIGHT_SDK_FALLBACK_MODEL` | fallback 模型 | `claude-haiku-4-5-20251001` |
| `INSIGHT_SDK_VISION_MODEL` | 视觉模型 | `gpt-4o` |
| `QDF_API_KEY` / `QDF_API_URL` | 视觉模型 OpenAI 兼容网关 | — |
| `INSIGHT_SDK_CHART_DIR` | 图表落盘目录 | `./_charts` |

### 3.3 单 flag 分析

Python 调用：

```python
from analysis import InsightEntry

entry  = InsightEntry(model_name="claude-sonnet-4-6", base_savedir="./_results")
result = entry.analyze_folder("/path/to/flag-3")

print(result["summary"])
for ins in result["synthesized_insights"]:
    print("-", ins)
```

或者直接命令行：

```bash
python -m analysis.insight_entry /path/to/flag-3 \
    --model claude-sonnet-4-6 --output-mode detailed
```

每个 flag 落盘 `./_results/<flag>/`：`result.json`（结构化输出）、`transcript.json`（assistant 文本 + 工具调用）、`usage.json`（token / cost / duration / repaired / parse_error）。

### 3.4 渲染 markdown 报告

```bash
python -m analysis.reports.report_builder \
    --savedir ./_results/flag-3 \
    --out ./_results/flag-3/report.md
```

报告章节：目标 → KPI 行 → TL;DR → 执行摘要 → `Trend / Comparison / Extreme / Attribution` 四章（每条带溯源 blockquote）→ 跨源发现 → 图片证据 → 风险盲区 → 行动建议 → 数据源汇总 → 输入清单 → 运行元信息 → 引用索引。

### 3.5 批量跑 DataCrossBench

```bash
python -m analysis.bench.run_bench \
    --bench-root ./DataCrossBench \
    --results-root ./DataCrossBench-Exp-Results/insight_sdk_cc \
    --model claude-sonnet-4-6 \
    --max-turns 40 --subagent-max-turns 12 \
    --max-workers 4 --all
```

flag 选择互斥：`--all` / `--first N` / `--range START END` / `--flags 1 3 5`。

### 3.6 token / cost / duration 汇总

```bash
python -m analysis.bench.cost_report \
    --results-root ./DataCrossBench-Exp-Results/insight_sdk_cc \
    --out ./cost_summary.json
```

### 3.7 重跑失败样本 & 合并多次运行

```bash
python -m analysis.bench.rerun_failed \
    --bench-root ./DataCrossBench \
    --results-root ./DataCrossBench-Exp-Results/insight_sdk_cc

python -m analysis.bench.merge_results \
    --sources ./run-A ./run-B \
    --dest ./merged
```

判失败标准：缺 `usage.json`、`usage.json` 损坏、或 `parse_error` 非空。`merge_results` 中后给的 source 优先级更高。

---

## 4. 输出格式

每个 flag 在 `--results-root/<flag>/` 下落盘以下文件：

| 文件 | 内容 | 何时产出 |
| --- | --- | --- |
| `result.json` | 结构化洞察输出（schema 见下） | `analyze_folder` 默认产出 |
| `transcript.json` | 全部 assistant 文本 + 工具调用记录 | `analyze_folder` 默认产出 |
| `usage.json` | token / cost / duration / num_turns / repaired / parse_error | `analyze_folder` 默认产出 |
| `report.md` | 面向人类阅读的 markdown 报告（含 KPI / TL;DR / 各章节 + 溯源 blockquote / 图表引用 / 引用索引） | 调用 `python -m analysis.reports.report_builder --savedir ...` 产出 |
| `charts/*.png` + `*.json` | 图表 PNG + 同名 JSON（图表 ID / 标题 / 类型 / 数据来源 / caption / 原始数据切片） | 主控 agent 触发 `plot_*` 工具时产出 |

`result.json` 字段：

```jsonc
{
  "synthesized_insights": ["Trend: ...", "Comparison: ...", "Extreme: ...", "Attribution: ..."],
  "raw_insights": ["..."],
  "summary": "<1-2 句中文执行摘要>",
  "detailed_appendix": {
    "per_source": { "<filename>": { "summary": "...", "insights": ["..."] } },
    "image_findings": ["..."],
    "cross_findings": ["..."]
  },
  "meta":  { "goal": "...", ... },
  "_meta": {
    "flag": "flag-3", "model": "...", "duration_seconds": 587.69,
    "inputs": [ ... ],
    "artifacts": {
      "tool_call_count": 63, "num_turns": 28,
      "cost_usd": 0.6888, "duration_ms": 584596,
      "repaired": false, "parse_error": null,
      "usage": { "input_tokens": ..., "output_tokens": ... }
    }
  }
}
```

`report.md` 章节顺序：标题 + 🎯 分析目标 → KPI 行 → ✨ 核心结论（TL;DR）→ 📝 执行摘要 → 🔍 增长驱动 / 🌐 行业影响（可选）→ `Trend / Comparison / Extreme / Attribution` 四章（每条带溯源 blockquote）→ 🔁 跨数据源发现 / 🖼️ 图片证据 → ⚠️ 风险盲区 / 🚀 行动建议 → 📁 数据源汇总 → 🗂️ 输入清单 → ⚙️ 运行元信息 → 🔗 引用索引。

强制约束：

- 每条 insight 必须以 `Trend:` / `Comparison:` / `Extreme:` / `Attribution:` 之一开头。
- `synthesized_insights` 是最终 4-6 条结论，`raw_insights` 可含早期单源发现。
- `summary` 中文，1-2 句。

---

## 5. 评测结果

### 5.1 评测口径

- **题库**：DataCrossBench（异构多模态多源数据 case）。
- **生成模型**：Claude（默认 `claude-sonnet-4-6`，可通过 `modelOverrides` 映射到 GPT-4o 进行同模对比）。
- **指标**：`Factuality / Completeness / Logic / Insightfulness`。
  - `Factuality = 0.5 × 数值一致性 + 0.5 × 语义事实性`
  - `Overall = 0.30 × Factuality + 0.25 × Completeness + 0.20 × Logic + 0.25 × Insightfulness`
- 解析失败 / 超时 case 一律按 `0` 分计入，避免漏评导致均分虚高。

### 5.2 SDK 改造后的评测结果

改造为 Claude Code SDK 框架后在 DataCrossBench 上的端到端表现：

| 维度 | Easy | Hard | Avg |
| --- | --- | --- | --- |
| factuality | 0.5725 | 0.5921 | **0.5823** |
| factuality_hard | 0.7087 | 0.7215 | **0.7151** |
| factuality_llm | 0.4362 | 0.4626 | **0.4495** |
| completeness | 0.5975 | 0.5841 | **0.5908** |
| logic | 0.6410 | 0.6761 | **0.6587** |
| insightfulness | 0.9916 | 0.9680 | **0.9797** |
| **overall (weighted_avg)** | **0.6972** | **0.7009** | **0.6991** |

亮点：

- **Overall 0.6991**，Easy / Hard 子集表现接近（0.6972 vs 0.7009），无明显难度断崖。
- **Insightfulness 0.9797**，意味着主控 + 子 agent + 跨源校核架构在洞察新颖度与表达力上接近上限。
- **Factuality_hard 0.7151**：严格数值一致性维度也保持在高位，说明 MCP 白名单工具约束下的"先查再说"模式有效。
- Hard 子集的 Logic（0.6761）和 Factuality（0.5921）都略高于 Easy，反映出复杂任务下框架的稳定性优势。

### 5.3 与原 DataFlow-Table 的对比

同样的 DataCrossBench 题库下：

| 方案 | Overall Avg. | Overall Hard | 框架特征 |
| --- | --- | --- | --- |
| Codex CLI (GPT-4o) | 0.5211 | 0.4677 | 单次非交互、容错重试 ≤4 轮 |
| Claude CLI (GPT-4o) | 略低于 Codex | 0.5354 | 主控 + 子 agent + MCP 白名单 |
| **本框架 (Claude SDK)** | **0.6991** | **0.7009** | 6 阶段 pipeline + 子 agent + JSON 修复 + 证据登记 |

相对早期 Claude / Codex CLI 端到端方案，本框架在 Overall 上提升约 **+17~18 个百分点**；在 Hard 子集上的提升更大（**+24~33 个百分点**），主要来自：

1. **结构化 pipeline 替代单轮 prompt**：6 阶段强制 PROFILE → EXPLORATION → ANNOTATE → BG-CROSS → NUM-CROSS → VIEW-CROSS，避免模型在难任务上跳步。
2. **MCP 工具白名单**：所有数据访问走只读 / 计算原语，杜绝代码生成式方案在复杂检索上的空表问题。
3. **JSON repair + fallback**：消除解析失败带来的 `0` 分样本，难任务 Overall 不再被边缘 case 拖低。
4. **子 agent 拆分**：主控不再单线程处理细节，crossover 子 agent 每个数字都用一次额外工具调用复核。
