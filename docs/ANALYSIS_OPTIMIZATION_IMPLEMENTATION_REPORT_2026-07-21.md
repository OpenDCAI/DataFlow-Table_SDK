# Analysis 分析链路与交互优化交付报告

> 汇报日期：2026-07-21  
> 当前分支：`0719-dev`  
> 项目路径：`/Users/anec/Desktop/DataManus内容存档/0cc-arrange/DataFlow-Table_SDK`  
> 运行环境：`/Users/anec/Desktop/DataManus内容存档/.venv`  
> 验证状态：Python 测试 46 项通过，前端生产构建通过  
> 服务状态：后端 `127.0.0.1:8001`，前端 `127.0.0.1:5173`

## 1. 交付范围

本文档是本轮交付的结果文档，用于说明已交付的能力、验收结果、交付边界和后续风险，不是按时间记录开发过程。本轮交付范围包括 Analysis 分析链路、恢复策略、语言一致性、证据可核验性与 Web 交互体验。以下三份 `docs/ANALYSIS_...` 文档均纳入本次交付范围：

1. `docs/ANALYSIS_COMMERCIAL_REDESIGN.md`
   - 定义问题驱动的商业化分析形态、三档执行、工具裁剪、并行策略、过程事件与 SLA 目标。
2. `docs/ANALYSIS_EVIDENCE_INTERACTION_DESIGN.md`
   - 定义智能贴底、Question → Code → Result → Insight 证据链、下一步问题标签和旧 crossover 链路的保留方式。
3. `docs/ANALYSIS_ROUTING_LANGUAGE_OPTIMIZATION_PLAN.md`
   - 定义单次 Stage 调用、执行深度与交付形式解耦、证据预算与交付预算分离、最大轮次恢复、`needs_input` 协议和中英文一致性。

其中第三份文档创建时标注为“待评审，尚未实施”，本交付报告按当前代码和实际运行记录标记落地状态，不以原计划文档的初始状态作为验收结论。

## 2. 交付结论摘要

本轮将原本倾向“固定多 Agent 长链路 + 固定洞察报告”的 Analysis，改造为“当前问题驱动 + 确定性分流 + 按需取证 + 可核验交付”的分析系统。

核心变化包括：

- 从所有请求固定走长链路，改为 `quick / standard / expanded` 三档确定性执行。
- 将“分析得多深”与“是否生成报告”拆分为 `execution_mode` 和 `delivery_mode`。
- 将证据工具预算与结果交付预算分离，不再因内部工具上限阻止最终回答。
- 有证据时优先仅合成恢复；当前模式确实不足时，最多受控升级一次。
- 中文问题全链路带入 `response_language=zh-CN`，并增加无工具的语言改写兜底。
- 建立结论→证据 ID→计算参数→复现代码→实际结果的完整溯源链路。
- 分析过程改为结构化 SSE 事件，支持刷新重放、attempt 分组和人话进度。
- 前端增加智能自动滚动、平滑动画、默认折叠的可核验依据、计算逻辑说明、代码/结果切换和下一步问题标签。
- 无证据时已不再直接显示终止性失败，而是先给出初步数据信息、受控恢复或结构化请求。
- `needs_input` 已完成结构化展示、初步结果和 SSE 丢失兜底；交付边界仍包括技术故障误进该分支、通用选项决策价值不足和同一 blocker 的去重终止。

## 3. 目标分析架构

```text
当前用户问题 + 已选文件 Manifest
                    │
                    ▼
确定性 AnalysisRoute
  - response_language
  - execution_mode: quick / standard / expanded
  - delivery_mode: chat / report
  - subquestions
  - allowed_tools
  - evidence soft / hard limits
                    │
                    ▼
问题导向证据执行
  - 按数据类型裁剪工具
  - 只在 expanded 启用子 Agent
  - 工具结果进入 evidence ledger
                    │
                    ▼
收敛与恢复
  - 证据软上限：停止扩展，优先组织答案
  - 证据硬上限：拒绝新取证，仍允许最终交付
  - 有证据的 max-turns：无工具仅合成恢复
  - 无证据且模式不足：最多升级一档
  - 真正的业务口径歧义：needs_input
                    │
                    ▼
交付
  - 问题顺序回答
  - 证据引用与复现代码
  - 代理指标与因果边界
  - 下一步可执行问题
  - 仅在明确要求时生成 report.md
```

