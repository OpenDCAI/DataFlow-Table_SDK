# DataFlow-Table SDK 项目现状文档

## 1. 当前项目结构

### 1.1 整体分层

项目分为两大部分：**SDK 内核**（`src/tableflow/`，可独立发布的 Python 包）和**前端应用**（`webapp/`，SDK 的消费者）。

```
DataFlow-Table_SDK/
├── src/tableflow/          # SDK 内核（核心包）
│   ├── system/             # 路由编排层（统一入口）
│   ├── extraction/         # 阶段一：取数（NL→SQL）
│   ├── processing/         # 阶段二：表格处理（生成并执行 Python）
│   ├── analysis/           # 阶段三：洞察分析（多源异构 + 报告）
│   └── core/               # 共享工具（配置、日志、视觉、数据加载）
├── webapp/                 # 聊天式 Web 应用
│   ├── backend/            # FastAPI 后端（SSE 流式 + 会话/文件管理）
│   └── frontend/           # React + Vite + TS 前端
├── examples/               # 端到端示例与冒烟测试
├── config.py               # 凭证配置（gitignored）
└── pyproject.toml
```

### 1.2 SDK 内核：四层职责

| 模块 | 职责 | 关键机制 |
|------|------|----------|
| **system** | 自然语言路由编排 | router agent 决定调用哪个/哪些 stage，支持多阶段串联 |
| **extraction** | 从 CSV/SQLite/Parquet 取数 | NL→SQL，单 agent；含 native_engine（纯 SQL 启发式） |
| **processing** | 表格清洗/转换/重塑 | 生成 Python → 沙箱执行 → hygiene 净化 → finalizer 定稿 |
| **analysis** | 问题驱动的数据分析 | direct / focused / deep 三档路由；结构化答案；深度路径按需并行子 agent |
| **core** | 共享基础设施 | 统一日志、凭证解析、Claude 原生多模态视觉 |

### 1.3 路由编排架构（system 层）

采用**双层 agent** 设计，规避了 claude-agent-sdk「子 agent 不能再嵌套」的约束：

```
用户任务（自然语言）
   ↓
router agent（决策层，haiku）—— 选择 stage、组织参数、汇总结果
   ↓ 通过 MCP 工具调用
stage 执行层（extraction / processing / analysis，sonnet）—— 各自完整流水线
   ↓ 产物经 context 自动在 stage 间传递
最终结果（文本摘要 / 数据文件 / 分析报告）
```

- 每个 stage 通过 `asyncio.to_thread` 在独立线程运行，避免事件循环冲突
- stage 间产物（extracted_csv、processed_folder）经 run-scoped context 自动传递
- 新 stage 只需注册 `StageSpec`，无需改动 router 代码

### 1.4 Web 应用架构

```
浏览器（React SPA, :5173）
   │  REST：建会话 / 上传 / 删除 / 下载
   │  SSE： /runs/{id}/stream  ← 实时进度
   ▼
FastAPI（webapp/backend, :8000）
   │  DataFlowSystem.run_async(task, inputs)
   │  日志 handler 挂到 "tableflow" logger → 事件列表 → SSE
   ▼
tableflow SDK
```

- **进度流**：通用 stage 继续转发日志；analysis 额外发送结构化 `analysis_event`，包含真实耗时、工具与子 agent 生命周期，支持刷新重放
- **会话**：内存态，每会话独立 work_dir；刷新可重连进行中的 run
- **文件**：上传可勾选/删除，选中文件隔离到专属目录精确传给 stage
- **产物**：仅展示真正的输出（output/ 数据文件、分析 report.md），过滤内部记账文件

---

## 2. 当前项目问题

### 2.1 各阶段处理速度较慢，体验不佳

**现象**：取数、处理、分析三个环节耗时都偏长，简单任务也要数十秒。

实测数据：

| 环节 | 典型耗时 | 说明 |
|------|----------|------|
| 单次 LLM query 固定开销 | ~6 秒 | API 往返 ~2s + 子进程冷启动握手 ~4s |
| extraction（纯执行） | 12–16s | 不含 router 层 |
| processing（纯执行） | 12–18s | 不含 router 层 |
| analysis（历史基线） | P50 298.3s | 旧固定长链路；新版本已按 direct / focused / deep 分流，待真实流量重建分层基线 |
| router 决策层（已优化前） | 9–37s | 仅「选路 + 汇总」开销 |

**根因（实测拆解，非模型推理慢）**：

1. **双层 agent 架构**：每个任务串了 router 决策层 + stage 执行层两个独立 Claude agent，简单任务被 router 层几乎翻倍。
2. **端点网络延迟**：单次 API 往返 ~2 秒（第三方 ikuncode 端点），一个任务多轮对话累加。
3. **子进程冷启动**：router 和每个 stage 都新起独立的 claude CLI 子进程，各有 ~4 秒握手开销；多阶段链路叠加明显。

