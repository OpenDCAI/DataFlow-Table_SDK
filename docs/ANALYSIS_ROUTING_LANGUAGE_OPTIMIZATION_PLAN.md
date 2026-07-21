# 分析分流、执行收敛与语言一致性优化计划

> 状态：待评审，尚未实施
>
> 日期：2026-07-21
>
> 范围：`system` 外层路由、`analysis` 分析执行、SSE 过程事件、Web 分析过程展示、Markdown 报告

## 1. 背景与问题

当前分析链路已经具备快速回答、聚焦分析、深度分析三档能力，但真实使用中暴露出五类产品问题。

### 1.1 同一请求可能被分析两次

以问题“哪些区域生意最好……价格、评论数量和预订天数之间是否存在关系”为例，实际执行过程是：

1. 外层 DataFlow Router 调用一次分析服务。
2. 分析内部选择 `focused`，使用 10 次工具预算和 12 轮上限。
3. 第一次分析达到工具预算后，又达到 SDK 最大轮次，返回失败。
4. 外层 Router 将失败视为仍可继续规划的工具结果，再次调用分析服务。
5. 第二次调用传入 `output_mode=report`，分析内部因此选择 `deep`。
6. 前端把两次分析的事件追加到同一时间线，形成“聚焦分析 → 预算耗尽 → 失败 → 深度分析”的观感。

这不是一次分析自然升级，而是两次独立分析被拼接展示。

### 1.2 内部预算直接暴露给用户

“已达到本次分析的工具预算”“预算为 10 次”等信息属于执行器内部治理信息，不是用户需要理解的业务状态。直接展示会带来三个问题：

- 用户会认为产品能力被一个任意数字截断。
- 用户无法判断当前是正常收敛还是异常失败。
- 工具、回合、StructuredOutput 等实现概念泄露到产品界面。

预算仍然需要保留，但应进入内部可观测性，而不是主流程文案。

### 1.3 工具预算与交付预算没有分离

当前通用 `PreToolUse` Hook 会统计所有工具调用。最终提交结构化答案的 `StructuredOutput` 也可能被计入预算。当证据工具已经用满预算时，模型可能无法提交最终结果，随后继续消耗回合并触发 `error_max_turns`。

这意味着“证据已经足够”仍可能因为“没有交付额度”而失败。

### 1.4 中文问题可能返回英文

当前分析提示只有一句 `Match the user's language`，但存在以下反向信号：

- 主提示、三档路由说明和输出示例以英文为主。
- 子 Agent 提示和结构化字段说明以英文为主。
- JSON Schema 不包含目标语言字段，也不校验字段语言。
- 报告 Builder 只负责中文章节标题，不翻译模型生成的正文。
- 外层 Router 会原样保留分析阶段的 `answer`，不会二次统一语言。

因此只要分析模型生成英文，英文就会原样进入对话与报告。

### 1.5 分析内容还缺少业务语义保护

示例问题中的“生意最好”“流量”“预订天数”并不一定与数据字段直接等价：

- Airbnb 数据没有真实成交额、入住率或订单量，不能直接判断“生意最好”。
- `number_of_reviews` 可以作为活跃度代理，但不等于真实客流。
- `minimum_nights` 是最低入住要求，不是实际预订天数。
- 价格、评论数和最低入住要求的简单 Pearson 相关不能解释因果关系。

新链路需要先建立“用户概念 → 数据字段/代理指标”的语义映射，再做计算和回答。

## 2. 优化目标

本轮改造需要达到以下结果：

1. 一个用户请求原则上只调用一次 `run_analysis`。
2. 初始执行模式和交付形式由确定性 Planner 决定；只有“无证据且更高执行模式确实可能补足证据”时，内部控制器才允许受控升级一次。
3. 工具预算只约束取证，不阻止结构化答案交付。
4. 用户只看到业务化进度，不看到工具上限、最大轮次等内部术语。
5. 达到内部软上限时正常收敛；有证据时优先交付部分答案，而不是报错。
6. 中文问题的回答、关键发现、建议、限制、报告正文和进度文案统一为中文。
7. 对字段代理、统计口径和因果边界给出明确说明。
8. 调试信息继续完整保存在 `usage.json`、`events.json` 和服务日志中。
9. 无法继续时优先请求用户补充信息或选择处理方式，而不是直接返回失败。