## 4. 已交付能力

### 4.1 确定性分流与三档执行

新增 `src/tableflow/analysis/routing.py`，不消耗额外模型调用，直接根据当前问题、子问题数、数据源数量和类型生成不可变的 `AnalysisRoute`。

| 新模式 | 兼容旧名 | 用户侧名称 | 主要场景 | 执行形式 |
|---|---|---|---|---|
| `quick` | `direct` | 快速分析 | 单指标、Top N、总量、均值、明确事实 | 单 Agent，少量定向计算 |
| `standard` | `focused` | 标准分析 | 多个相关子问题、比较、关系、原因和趋势 | 单 Agent，统一口径核验 |
| `expanded` | `deep` | 扩展分析 | 开放式多源、异构数据、需要独立子任务 | 子 Agent 并行与按需 crossover |

同时将执行深度与交付形式解耦：

- `execution_mode` 决定使用多少分析能力。
- `delivery_mode=chat` 为默认。
- 只有用户明确提到“报告、完整报告、汇报材料”等意图时才使用 `delivery_mode=report`。
- 扩展分析也可以只返回聊天答案；正式报告也不代表一定需要多 Agent。

### 4.2 外层 Router 单次调用与答案保真

System 层已增加分析 Stage 调用保护：

- `src/tableflow/system/prompts.py` 明确当前用户请求中 `run_analysis` 最多调用一次。
- `src/tableflow/system/stage_tools.py` 使用 `context["stage_attempts"]` 记录调用次数。
- 重复调用时返回已有分析结果或等待用户输入状态，不再从外层启动第二次独立 Analysis。
- `src/tableflow/system/system.py` 直接保留 Analysis 产出的证据化 `answer`，不让轻量 Router 再次改写成泛化摘要。
- Web 后端将当前请求与历史上下文明确分区，并使用 `current_request` 传入 Stage，避免将历史旧任务当成当前指令。

### 4.3 工具候选裁剪与旧 crossover 链路保留

分析 MCP 工具按数据类型裁剪：

- 表格数据只暴露结构查看、筛选、聚合、排名、相关性和时间序列工具。
- SQLite、文本和图片工具仅在对应数据类型存在时加入。
- 绘图不再默认属于 Analysis，对话图表交给 Visualization Stage。
- `quick` 和 `standard` 不暴露 Agent 工具。
- 旧的“逐数据源探索 → crossover 校验 → 综合”能力保留在 `expanded` 中，但不再是所有请求的默认链路。
- `source_analyst` 只处理独立数据源问题，`cross_validator` 只在重要跨源数字会影响最终结论时使用。

### 4.4 证据预算、交付预算与收敛恢复

原单一 `tool_budget` 已演进为：

- `evidence_soft_limit`：达到后不再扩展范围，仅补齐关键证据。
- `evidence_hard_limit`：达到后拒绝新的取证工具。
- `reserved_synthesis_turns`：为结构化回答、格式恢复和语言修正保留回合。

关键行为：

- `StructuredOutput` 不计入证据工具次数。
- 证据软/硬上限属于内部治理，用户侧不再显示“工具预算为 10”等文案。
- 最大轮次时若已有证据，启动无数据工具的 synthesis-only 恢复。
- 无证据且确认当前模式能力不足时，可在同一 `analysis_id` 下以新 `attempt_id` 升级一个执行层级。
- 前后 attempt 的事件、证据、用量和恢复原因会合并保存。
- 交付形式不会在恢复中从 `chat` 被擅自改成 `report`。

### 4.5 中英文一致性

语言现在是分析运行契约：

- `detect_response_language()` 只根据当前用户问题判断 `zh-CN` 或 `en`。
- `response_language` 传入 `AnalysisRoute`、主分析 Agent、子 Agent、过程事件、结果 `_meta`和 Report Builder。
- Prompt 明确要求 `answer`、`summary`、发现、依据、建议和限制使用目标语言。
- 文件名、列名、代码和原始类别值保持原文。
- 返回结果若出现明显语言不一致，启动无工具的语言改写，锁定数字、字段和证据，不重新计算。
- 报告章节、置信度和运行信息使用本地化文案。

### 4.6 问题导向的回答与业务语义保护