**已做的优化**：
- router 改用 haiku 轻量模型做决策（stage 仍用 sonnet 干活），决策开销从 9–37s 降到 ~7s
- analysis 已升级为零模型复杂度路由、按类型裁剪工具、direct/focused 单 Agent、deep 按需并行，并取消正常链路 JSON repair
- 砍掉 proxy retry，恢复快速失败

**仍可优化的方向（待定）**：
- 简单任务跳过 router，后端直接调对应 stage（省 ~10s/任务）
- 纯取数走 extraction 的 native_engine（纯 SQL 启发式，毫秒级，不调 LLM）
- 更换更低延迟的 Anthropic 协议端点（所有环节同比加速）
- 基于新 `usage.json.phase_timings/tool_metrics` 建立线上慢工具熔断与 P90/P99 看板

### 2.2 Visualization：缺少该部分内容

**现状**：可视化能力**部分存在但未接通**，是当前最明显的功能缺口。

具体情况：

1. **图表工具已实现但未产出**：analysis 模块的 `chart_tools.py` 定义了 `plot_line`/`plot_bar`/`plot_pie`/`plot_scatter`/`plot_hist` 等 MCP 工具，但实际运行中 `charts/` 目录为空——图表没有被生成。
2. **报告支持图表嵌入但无图可嵌**：`report_builder.py` 的渲染逻辑支持在 Markdown 报告中嵌入图表（`charts/*.png` + 引用），但因为上游没产图，报告里目前只有文字。
3. **前端无图表展示**：webapp 前端只渲染文字摘要和文件下载卡片，没有任何图表/图像的可视化呈现。
4. **取数/处理无可视化**：extraction 取出的表格、processing 处理后的数据，在前端都只是"可下载文件"，没有表格预览、图表等直观展示。

**影响**：用户拿到的是文字洞察 + 可下载文件，缺少"一眼看懂"的图形化结果，数据分析类产品的核心体验（图表）缺失。

**补全方向（待规划）**：
- 让 analysis 实际调用图表工具产出 `charts/`，并在报告/前端嵌入
- 前端增加表格预览（CSV/Excel 结果直接展示前 N 行）
- 前端渲染分析生成的图表图片
- 考虑交互式图表（而非静态 PNG）

### 2.3 SDK 内核：跨层设计不统一

四个阶段（extraction / processing / analysis）很可能是分别开发后拼装的，**核心基础设施（配置、模型选择、凭证、日志）各层各写一套，缺乏统一约定**。这不影响当前 demo 跑通，但随阶段增多会越来越难维护。

**模型名解析每层一套 env 变量，无法统一覆盖**

| 层 | 读取方式 |
|----|----------|
| extraction | `EXTRACTION_SDK_MODEL` |
| processing | `DF_PROCESSING_SDK_MODEL`，又额外兜底 `DF_MODEL` |
| analysis | `INSIGHT_SDK_MODEL` |
| system 路由 | `DF_ROUTER_MODEL` |

想统一切换所有阶段的模型，得分别设 4 个不同前缀的环境变量；且只有 processing 认 `DF_MODEL`，存在隐式优先级差异。缺一个全局 `DF_MODEL` 贯穿各层的约定。