## 3. 目标架构

```text
当前用户问题 + 文件 Manifest + 用户输出偏好
                    │
                    ▼
请求规范化 RequestContext
  - current_question
  - response_language
  - delivery_mode
  - source_manifest
                    │
                    ▼
初始 AnalysisPlan（零模型调用、单次 attempt 内不可变）
  ├── execution_mode
  │     ├── quick     快速执行
  │     ├── standard  标准执行
  │     └── expanded  扩展执行/多源并行
  └── delivery_mode
        ├── chat      对话交付
        └── report    对话摘要 + 完整报告
                    │
                    ▼
问题拆解与指标口径确认
  - 子问题
  - 字段/代理映射
  - 所需证据
                    │
                    ▼
证据执行 Evidence Loop
  - 软预算提醒
  - 硬预算保护
  - 工具错误局部恢复
                    │
                    ▼
无证据恢复控制器
  - 当前模式不足：受控升级一个层级
  - 缺少信息：needs_input + 用户选项
  - 服务/文件问题：场景化恢复操作
                    │
                    ▼
交付执行 Delivery Loop
  - StructuredOutput 不计证据预算
  - 预留交付轮次
  - 语言校验
  - 必要时仅做答案重写
                    │
                    ▼
中文/英文一致的对话答案与可选报告
```

## 4. 分流设计

### 4.1 将“执行深度”和“交付形式”拆成两个维度

当前 `deep` 同时表示“使用更多分析能力”和“生成完整报告”，容易把计算复杂度与产品形态混为一谈。新设计将二者拆开。

执行模式：

| 内部模式 | 用户侧名称 | 适用场景 | 默认产物 |
|---|---|---|---|
| `quick` | 快速回答 | 单指标、Top N、总量、简单筛选或明确事实问题 | 使用少量证据工具 |
| `standard` | 标准分析 | 多个相关子问题、比较、关系、原因、趋势核验 | 单分析器定向计算 |
| `expanded` | 扩展分析 | 开放式多源、异构数据或需要独立子任务并行 | 子任务并行与跨源核验 |

交付模式：

| 交付模式 | 触发条件 | 产物 |
|---|---|---|
| `chat` | 默认 | 对话答案 + 结构化证据 |
| `report` | 用户明确要求报告、汇报稿或可下载完整分析 | 对话摘要 + Markdown 报告 |

因此，开放式多源问题可以使用 `expanded + chat`，明确要求报告的简单问题也可以使用 `standard + report`。执行深度不再自动决定是否生成报告。

兼容期可以继续接受旧值，但在 `_meta.route` 中同时记录新旧映射。

前端主界面不必一直展示执行模式。若展示，使用“快速回答 / 标准分析 / 扩展分析”；“完整报告”只作为产物标签，不作为计算路线标签。

### 4.2 分流原则

分流只由 analysis 内部的确定性 Planner 完成。外层 Router 只负责判断“这是分析任务”，不负责指定分析强度。

建议从 `ANALYSIS_STAGE.input_schema` 移除由 LLM 自由填写的 `output_mode`，改为：

- 默认传 `delivery_mode=chat`。
- 只有后端根据当前用户原文识别到明确的“报告、完整分析报告、汇报稿”等意图时，才传 `delivery_mode=report`。
- 外层 Router 在失败后无权将 `delivery_mode=chat` 改成 `report`。

### 4.3 复杂度判定

Planner 使用以下信息生成一次性的 `AnalysisPlan`：

- 当前问题中的子问题数量。
- 是否包含排名、聚合、比较、相关、趋势、原因解释等操作。
- 数据源数量和类型。
- 是否需要跨文件核验。
- 是否明确要求可下载报告。
- 是否存在图片、文本、SQLite 等高成本输入。
- 是否需要业务概念代理映射。

建议初始规则：

#### quick

- 一个主要子问题。
- 目标是具体数值、名单、排名或事实判断。
- 不包含“为什么、驱动因素、关系、综合评价”等解释任务。

#### standard

- 两个及以上相关子问题。
- 包含比较、关系、趋势、解释或“为什么”。
- 单一数据源或少量同构数据源。
- 用户没有明确要求正式报告。