结构化输出已从固定 `Trend / Comparison / Extreme / Attribution` 分类，转为围绕用户子问题组织：

- `answer`：直接面向用户的 Markdown 答案。
- `question_answers`：按问题顺序给出结论、依据和限制。
- `key_findings`：保留兼容，但不再要求固定洞察类型。
- `limitations`：明确列出代理指标、数据缺口和因果边界。
- `follow_up_suggestions`：给出 2–4 个可直接发起下一轮分析的具体问题。

针对 Airbnb 类问题，Prompt 和确定性兜底会强调：

- 数据中没有真实收入、订单量或网站访问量时，不能直接将“生意最好”或“流量最大”写成事实。
- `number_of_reviews` 和 `reviews_per_month` 只能作为需求/活跃度代理。
- `minimum_nights` 是房东设定的最低入住要求，不是真实预订天数。
- 相关系数只表示线性关联强度，不支持“价格导致评论数”等因果结论。
- 对“为什么”的回答需要区分已观察差异、可能伴随因素和当前数据不能证明的因果解释。

### 4.7 可核验证据链

每个成功的关键只读计算都会记入 evidence ledger：

```text
用户子问题
  → question_answer / key_finding
  → evidence_refs
  → evidence_id
  → tool_input + explanation
  → code.py + result.json + metadata.json
```

具体改造：

- Hook 记录工具名、去绝对路径参数、人话计算说明、耗时、安全结果和可复现代码。
- 超长工具结果裁剪至安全长度，不将模型隐藏推理作为证据。
- `InsightEntry` 根据数据源、问题和字段关键词，将最相关证据 ID 关联到结论。
- 证据保存到 `analysis/<flag>/evidence/<analysis_id>/<evidence_id>/`。
- 每条证据包含 `code.py`、`result.json` 和 `metadata.json`。
- 前端不暴露服务器绝对路径，复现代码使用文件名。

### 4.8 分析逻辑和前端证据展示

前端新增 `AnalysisEvidence.tsx`，体验如下：

- “可核验依据”整体默认折叠。
- 展开后先展示“整体分析逻辑”。
- 完整规划步骤与实际执行步骤再放入次级折叠。
- 每个问题/结论的依据独立折叠。
- 每段代码前先说明“这段计算在做什么”。
- 代码和运行结果使用 Tab 切换，默认先看运行结果。
- 支持复制代码或结果。
- 只在结论确实有证据轨迹时展示卡片。

### 4.9 结构化分析过程与 SSE 重放

Analysis 新增结构化 `analysis_event`，关键字段包括：

- `analysis_id`、`attempt_id`、`parent_attempt_id`、`seq`。
- `phase`、`status`、`title`、`detail`、`elapsed_ms`、`duration_ms`。
- `execution_mode`、`delivery_mode`、`response_language`、`message_key`。
- `recovered`、`reason_code`、`visibility`。
- `tool_use_id`、`tool_name`、`result_preview`、`agent_id`、`agent_type`。
- `needs_input`、`options`、`resume_token`。

后端 `RunState.events` 保持 append-only：

- 连接建立时从光标 0 重放已有事件。
- 运行期间继续跟随新事件。
- 刷新、重连或多个连接不会消费掉历史事件。
- 前端按 `analysis_id + attempt_id` 分组，不再将不同尝试无边界拼接。
- 已恢复的中间故障不再将整个分析卡片标红。

### 4.10 智能自动滚动与动画体验

`ChatPanel.tsx` 已增加智能贴底：

- 新消息提交后平滑滚动到最新内容。
- 使用四次方缓出曲线，不依赖浏览器默认突兀滚动。
- 流式更新时只在用户仍位于底部附近时自动贴底。
- 用户主动上翻后停止抢夺阅读位置。
- 展开证据和代码不会强制页面跳到底部。
- 支持 `prefers-reduced-motion`，当系统要求减少动画时关闭平滑动效。
- `styles.css` 同步优化滚动条、卡片进入、折叠、按钮反馈和分析时间线过渡。

### 4.11 下一步问题建议

结果中新增 `follow_up_suggestions`：

