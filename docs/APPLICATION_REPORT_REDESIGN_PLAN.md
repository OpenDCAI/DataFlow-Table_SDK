# 应用型分析报告逻辑重设计计划

> 状态：已由 `docs/ANALYSIS_COMMERCIAL_REDESIGN.md` 的三档动态路由与问题型报告方案实现。本文件保留为历史设计记录，当前代码不再使用这里描述的过渡结构。

## 背景

当前 analysis 链路的 `summary / synthesized_insights / report.md` 设计主要服务 benchmark：要求产出 4-6 条洞察，并覆盖 `Trend / Comparison / Extreme / Attribution` 四类。这种结构有利于打分和覆盖率评估，但在真实应用里会显得模板化：

- 用户的问题不一定需要四类洞察，有时只需要一个结论、一个风险排查或一个决策建议。
- 报告章节固定，容易把数据硬塞进趋势、对比、极值、归因。
- `summary` 偏执行摘要，缺少“直接回答用户问题”的位置。
- `report_builder.py` 依赖 prefix 分组，导致最终 Markdown 很像评测报告，而不是业务报告。

## 目标

新报告逻辑要从“覆盖四种 insight 类型”转为“面向任务的应用回答”：

1. 先回答用户到底问了什么，而不是先展示工具发现。
2. 根据任务类型动态组织章节，不强制出现固定 insight taxonomy。
3. 保留证据、置信度、引用和图表，但放在支持结论的位置。
4. 输出可以直接用于业务讨论、排查、汇报或下一步操作。
5. 兼容现有 `result.json` 和 `report.md`，允许渐进迁移。

## 新的报告输出模型

建议在 `result.json` 中新增 `application_report` 字段，保留旧字段用于兼容：

```json
{
  "summary": "一句话直接回答用户问题",
  "synthesized_insights": ["兼容旧 UI 的简短结论"],
  "application_report": {
    "task_understanding": "系统对用户问题的理解",
    "answer": {
      "headline": "最重要结论",
      "confidence": "high|medium|low",
      "why": "为什么可以这样判断"
    },
    "key_findings": [
      {
        "title": "发现标题",
        "finding": "具体发现",
        "evidence": "关键数字、样本或来源",
        "impact": "对用户目标的影响",
        "confidence": "high|medium|low",
        "charts": ["chart_id"]
      }
    ],
    "recommended_actions": [
      {
        "action": "建议动作",
        "reason": "为什么建议这样做",
        "priority": "high|medium|low"
      }
    ],
    "limitations": ["数据缺口、样本限制、无法验证的假设"],
    "next_questions": ["建议用户继续追问的问题"]
  }
}
```

## 任务类型驱动的章节策略

报告不再按 `Trend / Comparison / Extreme / Attribution` 固定分组，而是先识别任务意图，再选择章节模板。

| 任务意图 | 适用场景 | 推荐章节 |
| --- | --- | --- |
| answer | 用户问一个具体问题 | 直接回答、证据、影响、限制 |
| diagnose | 用户要找原因或异常 | 现象、可能原因、证据链、排查建议 |
| compare | 用户要比较对象 | 对比结论、差异表、解释、建议 |
| monitor | 用户关注指标变化 | 指标状态、变化、异常、后续关注 |
| decision | 用户要决策支持 | 推荐方案、取舍、风险、下一步 |
| explore | 用户泛化地要求分析 | 数据概览、关键发现、值得深挖的问题 |

每个报告可以只选 3-5 个最相关章节，不需要铺满所有类型。

## Markdown 报告建议结构

默认结构：

1. `# <任务化标题>`
2. `## 结论`
   - 一句话回答用户问题。
   - 标注置信度。
3. `## 关键发现`
   - 3-5 条，每条包含发现、证据、影响。
   - 图表和引用跟随具体发现出现。
4. `## 建议动作`
   - 只有当用户问题需要行动建议时出现。
5. `## 数据限制`
   - 说明缺失字段、样本范围、口径风险。
6. `## 可继续追问`
   - 给用户 2-3 个自然的后续问题。
7. `## 附录`
   - 数据源、运行元信息、引用索引。

对于纯探索型分析，可以增加 `数据概览`；对于异常排查，可以增加 `排查路径`；对于比较型任务，可以增加 `对比矩阵`。

## 对现有代码的改造点

### 1. Prompt 改造

位置：`src/tableflow/analysis/prompts/system_prompts.py`

改动：

- 移除“最终 insight 必须覆盖 Trend / Comparison / Extreme / Attribution”的硬约束。
- 新增“先识别任务意图，再决定报告结构”的要求。
- 要求输出 `application_report` 结构化字段。
- 旧字段 `summary / synthesized_insights / raw_insights` 继续生成，用于兼容旧评测和旧报告 builder。

### 2. Report Builder 改造

位置：`src/tableflow/analysis/reports/report_builder.py`

改动：

- 优先读取 `detailed_appendix.application_report` 或顶层 `application_report`。
- 如果存在新结构，使用应用型 renderer。
- 如果不存在新结构，回退到当前 prefix-based renderer。
- 引用和图表继续通过现有 citation registry 绑定到 key findings。

### 3. Citation 改造

位置：`src/tableflow/analysis/tools/citation.py`

改动：

- `insight_type` 保留但不再限制取值。
- 新增可选字段：`finding_id`、`evidence_role`。
- 允许一个 finding 绑定多个 chart/source/tool_call。

### 4. Web UI 展示

短期：

- 继续展示 `report.md`。
- 对话消息里的 `final_text` 改成直接回答，不重复整份报告。

中期：

- 如果 SSE result 带 `application_report` 摘要，可以在对话框内展示“结论卡片 + 关键发现列表”。

## 迁移步骤

### Phase 1：兼容式新增

- Prompt 输出新增 `application_report`。
- `report_builder.py` 新增应用型 renderer。
- 旧字段继续保留，不影响 benchmark。
- 用 5-10 个真实应用问题回归。

### Phase 2：Web 应用优先

- 路由进入 analysis 时，把用户原始问题作为 `task_intent` 写入 analysis context。
- `final_text` 优先返回 `application_report.answer.headline` 和 2-3 条 key findings。
- 报告下载仍提供完整 Markdown。

### Phase 3：评测与应用解耦

- benchmark 模式通过参数启用旧四类 insight 输出。
- webapp 默认使用应用型报告。
- `InsightEntry.analyze_folder(..., report_mode="application|benchmark")` 暴露模式选择。

## 验收标准

- 用户问具体问题时，报告第一屏能直接回答问题。
- 不再强制出现 Trend / Comparison / Extreme / Attribution 四章。
- 每条关键发现都有证据或限制说明。
- 没有数据支撑时明确说明“不足以判断”，而不是生成模板化结论。
- 旧 benchmark 入口不被破坏。

## 建议优先级

1. 先改 Prompt 和 Report Builder 的兼容分支。
2. 再把 Web UI 的 analysis `final_text` 改成轻量结论摘要。
3. 最后再做 benchmark/application 双模式开关。