#### expanded

- 开放式问题同时涉及多个数据源或多种数据类型。
- 需要独立子任务并行和跨源验证。

是否生成报告由独立的 `delivery_mode` 决定。只有用户明确要求报告、汇报材料或可下载完整分析时，才选择 `report`。

示例问题应稳定进入 `standard`，而不是先 `focused` 失败后再 `deep`。

### 4.4 AnalysisPlan 数据结构

建议新增：

```python
@dataclass(frozen=True)
class AnalysisPlan:
    analysis_id: str
    attempt_id: int
    parent_attempt_id: int | None
    execution_mode: str
    delivery_mode: str
    response_type: str
    response_language: str
    subquestions: tuple[str, ...]
    source_count: int
    categories: tuple[str, ...]
    evidence_soft_limit: int
    evidence_hard_limit: int
    max_turns: int
    synthesis_reserved_turns: int
    subagent_max_turns: int
    allowed_tools: tuple[str, ...]
    reason_code: str
    escalation_reason: str | None
```

AnalysisPlan 在单个 attempt 内不可变。受控升级会创建同一 `analysis_id` 下的新 attempt 和新 Plan，而不是原地修改或让外层 Router 再次调用 Stage。

`reason_code` 使用机器稳定值，例如 `multi_question_single_source`，用户文案通过本地字典生成，不直接使用模型描述。

## 5. 预算与收敛设计

### 5.1 区分三种预算

将目前单一 `tool_budget` 拆分为：

1. `evidence_soft_limit`：达到后提醒执行器停止扩展范围，优先整理已有证据。
2. `evidence_hard_limit`：只阻止新的数据取证工具。
3. `synthesis_reserved_turns`：为答案生成、Schema 修正和语言修正预留的回合。

`StructuredOutput`、本地 JSON 规范化和语言重写不计入证据工具预算。

### 5.2 初始预算建议

| 模式 | 证据软上限 | 证据硬上限 | 最大回合 | 交付预留回合 |
|---|---:|---:|---:|---:|
| quick | 3 | 5 | 9 | 2 |
| standard | 动态 8–12 | 动态 12–16 | 18 | 3 |
| expanded | 动态 16–24 | 动态 24–32 | 26 | 4 |

标准分析的预算应根据子问题数动态计算，例如：

```text
soft = min(12, 4 + 2 × 子问题数)
hard = min(16, soft + 4)
```

示例问题包含三个相关子问题，建议软上限 10、硬上限 14，并为最终交付单独保留 3 个回合。

这些数字只作为初始工程参数，后续应根据实际 P50/P90 数据调整，不在用户界面展示。

### 5.3 达到软上限时的行为

达到软上限不是失败，执行器应：

1. 停止探索无关字段。
2. 检查每个子问题是否已有至少一条直接证据。
3. 只允许补齐缺失证据的关键计算。
4. 进入 `synthesize` 阶段。

用户侧文案使用：

- “关键指标已核对，正在整理结论”
- “已有足够证据，正在形成回答”

不展示预算数字。

### 5.4 达到硬上限时的行为

达到硬上限后：

- 拒绝新的数据读取、聚合、相关和子 Agent 调用。
- 始终允许 `StructuredOutput`。
- 若部分子问题证据不足，在答案中明确标注“现有数据不足以判断”。
- 将内部事件记为 `evidence_limit_reached`，状态为 `completed` 或 `degraded`，而不是 `failed`。

### 5.5 最大轮次恢复

如果主执行器仍出现 `error_max_turns`：

1. 不重新运行整个分析。
2. 先判断是否已有可用于回答的证据。
3. 若已有工具证据，启动一次“仅合成恢复”：
   - 不开放任何数据工具。
   - 输入压缩后的证据 Ledger。
   - 最多 3–4 轮。
   - 只负责生成结构化答案。
4. 若没有有效证据，进入“无证据恢复控制器”：
   - 判断更高执行模式是否能解决。
   - 判断是否缺少字段、文件、口径或用户选择。
   - 选择受控升级或进入 `needs_input`，不直接生成失败回答。

用户侧根据情况显示“正在整理已有分析结果”“正在尝试更完整的分析方式”或“需要你确认一个分析口径”，不显示“Reached maximum number of turns”。