- 模型可根据已有发现和限制返回 2–4 个具体问题。
- 若模型未生成，后端会对“缺少真实营收/流量”、“代理指标”、“相关不等于因果”等限制生成确定性建议。
- 前端以问题标签展示，点击后直接发起下一轮分析。
- 新一轮复用当前选中文件。
- 禁止“继续分析”、“查看更多”等没有分析对象的泛化标签。

### 4.12 `needs_input` 交互与 SSE 展示兜底

已实施内容：

- 分析结果可返回 `status=needs_input`、问题、原因、选项、自由输入标识和 `resume_token`。
- 请求口径前先展示 `preliminary_result`，不再只显示一句“需要你确认”。
- 证据为空时，后端会只读检查当前数据源，给出文件名、行列数、相关字段和可用分组值。
- 以 Airbnb 数据实际验证时，可展示 `48,895 行、16 列`、相关字段和 Manhattan/Brooklyn/三类房型等信息。
- Web 后端最终 SSE `analysis_details` 会携带完整 `needs_input`。
- 若实时 `analysis_event` 因竞态、重连或恢复丢失，`MessageItem.tsx` 会从最终 `analysis_details.needs_input` 合成展示事件。
- `AnalysisProcess.tsx` 在等待用户选择时自动展开，不让选项默认藏在折叠卡片中。
- resume API 会验证 token，复用原选中文件和会话上下文，并将用户选择带入后续请求。

## 5. Web 交付验收对照

| 用户反馈 | 对应调整 | 当前状态 |
|---|---|---|
| 发送问题后页面不自动滚动 | 新消息智能贴底，流式期按用户位置决定是否跟随 | 已完成 |
| 页面翻动质感生硬 | 四次方缓出、减少动画无障碍、细化滚动条和卡片过渡 | 已完成 |
| 逐条依据无法连接计算代码和运行结果 | evidence ledger、`evidence_refs`、证据落盘和前端轨迹展示 | 已完成 |
| 用户可能看不懂代码 | 每段代码前增加自然语言说明，默认先看运行结果 | 已完成 |
| 可核验依据内容过多 | 整体默认折叠，逻辑、单条依据、代码/结果多级折叠 | 已完成 |
| 限制说明之后没有自然下一步 | 增加可点击的具体探索问题标签 | 已完成 |
| 原单源探索 + crossover 是否消失 | 保留在 `expanded`，只在多源/异构/重要跨源核验时使用 | 已完成 |
| 请求口径前没有任何分析信息 | 先展示初步结果，再请求必要的用户选择 | 已完成 |
| 初步结果只有“已完成问题拆解” | 证据为空时也读取文件、行列数、相关字段和分组值 | 已完成 |
| 后端已有选项，页面却没显示 | 最终结果透传 `needs_input`，前端合成事件兜底 | 已完成 |
| 中文问题返回英文 | 全链路语言契约、语言检查与改写兜底 | 已完成 |
| 暴露“10 次工具上限”和 `maximum turns` | 用户侧只展示收敛、恢复或请求必要信息 | 已完成 |
| 无证据时直接显示失败 | 受控升级、初步结果或 `needs_input` | 已完成（产品行为） |
| `needs_input` 选项过于泛化 | 已完成结构化选项展示；通用执行故障的选项依然需按具体方案收敛 | 首版已交付，策略优化待完成 |
| 用户选择后再次出现同类选项 | 基础 resume token 与会话复用已交付；根问题 blocker/options 去重终止尚未完成 | 部分完成 |

## 6. `needs_input` 交付边界说明

最新实际运行不是“用户口径不清”，而是 Analysis SDK 在任何关键计算前发生了内部通信故障。

日志关键信息：

```text
Fatal error in message reader:
Failed to decode JSON: JSON message exceeded maximum buffer size of 1048576 bytes

error: Tool permission stream closed before response received
```

运行结果同时显示：

- `tool_call_count = 0`。
- `num_turns = 0`。
- `evidence_count = 0`。
- 用户选择“先回答可验证部分”后，第二次运行仍发生相同缓冲区错误。

当前链路存在四个问题：

1. 技术执行故障被归入通用 `execution` 异常，随后错误转为用户选项。
2. 用户选择被拼接到原问题文本，使“用户补充的分析口径”、“请沿用这个口径”等指令反而被 Planner 拆成新子问题。
3. Web 后端虽然生成了机器可读的 `analysis_resume`，但 `run_analysis_stage()` 当前只传递问题和数据目录，Analysis 未真正消费这个结构化恢复状态。
4. 系统没有记录“同一根问题已询问过的 blocker 和 options”，因此可以重复返回几乎一样的选项。

