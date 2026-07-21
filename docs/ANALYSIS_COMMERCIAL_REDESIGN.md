# Analyze 商业化改版设计与实现

## 1. 改造目标

本次改造解决三个直接影响商业体验的问题：

1. 回答不再围绕固定洞察标签组织，而是围绕用户的问题、计算口径和决策需要组织。
2. 简单分析不再支付完整多 Agent 流程的时延成本。
3. 用户在等待期间能看到真实、可重放、可审计的执行过程。

## 2. 历史时延基线

从 `tableflow_runs/webapp/*/analysis/*/usage.json` 读取到 6 次有效历史运行：

| 指标 | 历史值 |
|---|---:|
| SDK 链路平均耗时 | 323.3 秒 |
| SDK 链路中位耗时 | 298.3 秒 |
| 最短 / 最长 SDK 耗时 | 98.1 / 520.7 秒 |
| 平均工具调用 | 30.7 次 |
| 平均 Agent 回合 | 11.5 回合 |
| 平均单次成本 | $1.5780 |
| 触发 JSON repair | 4 / 6 |
| repair 后仍解析失败 | 3 / 6 |

运行日志还出现过一次 3309.8 秒的墙钟耗时，说明 provider/CLI 等待和 SDK 统计耗时之间存在显著盲区。旧日志只记录 analyze 开始、repair、结束，无法定位时间究竟消耗在模型首包、工具、子 Agent 还是格式修复。

## 3. 新架构

```text
用户当前问题 + 文件 manifest
            │
            ▼
本地复杂度路由（零模型调用）
   ├── direct  ── 单 Agent / 1-4 工具 ── 直接回答
   ├── focused ── 单 Agent / 定向核验 ── 简要分析
   └── deep    ── 独立子任务并行 ────── 问题型报告
            │
            ▼
SDK JSON Schema 结构化输出
            │
            ├── answer 直接进入对话
            ├── evidence 写入 result.json
            ├── events 写入 events.json / SSE
            └── 仅 deep 生成 report.md
```

### 3.1 路由策略

路由器位于 `analysis/routing.py`，不调用模型。

- 明确单指标、Top N、均值、总量、占比等问题进入 `direct`。
- 明确比较、解释、趋势问题进入 `focused`。
- 开放式多源探索或明确要求报告进入 `deep`。
- “简单/快速/初步分析”即使有多个文件，也优先进入 `focused`。

路由结果写入 `_meta.route` 和 `usage.json.route`，方便线上按路径统计成功率、时延和成本。

### 3.2 单模型策略

analyze 主 Agent、source analyst 和 cross validator 都使用 `model="inherit"`，且 `fallback_model=None`。这样可以避免：

- 不同模型在数字严谨度和写作风格上的漂移；
- fallback 切换导致的不可解释时延；
- 多模型成本难以归因。

### 3.3 工具候选裁剪

MCP server 不再给每个任务暴露全量工具：

- 表格任务只暴露表格读取、筛选、聚合、排名、相关和时间序列。
- SQLite 任务只增加数据库工具。
- 文本和图片工具仅在对应文件类型存在时出现。
- direct/focused 不暴露 Agent 工具。
- 绘图工具不进入 analyze 默认候选；图表请求由 visualization stage 负责。

这既缩短工具描述上下文，也降低模型误选工具的概率。

### 3.4 并行策略

只有 `deep` 启用子 Agent。提示词要求：

- 先拆解独立的数据源问题；
- 最多四个 source analyst；
- 独立 Agent 调用在同一轮发出，由 SDK 并行执行；
- cross validator 只用于会影响最终结论的跨源数字，不为满足流程而调用。

这保留复杂任务的分析上限，同时避免简单请求经历“逐源分析 → crossover → 汇总”的固定长链路。

### 3.5 结构化输出与失败降级

输出改用 Claude Agent SDK `output_format=json_schema`：

- 正常链路直接读取 `ResultMessage.structured_output`；
- 不再追加一次 repair 模型调用；
- 网关不返回 structured output 时，才从最终文本做本地 JSON 解析；
- 仍失败时保留原始答案文本，不返回空洞察数组。

## 4. 回答产品形态

### 4.1 direct_answer

适合“平均收入是多少”“Top 5 客户是谁”。第一句直接给数字或名单，随后说明口径、来源和必要限制。不生成报告。

### 4.2 brief_analysis

适合“比较不同渠道的转化差异”“简单看一下这些数据”。围绕问题给 2–5 个关键发现和必要的解释，不逐文件罗列。不生成报告。

### 4.3 analysis_report

适合“全面分析”“形成经营分析报告”。报告结构为：

1. 用户问题
2. 结论先行
3. 问题相关的关键发现
4. 证据与数据源
5. 跨源核验
6. 建议（有证据时）
7. 边界与限制

章节不依赖固定洞察标签。

## 5. 过程展示协议

参考 Data-Agent-Platform 的 `tool_use/tool_result` 分段方式，本项目使用更适合现有 SSE 重连架构的 `analysis_event`：

- 每个事件包含严格递增的 `seq`、真实 `elapsed_ms`、阶段、状态和人话摘要。
- 工具事件带 `tool_use_id`，前端可合并 started/completed。
- 子 Agent 事件带 `agent_id`，并行任务可独立追踪。
- 工具结果只展示行列数、分组数、匹配数等安全摘要，不展示隐藏推理。
- RunState 继续采用 append-only 事件列表，刷新页面后可以完整重放。

前端展示：

- 折叠头：当前动作、路由类型、工具次数、并行任务数、真实耗时。
- 展开后：路由、准备、读取、计算、并行、回答、交付时间线。
- 完成后过程仍保留，便于审计和建立信任。

## 6. 可观测性

`usage.json` 新增：

- `duration_api_ms`
- `ttft_ms`
- `route`
- `phase_timings`
- `tool_metrics`
- `event_count`

`events.json` 保存完整过程事件。建议线上看板按 route 分组统计 P50/P90/P99、首包时延、工具耗时、工具失败率、每次工具数、Agent 回合、成本和结构化输出失败率。

## 7. 建议商业 SLA（需真实流量校准）

| 路径 | 首个过程事件 | 目标 P50 完成时延 | 目标工具数 |
|---|---:|---:|---:|
| direct | < 1 秒 | 15–45 秒 | ≤ 4 |
| focused | < 1 秒 | 30–90 秒 | ≤ 10 |
| deep | < 1 秒 | 90–240 秒 | ≤ 24 |

这些是产品目标，不是本次静态测试可以证明的实测结果。上线后应以 `usage.json` 和 `events.json` 形成按路由分层的真实基线。

## 8. 后续增强

- 对常见 CSV/Excel 建立上传时轻量 profile 缓存，进一步减少首次 `describe_table`。
- 基于历史 tool_metrics 做慢工具熔断和超时策略。
- 对 direct/focused 增加答案数字的确定性复算器。
- 线上持久化 RunState，支持多实例部署和长期审计。