## 6. 重试与升级策略

### 6.1 外层 Router 单次调用原则

同一用户请求中，外层 Router 对 `run_analysis` 最多调用一次。

`stage_tools` 返回错误后，Router 应直接总结错误，不再次调用同一 Stage。可以在 `context` 中记录：

```python
context["stage_attempts"]["analysis"] = 1
```

第二次调用返回确定性错误 `analysis_already_attempted`。

### 6.2 分析内部允许的恢复

| 异常 | 恢复方式 | 是否改模式 |
|---|---|---|
| 单个工具瞬时失败 | 同工具重试一次或换等价工具 | 否 |
| 证据软上限 | 进入收敛 | 否 |
| 证据硬上限 | 基于已有证据交付降级答案 | 否 |
| StructuredOutput 格式错误 | 允许一次无工具修正 | 否 |
| 最大轮次但已有证据 | 仅合成恢复 | 否 |
| 最大轮次且无证据，当前模式能力不足 | 受控升级一个执行层级 | 是，最多一次 |
| 缺字段、缺文件或业务口径不清 | 进入 `needs_input` 并给用户选项 | 否 |
| Provider/鉴权错误 | 进入可恢复提示，提供重试/检查配置选项 | 否 |

执行模式升级必须由 analysis 内部的确定性恢复控制器触发，不能由外层 LLM Router 自行决定。每个 `analysis_id` 最多升级一次，例如 `quick → standard` 或 `standard → expanded`；不允许跨两级连续升级。

无论如何恢复，都不能把 `delivery_mode=chat` 改成 `report`。完整报告只能来自用户明确的交付意图。

### 6.3 无证据恢复决策

“无证据”不能统一处理，需要先分类原因：

| 原因 | 是否升级执行模式 | 推荐处理 |
|---|---|---|
| 当前模式预算或工具范围不足，但文件和工具正常 | 是 | 升级一个执行层级，沿用同一问题和语言 |
| 问题包含多个子问题，quick 无法覆盖 | 是 | `quick → standard` |
| 需要跨源核验或异构数据读取，standard 无法覆盖 | 是 | `standard → expanded` |
| 用户概念无法映射到唯一指标 | 否 | 请求用户选择口径 |
| 数据缺少必要字段 | 否 | 告知缺失内容，并提供代理指标或补充数据选项 |
| 文件损坏、格式不支持或路径不可读 | 否 | 提供重新上传、选择其他文件等选项 |
| Provider、鉴权或网络错误 | 否 | 提供重试、检查配置、稍后继续等选项 |
| 更高模式也不会产生新证据 | 否 | 进入 `needs_input`，不做无效升级 |

受控升级属于同一个 `analysis_id` 下的新 `attempt_id`：

```text
analysis_id = A
attempt 1: standard，无证据，判定需要跨源能力
attempt 2: expanded，继续执行
```

前一次尝试的失败原因需要保留在调试事件中，但用户侧显示为“已切换到更完整的分析方式继续处理”，而不是“分析失败”。

### 6.4 needs_input 交互协议

无法通过升级解决时，分析返回结构化的交互请求：

```json
{
  "status": "needs_input",
  "question": "你希望用哪个指标代表‘生意最好’？",
  "reason": "当前数据没有订单量或营业收入字段。",
  "options": [
    {
      "id": "reviews_proxy",
      "label": "使用评论活跃度",
      "description": "用评论数量和评论频率作为市场活跃度代理"
    },
    {
      "id": "listing_price_proxy",
      "label": "使用房源与价格",
      "description": "综合房源数量、价格水平和可订天数判断市场热度"
    },
    {
      "id": "upload_business_data",
      "label": "补充经营数据",
      "description": "上传订单量、入住率或收入数据后再判断经营表现"
    }
  ],
  "allow_free_text": true,
  "resume_token": "..."
}
```

交互设计原则：

- 优先提供 2–3 个当前场景下真正可执行的选项。
- 没有合理选项时允许用户自由输入补充信息。
- 用户选择后创建新的 `attempt_id`，复用文件 Manifest、问题拆解和已有诊断，不从零开始。
- 选择“使用代理指标”时，最终答案必须明确标注代理口径。
- 选择“补充数据”时暂停当前分析，等待上传后恢复。