这一节是本次交付的边界和验收说明，不是开发时间线。当前已交付了不直接以失败结束、先展示初步结果、选项展示和 resume 会话复用；剩余风险是技术故障的分类、选项的决策价值和重复 blocker 的状态收敛。

## 7. `needs_input` 交付边界约束与验收规则

### 7.1 严格询问门槛

只有同时满足以下条件才允许进入 `needs_input`：

1. 存在至少两种合理业务口径。
2. 不同口径会实质改变结论。
3. 无法从当前问题、字段和历史上下文安全推断。
4. 每个选项都能映射到明确的字段、计算公式、方法和交付差异。
5. 用户选择后可以直接执行，不需要再次询问同一问题。

以下情况禁止进入 `needs_input`：

- API、连接、协议、缓冲区、Hook 或权限流错误。
- 工具根本没有执行。
- 问题已经存在明确的默认分析方法。
- 系统能够自动重试、降级或给出部分结论。
- 无法提供字段/方法/产出差异明确的具体选项。

### 7.2 异常分类与正确处理

| 异常类型 | 正确处理 | 是否询问用户 |
|---|---|---|
| 业务指标/口径歧义 | 提供明确字段、公式和产出差异 | 最多一次 |
| 缺少关键字段 | 说明缺少字段和现有数据可回答部分 | 必要时 |
| 文件不可读/格式不支持 | 要求重新上传或选择具体文件 | 必要时 |
| Provider/网络/鉴权异常 | 内部重试或显示明确配置故障 | 不询问分析口径 |
| SDK/协议/缓冲区/Hook 异常 | 自动精简上下文、隔离 Hook 或切换确定性本地计算 | 否 |
| 已有部分证据 | 直接交付部分结论并说明缺口 | 否 |

### 7.3 技术故障自动恢复阶梯

```text
识别内部技术异常
  → 按错误类型自动重试一次
  → 仍失败时切换精简上下文/隔离 Hook
  → 表格问题切换确定性 pandas 计算兜底
  → 有结果则交付部分分析和限制
  → 完全无法计算时才暴露具体技术故障
```

这条链路不应产生“按当前问题继续”一类需要用户代替系统做的技术选择。

### 7.4 结构化 resume 状态

后续应保持原始问题不变，单独传递：

```json
{
  "root_analysis_id": "...",
  "original_question": "...",
  "clarification": {
    "question_id": "...",
    "option_id": "reviews_proxy",
    "resolved_constraints": {
      "business_metric": "review_activity"
    }
  },
  "clarification_count": 1,
  "recovery_attempt_count": 1,
  "previous_blocker": "metric_ambiguity"
}
```

Analysis Stage 需要直接消费这个结构，不再将恢复指令拼接进用户问题。

### 7.5 防重复询问约束

- 同一根问题最多进行一次口径确认。
- 使用 `blocker_id + source_signature + question_hash` 构造稳定去重键。
- 已经展示过的 blocker 不允许再返回相同或高度重叠的 options。
- 用户选择后，下一步只能是正常完成、部分结论交付或具体技术/数据故障说明。
- 不允许再生成一组几乎相同的泛化选项。

## 8. 数据落盘与可观测性

每次分析保存：

- `result.json`：结构化答案、问题回答、证据引用、限制和下一步问题。
- `transcript.json`：分析消息与工具调用记录。
- `usage.json`：路由、模型、语言、费用、回合、首包、各阶段耗时、工具耗时和 attempt 信息。
- `events.json`：可重放的结构化过程事件。
- `evidence/<analysis_id>/<evidence_id>/`：复现代码、真实结果和元数据。
- `report.md`：只在用户明确要求报告时生成。

`cost_report.py` 已支持汇总：

- 各 route 的运行数、P50/P90 耗时、首包耗时和平均工具数。
- 各阶段平均耗时。
- 各工具调用数、P50/P90/最大耗时。
- 格式恢复和解析失败数。

## 9. 代码变更清单

### 9.1 Analysis 核心

