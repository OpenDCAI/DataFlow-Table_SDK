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