## 7. 语言一致性设计

### 7.1 语言成为运行契约

新增 `response_language`，从当前用户请求中确定，而不是从历史消息、文件名或数据内容中判断。

初期支持：

- `zh-CN`
- `en`

中文占主导或包含完整中文问句时选择 `zh-CN`。列名、文件名、品牌名等原始字段保持原文，不强制翻译。

### 7.2 全链路传递

`response_language` 需要进入：

- `RequestContext`
- `AnalysisPlan`
- 主分析 Agent Prompt
- source analyst / cross validator Prompt
- Structured Output 元数据
- `result.json._meta`
- `analysis_event`
- Markdown Report Builder
- 外层 Router 最终回答

### 7.3 Prompt 约束

分析提示不再只写一句 “Match the user's language”，而是加入明确规则：

```text
Required response language: zh-CN.
All user-facing fields MUST be written in Simplified Chinese, including:
answer, summary, key finding titles, findings, evidence descriptions,
recommendations, limitations, and report prose.
Keep source filenames and column names unchanged.
```

同时提供与目标语言一致的 JSON 示例。中文请求使用中文示例，英文请求使用英文示例。

### 7.4 输出语言校验

结构化结果返回后增加本地语言检查：

- 检查 `answer`、`summary`、`key_findings`、`recommendations`、`limitations`。
- `zh-CN` 结果若连续英文句子比例超过阈值，标记为 `language_mismatch`。
- 启动一次无工具、只改写语言的 `language_rewrite`。
- 重写时锁定数字、文件名、列名和证据，不允许重新计算或新增结论。

语言修正属于交付步骤，不计入证据预算。

### 7.5 报告本地化

Report Builder 使用语言字典生成章节标题和运行信息：

```python
REPORT_I18N = {
    "zh-CN": {...},
    "en": {...},
}
```

中文报告中的置信度建议显示为“高 / 中 / 低”，而不是 `high / medium / low`。内部 JSON 可以继续保存稳定枚举。

### 7.6 过程文案本地化

分析事件使用稳定 `message_key`，前端按语言渲染：

```json
{
  "phase": "synthesize",
  "message_key": "analysis.synthesizing",
  "status": "started"
}
```

中文示例：

- 正在读取数据
- 正在计算关键指标
- 正在核对指标关系
- 关键证据已准备
- 正在整理结论
- 正在生成完整报告
- 分析已完成

英文请求则显示对应英文文案。

## 8. 分析内容质量优化

### 8.1 先拆问题，再选工具

新增本地轻量问题拆解结果：

```json
{
  "subquestions": [
    "哪些区域的经营表现更好",
    "哪些区域的活跃度更高",
    "价格、评论数量和最低入住要求是否相关"
  ]
}
```

每个子问题都要记录：

- 业务概念
- 对应字段或代理指标
- 计算方法
- 是否已获得证据
- 证据充分度

### 8.2 代理指标声明

如果数据没有直接指标，答案必须显式说明代理关系。

针对示例数据，合理表述应类似：

- 数据没有订单量和收入，因此不能直接判断哪个区域“生意最好”。
- 可以用房源数量、评论总量、评论频率和价格水平作为市场活跃度代理。
- `number_of_reviews` 代表评论积累，不等于真实访问流量。
- `minimum_nights` 是房东设置的最低入住要求，不是实际预订时长。

### 8.3 “为什么”问题的证据边界

“为什么”不能只给一个分组均值就声称原因。分析应区分：

- 观察到的差异
- 可能相关的结构因素
- 不能由当前数据证明的因果解释

例如可以分析房型结构、价格分布、可订天数、评论频率等是否与区域差异伴随出现，但必须使用“相关、伴随、可能解释”，不能直接使用“导致”。

### 8.4 关系分析的稳健性

价格、评论数量和最低入住要求的关系分析至少包含：

- 字段含义确认。
- 缺失值和极端值检查。
- Pearson 相关。
- 必要时补充 Spearman 相关。
- 按区域或房型分层检查，避免总体相关掩盖分组差异。
- 明确“弱相关不等于完全没有关系”。

### 8.5 输出结构围绕子问题

建议在兼容现有 `key_findings` 的同时新增：