- `src/tableflow/analysis/routing.py`：确定性分流、三档执行、语言检测、工具裁剪和单次升级。
- `src/tableflow/analysis/config.py`：模型、证据预算、交付预算和运行参数。
- `src/tableflow/analysis/agents/orchestrator.py`：结构化输出、证据 Hook、事件、收敛、仅合成恢复、语言修复和可复现代码。
- `src/tableflow/analysis/agents/subagents.py`：扩展分析的单源子任务与 crossover 核验。
- `src/tableflow/analysis/prompts/system_prompts.py`：问题导向输出、代理指标、因果边界、语言契约和结构化 Schema。
- `src/tableflow/analysis/insight_entry.py`：路由入口、attempt 合并、受控升级、`needs_input`、初步数据信息、证据关联、落盘和下一步建议。
- `src/tableflow/analysis/reports/report_builder.py`：问题导向的中英文报告。
- `src/tableflow/analysis/tools/insight_tools.py`：只读分析工具输入/结果形态与安全摘要。
- `src/tableflow/analysis/tools/citation.py`：兼容新证据形态。
- `src/tableflow/analysis/bench/cost_report.py`：按路由、阶段和工具汇总成本/耗时。
- `src/tableflow/analysis/README.md`：更新架构、执行模式、事件和输出说明。

### 9.2 System 与 Core

- `src/tableflow/system/prompts.py`：单次 Analysis 调用、当前问题原样传递和结果保真约束。
- `src/tableflow/system/stage_tools.py`：Stage 调用计数、重复调用保护和分析结果摘要。
- `src/tableflow/system/stages.py`：使用干净 `current_request` 调用 Analysis。
- `src/tableflow/system/system.py`：保留 Analysis 最终答案。
- `src/tableflow/core/config.py`：DF/Anthropic 凭证和地址解析、阶段设置来源。
- `src/tableflow/core/openai_anthropic_proxy.py`：OpenAI 兼容端点的本地 Anthropic 代理和输出预算保护。

### 9.3 System/Core 对其他数据流程的影响评估

#### 结论

System/Core 的改动主要影响“调用哪个 Stage、用什么请求上下文和如何连接模型服务”，不会改变 Extraction 的 SQL 取数逻辑、Processing 的 Python 清洗/变换逻辑，也不会改变 Visualization 的图表渲染规则。

#### 直接影响

- `src/tableflow/system/prompts.py` 只调整外层 Router 的选路规则：Analysis 一个用户请求只调用一次、传递当前问题原文、保留 Analysis 结果。它不改变 Extraction/Processing 的工具参数和执行代码。
- `src/tableflow/system/stage_tools.py` 的调用计数对所有 Stage 做通用记录，但“重复调用拦截”只针对 Analysis。正常的 Extraction 和 Processing 首次调用不受影响。
- `src/tableflow/system/stages.py` 只改动 `run_analysis_stage()`：为 Analysis 传入 `current_request` 和进度回调。其他 Stage 的 runner 逻辑未变。
- `src/tableflow/system/system.py` 新增运行上下文、进度回调和 Analysis 结果保真。另外，默认模型可从 `INSIGHT_SDK_MODEL` 解析，因此在未明确传模型时，所有使用该上下文的 LLM Stage 可能使用不同的默认模型。这是配置行为变化，不是取数或处理算法变化。

#### Core 配置的间接影响

- `src/tableflow/core/config.py` 增加了 DF URL 的 Anthropic/OpenAI 兼容性判断和凭证优先级，避免父进程中旧 `ANTHROPIC_*` 变量覆盖当前 `DF_API_*` 配置。
- `src/tableflow/core/openai_anthropic_proxy.py` 支持将原生 OpenAI 兼容端点路由到本地 Anthropic 协议代理，并对模型输出 token 上限做保护。
- 这两处会影响所有经过 Claude SDK/本地代理的 LLM 调用，包括可能的 Extraction、Processing、Analysis 和 Visualization 规划调用；影响体现在“能否连通、调用哪个模型、输出长度”，不会修改返回后的 SQL、Python 或图表数据算法。
- 因此，若环境变量、网关地址或 token 上限配置不正确，可能让多个 LLM Stage 同时出现连接或输出截断问题；这是本轮需要通过配置测试和实际调用验证的风险边界。

#### 受影响与不受影响对照

