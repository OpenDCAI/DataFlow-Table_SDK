# TableFlow Analysis

面向用户问题的数据分析 Agent。它不会把每个请求都包装成固定报告，而是先用本地规则判断问题复杂度，再选择最合适的执行路径。

## 执行与交付双维分流

| 执行模式 | 适用问题 | 执行方式 | 默认交付 |
|---|---|---|---|
| `quick` | 单一指标、Top N、均值、占比、明确查询 | 单 Agent 定向计算 | 聊天回答 |
| `standard` | 多个相关子问题、比较、解释、趋势和关系分析 | 单 Agent 统一口径核验 | 聊天回答 |
| `expanded` | 开放式多源或异构数据分析 | 独立数据源任务并行，按需跨源核验 | 聊天回答 |

执行模式不决定产物形式。只有用户明确要求正式报告时，`delivery_mode`
才会设为 `report` 并生成 `report.md`；其余情况均为 `chat`。路由不额外
调用模型，判断依据包括当前问题、子问题数量、数据源数量和数据类型。

## 回答原则

- 第一段先回答用户的问题，不先复述流程。
- 章节标题由问题本身决定，不套固定洞察分类。
- 简单问题不生成 `report.md`。
- 重要数字必须关联数据源和计算依据。
- 只在证据支持时给建议；相关性不表述为因果。
- analyze 主链路、子 Agent 和核验 Agent 全部继承同一个模型，不使用 fallback 模型。

## 时延优化

1. 本地零模型路由，省去一次分类调用。
2. 输入 manifest 在调用模型前注入，不再浪费工具回合枚举目录。
3. MCP server 按数据类型裁剪工具列表；表格任务看不到图片/绘图工具。
4. `direct` / `focused` 不启用子 Agent，也不逐文件探索。
5. `deep` 只并行拆分独立数据源任务，最多建议四个 source analyst。
6. 使用 Claude Agent SDK JSON Schema structured output，正常链路不再发送 JSON repair turn。
7. 证据计算使用软/硬收敛边界，并为最终答案单独预留交付回合；这些内部参数不展示给用户。

## 过程事件

每次分析会产生 `analysis_event`：

```json
{
  "type": "analysis_event",
  "seq": 5,
  "phase": "compute",
  "status": "completed",
  "title": "分组计算 · sales.csv",
  "detail": "已完成分组，得到 12 个结果组",
  "elapsed_ms": 4821,
  "duration_ms": 318,
  "tool_name": "mcp__insight__groupby_agg",
  "tool_use_id": "..."
}
```

阶段包括：

- `route`：选择快速、标准或扩展执行模式，以及聊天或报告交付。
- `prepare`：构造 prompt、裁剪候选工具。
- `inspect`：读取表格、数据库、文本或图片。
- `compute`：筛选、聚合、排名、相关性、时间序列。
- `delegate`：扩展分析中的并行子任务。
- `recover`：仅合成恢复或受控升级。
- `needs_input`：缺少字段、文件或业务口径时等待用户选择。
- `synthesize`：组织最终答案。
- `complete`：持久化答案或报告。

前端只展示高层动作和安全的结果摘要，不展示模型隐藏推理。

## 输出结构

```jsonc
{
  "response_type": "direct_answer | brief_analysis | analysis_report",
  "answer": "面向用户的 Markdown 回答",
  "summary": "短摘要",
  "key_findings": [
    {
      "title": "问题相关标题",
      "finding": "带数字和单位的结论",
      "evidence": ["计算或观察依据"],
      "sources": ["sales.csv"],
      "confidence": "high | medium | low"
    }
  ],
  "supporting_details": [],
  "recommendations": [],
  "limitations": [],
  "synthesized_insights": [],
  "raw_insights": [],
  "detailed_appendix": {
    "analysis_plan": [],
    "per_source": {},
    "image_findings": [],
    "cross_findings": []
  }
}
```

`synthesized_insights` 与 `raw_insights` 暂时保留用于 SDK 下游兼容，但其中不再要求任何固定前缀。

## 持久化文件

每次运行保存：

- `result.json`：结构化答案。
- `transcript.json`：模型消息与工具调用。
- `usage.json`：token、费用、路由、TTFT、各阶段及工具时长。
- `events.json`：前端可重放的结构化过程事件。
- `report.md`：仅 `analysis_report` 路径生成。

批量性能汇总：

```bash
python -m tableflow.analysis.bench.cost_report \
  --results-root ./tableflow_runs/analysis \
  --out ./analysis_cost_summary.json
```

汇总结果包含按路径统计的 `route_breakdown`、阶段平均耗时
`phase_average_ms` 和工具 P50/P90 `tool_latency`。

## 使用方式

```python
from tableflow.analysis import InsightEntry

entry = InsightEntry(
    model_name="claude-sonnet-4-6",
    base_savedir="./tableflow_runs/analysis",
)

result = entry.analyze_folder(
    "/path/to/data",
    question="哪个客户贡献了最高收入？",
)
print(result["answer"])
```

强制报告：

```python
result = entry.analyze_folder(
    "/path/to/data",
    question="请形成一份完整的经营分析报告",
    output_mode="report",
)
```

命令行：

```bash
python -m tableflow.analysis.insight_entry /path/to/data --output-mode auto
```

## 主要配置

| 环境变量 | 说明 | 默认 |
|---|---|---|
| `INSIGHT_SDK_MODEL` | analyze 全链路模型 | `claude-sonnet-4-6` |
| `INSIGHT_SDK_CHART_DIR` | 分析图表目录（兼容） | `./_charts` |
| `DF_API_KEY` / `ANTHROPIC_API_KEY` | API Key | 必填 |
| `DF_API_URL` / `ANTHROPIC_BASE_URL` | 自定义网关 | 可选 |

`INSIGHT_SDK_FALLBACK_MODEL` 在 analyze 中不再生效，以保证单模型质量和时延的一致性。