```json
{
  "question_answers": [
    {
      "question": "原始子问题",
      "conclusion": "直接回答",
      "metric_definition": "指标和代理口径",
      "evidence": ["关键数字"],
      "explanation": "可支持的解释",
      "limitations": ["不能支持的判断"]
    }
  ]
}
```

对话答案按用户问题顺序组织，不再让模型自由重排成泛化报告。

## 9. SSE 与前端展示

### 9.1 事件分组

前端必须按 `analysis_id` 和 `attempt_id` 分组，不再把不同分析运行简单追加成一条无边界时间线。

建议字段：

```json
{
  "analysis_id": "...",
  "attempt_id": 1,
  "phase": "compute",
  "status": "started",
  "message_key": "analysis.computing_metrics",
  "visibility": "user"
}
```

### 9.2 状态判定

- 整体状态由当前 AnalysisPlan 的最终交付结果决定。
- 已被内部恢复的失败显示为“已自动恢复”，不把整个卡片标红。
- `events.some(status == failed)` 不再直接等于整体失败。
- 受控升级展示为“尝试 1 / 尝试 2”，并说明“正在使用更完整的分析方式继续处理”。
- `needs_input` 展示为等待用户选择，不标记为失败或完成。

### 9.3 用户选项卡片

当状态为 `needs_input` 时，前端展示：

- 系统目前缺少什么或遇到了什么问题。
- 2–3 个可执行选项按钮。
- 可选的自由输入框。
- “继续分析”操作。

用户选择后通过新的 resume API 提交 `resume_token + option_id/free_text`。原消息卡片继续追加新的 `attempt_id`，避免生成一条失去上下文的新对话。

### 9.4 用户可见内容

默认折叠头只展示：

- 当前正在做什么
- 已完成多少项关键计算
- 已耗时

高级调试信息继续保留在展开详情或开发模式中，但不出现：

- 工具预算为 N 次
- maximum turns
- StructuredOutput
- MCP 工具全名
- SDK subtype

## 10. 代码改造范围

### 10.1 system 层

- `src/tableflow/system/prompts.py`
  - 明确同一请求只调用一次 analysis。
  - 禁止外层 Router 在失败后自行升级执行深度或 `delivery_mode`。
- `src/tableflow/system/stage_tools.py`
  - 增加 Stage 调用次数保护。
  - 返回稳定错误码，不把内部异常直接交给用户。
- `src/tableflow/system/stages.py`
  - 传递 `response_language` 和受控的 `delivery_mode`。

### 10.2 analysis 层

- `src/tableflow/analysis/routing.py`
  - 引入 `AnalysisPlan`、子问题计数和动态预算。
- `src/tableflow/analysis/config.py`
  - 拆分证据预算与交付预留。
- `src/tableflow/analysis/agents/orchestrator.py`
  - StructuredOutput 不计证据预算。
  - 增加软收敛、仅合成恢复和语言校验。
- `src/tableflow/analysis/prompts/system_prompts.py`
  - 显式语言契约。
  - 面向子问题组织答案。
- `src/tableflow/analysis/agents/subagents.py`
  - 继承 response language 和子问题边界。
- `src/tableflow/analysis/insight_entry.py`
  - 持久化 AnalysisPlan、语言和恢复状态。
- `src/tableflow/analysis/reports/report_builder.py`
  - 报告标题、本地化和 question_answers 渲染。

### 10.3 Web 层

- `webapp/backend/main.py`
  - 从当前请求生成 response language。
  - SSE 中区分用户事件与调试事件。
  - 增加 analysis resume API 和 `needs_input` 会话恢复。
- `webapp/backend/schemas.py`
  - 增加 clarification option、resume token 和用户选择请求结构。
- `webapp/frontend/src/components/AnalysisProcess.tsx`
  - 按 analysis/attempt 分组。
  - 移除预算和最大轮次文案。
  - 渲染受控升级和用户选项卡片。
- `webapp/frontend/src/types.ts`
  - 增加 message_key、attempt_id、recovered、visibility、needs_input 和 options。

## 11. 分阶段实施

### Phase 1：语言契约

- 新增 `response_language`。
- 主 Agent、子 Agent、报告和事件全链路传递。
- 增加语言检查与只改写语言的兜底。
- 先解决中文问题英文回答。