| 流程 | 是否受本轮 System/Core 改动影响 | 影响类型 |
|---|---|---|
| Extraction 读取/查询 | 不改变算法，可受配置与 LLM 连通间接影响 | 选路、模型、凭证、输出上限 |
| Processing 清洗/转换 | 不改变脚本、沙箱、hygiene 与 finalizer | 可受 LLM 连通与输出预算影响 |
| Analysis 分析 | 直接受影响 | 路由、当前问题、证据预算、事件和恢复 |
| Visualization 规划/渲染 | 渲染算法不变，LLM 图表规划可受配置影响 | 模型、网关、输出预算 |

### 9.4 Web 后端

- `webapp/backend/main.py`：当前请求/历史分离、选中文件隔离、Analysis 事件流、最终分析详情、resume API 和选项兜底透传。
- `webapp/backend/schemas.py`：`AnalysisResumeRequest` 和相关请求结构。
- `webapp/backend/session.py`：append-only 事件、会话目录恢复、resume token/context。

### 9.5 Web 前端

- `webapp/frontend/src/App.tsx`：分析事件去重、结果详情、resume 交互和下一步问题发送。
- `webapp/frontend/src/api.ts`：SSE `analysis_event`、Analysis resume API。
- `webapp/frontend/src/components/ChatPanel.tsx`：智能贴底、动画和分析交互回调。
- `webapp/frontend/src/components/MessageItem.tsx`：分析过程、证据、后续问题、`needs_input` 兜底事件。
- `webapp/frontend/src/components/AnalysisProcess.tsx`：attempt 分组时间线、恢复状态、初步结果和用户选项。
- `webapp/frontend/src/components/AnalysisEvidence.tsx`：可核验依据、整体逻辑、计算说明、代码/结果和后续问题。
- `webapp/frontend/src/components/FileUpload.tsx`：文件选择与上传体验配合。
- `webapp/frontend/src/components/VisualizationPanel.tsx`：数据预览/图表区域交互调整。
- `webapp/frontend/src/types.ts`：分析事件、证据、后续问题、分析逻辑和 `needs_input` 类型。
- `webapp/frontend/src/styles.css`：滚动、时间线、证据、选项、折叠、动画和响应式样式。

### 9.6 Visualization 与辅助修复

- `src/tableflow/visualization/service.py`：图表字段重复、同 X/Y 选择和可读校验的兼容修复。
- `webapp/frontend/src/components/VisualizationPanel.tsx`：与新对话/滚动布局的协同调整。

### 9.7 文档

- `docs/ANALYSIS_COMMERCIAL_REDESIGN.md`
- `docs/ANALYSIS_EVIDENCE_INTERACTION_DESIGN.md`
- `docs/ANALYSIS_ROUTING_LANGUAGE_OPTIMIZATION_PLAN.md`
- `docs/ANALYSIS_OPTIMIZATION_IMPLEMENTATION_REPORT_2026-07-21.md`（本文档）
- `docs/APPLICATION_REPORT_REDESIGN_PLAN.md`
- `docs/CHANGE_SUMMARY_2026-07-01.md`
- `docs/PROJECT_STATUS.md`
- `README.md`
- `项目架构与问题分析.md`

## 10. 测试与验证

### 10.1 Python 测试

当前完整测试结果：

```text
46 passed
```

覆盖范围包括：

- `quick / standard / expanded` 路由规则。
- 多问题中文单源任务稳定使用 `standard + chat`。
- 数据类型与工具候选裁剪。
- 结构化输出与旧结果兼容。
- 工具安全摘要和可复现代码。
- `StructuredOutput` 不消耗证据预算。
- 当前问题语言判定。
- 分析内部最多升级一次并保持交付方式。
- 分析答案在 System 层原样保留。
- 证据关联、证据落盘和后续问题。
- 初步结果的具体数据信息。
- `needs_input` 最终 SSE 透传和 resume token 恢复。
- 会话工作目录重建与非法 session ID 保护。
- 中英文报告标题和问题导向报告。
- 成本、路由、阶段和工具耗时汇总。
- DF API 凭证/地址与本地代理配置。
- Visualization 的同 X/Y 字段与重名列处理。

### 10.2 前端构建

```text
tsc -b && vite build
✓ built
```

当前仅有 Vite 对超过 500 kB 产物分块的常规提示，不影响构建成功。

### 10.3 运行验证