**凭证解析顺序不一致**（[core/vision.py:53](src/tableflow/core/vision.py#L53)）
`core/config.py` 的优先级是 `DF_API_KEY > ANTHROPIC_API_KEY > ANTHROPIC_AUTH_TOKEN`，而 vision 直接读环境、顺序反过来（`ANTHROPIC_API_KEY > ANTHROPIC_AUTH_TOKEN > DF_API_KEY`），且没走 `core/config.py` 的集中 helper。只设 `DF_API_KEY` 时，取数/处理正常但 vision 可能拿错 key。

**保存目录默认值各不相同**
extraction 默认仍是 benchmark 路径 `./HDRBench-Exp-Results/extraction_sdk`（[extraction_entry.py:22](src/tableflow/extraction/extraction_entry.py#L22)），analysis 是 `./tableflow_runs/analysis`，processing 走 `DF_PROCESSING_SDK_RUN_ROOT`，system 是 `./dataflow_runs`。作为一个统一系统串起来跑时，各阶段产物散落在不同根目录。

**日志初始化依赖入口函数**（仅 4 个 entry 调 `setup_logging()`）
直接 import 子 agent（绕过官方 entry）时日志未配置，看不到任何日志输出，或落到父应用配置的别处。

### 2.4 SDK 内核：遗留假设与未接通能力

**图表渲染函数有实现但未注册成 MCP 工具**（[chart_tools.py:595](src/tableflow/analysis/tools/chart_tools.py#L595)）
`render_heatmap` / `render_grouped_bar` / `render_stacked_area` 都写好了，但 `CHART_TOOLS` 只导出了 line/bar/pie/scatter/hist 五个。即便上游接通了绘图（见 2.2），这三种图也调不到。这是 2.2 可视化缺口的延伸。

**`gt.csv` 假设仍残留在 replay 记忆**（[processing/memory/script_replay.py](src/tableflow/processing/memory/script_replay.py)）
之前已修了 `standalone_runner` 的硬编码接受，但 script_replay 的 `output_files` 默认仍是 `["gt.csv"]`。上一轮若产出 `output.csv`，replay 匹配不上，导致 replay 路径和全新跑的行为不一致。

**ExtractionConfig 的 vision_model 字段未被使用**（[core_tools.py:1749](src/tableflow/extraction/tools/core_tools.py#L1749)）
`ExtractionConfig` 存了 `vision_model` 字段，但取数工具调 `_describe_image()` 时没把它传下去，永远用 `core/vision.py` 的全局默认。自定义 vision 模型被静默忽略。

### 2.5 SDK 内核：错误处理与健壮性

**大量 `except Exception` 静默吞掉错误**（如 [core_tools.py:64](src/tableflow/extraction/tools/core_tools.py#L64)，全仓 150+ 处）
"数据源缺失"、"网络超时"、"逻辑 bug" 最终都表现为返回 `None` 或 `{}`，无法区分是该重试、该上报、还是用户输入错误。vision 失败也一律返回 `None`，调用方分不清是 API 挂了还是图片路径不存在。

**stage 间产物校验薄弱**（[stages.py:33](src/tableflow/system/stages.py#L33)）
`extraction_result_to_csv` 不校验 `data["data"]` 与 `data["columns"]` 是否存在、长度是否匹配，缺列时抛的是难懂的 `KeyError` 而非清晰报错。

**stage 间通过 context dict 隐式耦合**（[stages.py:88](src/tableflow/system/stages.py#L88)）
extraction 把 `context["extracted_csv"]` 塞进上下文，processing 再取出当兜底输入。没有任何 schema 或文档说明每个 stage 必须读/写哪些 context key，重排或跳过 stage 时易静默失败。

**处理子进程无系统级超时**（[processing/entry.py:40](src/tableflow/processing/entry.py#L40)）
超时只在单次 `subprocess.run` 内部生效；多次 repair 重试时每次各算一份超时，总时长可超出任何系统级期望，挂死的脚本能长时间占住整个处理任务。

**三层 asyncio 嵌套，event loop 兜底脆弱**（[stages.py:5](src/tableflow/system/stages.py#L5)）
`system.run() → asyncio.run` → router 异步上下文 → `asyncio.to_thread` → stage 内部又 `asyncio.run`。每层都得防"loop already running" 并各写一套手动新建 loop 的兜底；在已有事件循环的宿主（Jupyter/FastAPI/父 agent）里，thread-local loop 状态可能串台。

### 2.6 本轮已修复

- **vision 凭证解析对齐**：`core/vision.py` 改为走 `core/config.py` 的 `get_api_key()` / `get_base_url()`，与取数/处理/分析完全一致（`DF_API_KEY > ANTHROPIC_API_KEY > ANTHROPIC_AUTH_TOKEN`），删掉了反序直读环境的旧逻辑。
- **`gt.csv` replay 残留清除**：`script_replay.py` 的 `output_files` 默认不再凭空填 `["gt.csv"]`，记录里没有就是空，replay 路径与全新跑行为一致。
- **三个图表工具接通**：`render_heatmap` / `render_grouped_bar` / `render_stacked_area` 已包装成 `plot_heatmap` / `plot_grouped_bar` / `plot_stacked_area` MCP 工具并注册进 `CHART_TOOLS` 和 analysis 的 allowed_tools 白名单。
- **ExtractionConfig.vision_model 接通**：`CoreToolContext` 新增 `vision_model` 字段，由 `sql_agent` 从 config 传入并下发给 `describe_image` / `extract_image_table`，自定义 vision 模型不再被忽略。

---

## 3. 小结

项目主体架构清晰、分层合理：SDK 内核三阶段独立可用 + 路由层灵活编排，Web 应用通过公共入口消费 SDK 且不侵入内核。当前主要短板：**性能体验**（双层 agent + 端点延迟 + 子进程冷启动，已部分优化）、**可视化缺失**（图表能力已具雏形但未接通），以及 **SDK 内核跨层不统一**——配置/模型/凭证/日志各层各写一套，加上遗留 benchmark 假设和较弱的错误处理，是系统走向可维护、可发布前需要收敛的内部债务。