### Phase 2：预算与交付分离

- StructuredOutput 排除在证据预算外。
- 增加软/硬证据上限和交付预留。
- 将预算耗尽从失败事件改为内部降级事件。
- 增加 max-turn synthesis-only 恢复。

### Phase 3：单次分流和单次 Stage 调用

- 引入 attempt 内不可变的 AnalysisPlan。
- 外层 Router 限制 analysis 只调用一次。
- 增加 analysis 内部的单次受控执行升级。
- 禁止外层 Router 自行切换执行深度或交付形式。
- 将多子问题单源任务稳定路由到 standard。

### Phase 4：内容质量

- 增加子问题拆解。
- 增加代理指标和字段语义检查。
- 增加关系分析稳健性规则。
- 输出增加 question_answers。

### Phase 5：前端过程体验

- 按 analysis_id/attempt_id 分组。
- 使用业务化、可本地化的状态文案。
- 恢复成功不再显示整体失败。
- 增加 `needs_input` 选项卡片和 resume 交互。
- 调试信息进入高级详情。

## 12. 测试与验收

### 12.1 核心回归用例

#### 中文多问题单源分析

输入：

> 哪些区域生意最好，为什么？哪些区域的流量更大，为什么？价格、评论数量和预订天数之间是否存在关系？

验收：

- 只调用一次 `run_analysis`。
- 执行模式为 `standard`，交付模式为 `chat`。
- 不自动生成报告。
- 不展示预算或最大轮次。
- 回答、发现、限制均为中文。
- 明确说明评论数和最低入住要求的代理/字段含义。
- 不把相关性写成因果关系。

#### 中文明确报告请求

- 交付模式为 `report`；执行模式由问题复杂度独立决定。
- 生成中文 Markdown 报告。
- 报告正文、标题、置信度和建议均为中文。

#### 英文请求

- 回答、报告和过程事件均为英文。
- 文件名和字段名保持原样。

#### 达到证据硬上限

- StructuredOutput 仍可调用。
- 返回已有证据支持的降级答案。
- 用户界面没有预算数字和内部错误。

#### 最大轮次恢复

- 有证据时完成 synthesis-only 恢复。
- 无证据且更高执行模式有帮助时，只升级一个层级并创建新 attempt。
- 无证据且升级无帮助时，进入 `needs_input`。
- 前端不直接显示失败或最大轮次。

#### 缺少业务指标

- 问“生意最好”但数据没有收入、订单或入住率时进入 `needs_input`。
- 提供“使用评论活跃度代理 / 使用房源与价格代理 / 补充经营数据”等选项。
- 用户选择代理后，最终回答明确标注代理口径。

#### Provider 或文件问题

- 不无效升级执行模式。
- 提供重试、检查配置、重新上传或选择其他文件等场景化选项。
- 用户可以继续操作，而不是只收到终止性失败提示。

#### 事件展示

- 不同 `analysis_id` 不合并。
- 已恢复的中间错误不将最终卡片标记为失败。

### 12.2 指标

上线后按模式监控：

- 每个用户请求的 analysis Stage 调用次数。
- 首次成功率与内部恢复率。
- 执行模式受控升级率和升级后成功率。
- `needs_input` 触发率、选项点击率和恢复完成率。
- `error_max_turns` 比例。
- 证据软/硬上限触发率。
- 结构化输出成功率。
- 中文请求语言一致率。
- 工具调用 P50/P90。
- 完成时延和成本 P50/P90。
- 用户可见内部错误泄露次数，目标为 0。

## 13. 完成定义

本计划完成后，分析链路应表现为：

1. 用户发出问题。
2. 系统先确定初始回答规模；无证据且升级确有帮助时，最多受控升级一次。
3. 页面展示“读取数据 → 计算指标 → 核对结果 → 整理结论”。
4. 内部达到预算时自然停止扩展，并基于现有证据交付。
5. 不出现“10 次工具上限”“maximum turns”等实现细节。
6. 中文问题得到完整中文回答；英文问题得到完整英文回答。
7. 只有用户明确要求时才生成完整报告。
8. 每个业务结论都能说明指标口径、证据和限制。
9. 无证据时要么受控升级一次，要么向用户请求可操作的补充信息，不直接结束为失败。