- 后端 `/openapi.json` 返回 HTTP 200。
- 前端首页返回 HTTP 200。
- 后端已使用指定的外部 `.venv` 重启。
- Airbnb 数据的初步结果已使用实际 `AB_NYC_2019.csv` 验证。

## 11. 交付边界与后续风险

### P0：需要优先解决

1. **1 MB SDK 消息缓冲区异常（当前主要阻断项）**
   - 会在关键工具计算前中断 Analysis。
   - 需检查 Hook 回调消息大小、SDK/CLI 消息读取与必要的上下文精简。
2. **技术故障与业务歧义的分支仍需分离**
   - 无证据直接显示失败已修复；剩余问题是内部执行异常不应继续转成业务选项。
3. **泛化选项缺乏决策价值**
   - 选项必须显示具体字段、方法、公式和输出差异；否则不应询问用户。
4. **缺少重复询问终止机制**
   - 需要为根问题、blocker 和已展示选项建立稳定状态和去重键。

### P1：状态链路完整化

1. Analysis Stage 真正消费 `analysis_resume`。
2. 原始问题与 resolved constraints 分开传递。
3. 用户选择后不再将恢复指令当成新子问题。
4. 业务口径选项需映射到明确的 `resolved_constraints`。
5. 同一根分析最多询问一次。

### P2：确定性降级与线上化

1. 表格分析的确定性 pandas 降级计算。
2. 对直接数字答案增加本地复算。
3. 基于 `usage.json` 的 P50/P90/P99 看板、慢工具熔断和恢复成功率监控。
4. 前端超大 bundle 的分包与按需加载。
5. RunState 持久化与多实例恢复。

## 12. 未交付项与后续动作

1. 先修复 SDK/Hook 1 MB 缓冲区问题，确保工具能够真正开始执行。
2. 将技术异常从 `needs_input` 分支移出，接入自动重试和降级。
3. 打通 `analysis_resume` 到 `InsightEntry` 的结构化状态传递。
4. 增加一次询问上限和 blocker/options 去重。
5. 只保留会实质改变分析方法和结论的口径选项。
6. 增加实际 Airbnb 问题的端到端测试：首次失败自动恢复，不出现泛化选项；用户完成一次真实口径选择后，不得再询问相同问题。

## 13. 完成度总结

| 模块 | 完成度 | 说明 |
|---|---|---|
| 确定性三档分流 | 已完成 | 已有路由和回归测试 |
| 执行与交付解耦 | 已完成 | `chat/report` 不再由执行深度自动决定 |
| 单次 Analysis Stage 保护 | 已完成 | 外层 Router 不再重复启动独立分析 |
| 证据/交付预算分离 | 已完成 | StructuredOutput 不计入证据预算 |
| 有证据的最大轮次恢复 | 已完成 | synthesis-only |
| 无证据受控升级 | 已完成 | 最多升级一次 |
| 无证据时不直接显示终止性失败 | 已完成 | 先给出初步结果、受控恢复或结构化交互 |
| 中英文一致性 | 已完成 | 语言契约 + 语言改写兜底 |
| 问题导向回答/报告 | 已完成 | 不再固定洞察分类 |
| 可复现证据链 | 已完成 | 代码、结果、元数据和前端展示 |
| 智能滚动与动画 | 已完成 | 包含用户上翻保护 |
| 下一步问题标签 | 已完成 | 可直接发起新一轮 |
| `needs_input` 选项展示兜底 | 已完成 | SSE 丢失时从最终结果恢复 |
| `needs_input` 询问决策质量 | 首版已交付 | 已有可执行选项协议；通用技术故障选项仍需收敛 |
| 重复询问终止机制 | 部分完成 | 基础 resume 已有，根问题 blocker 去重尚未完成 |
| SDK 1 MB 缓冲区故障 | 待完成 | 当前真实运行的主要阻断项 |

## 14. 总结

本轮交付已完成 Analysis 从“固定长流程”向“问题导向的可恢复分析产品”的主体架构切换，并交付了语言、证据、过程、滚动、折叠、初步结果和后续问题等用户可感知的改进。

当前最主要的剩余工作已从“补一个选项卡片”收敛为“修正恢复状态机”：技术错误必须由系统自动处理，用户只在真正会改变分析结论的业务口径上做一次有意义的选择。
