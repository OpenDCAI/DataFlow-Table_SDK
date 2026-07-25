# Repair v2 MCP 调用与证据传递审计

## 1. 审计目标

本次审计针对 Repair v2 效果较差的三个猜想：

1. Repair Agent 没有自主调用 MCP 工具。
2. MCP 找到的信息没有正确返回给模型。
3. MCP 工具虽然被调用，但提供的证据不足以支持有效修复。

审计数据来自：

- `glm_flash_repair_v2_eval_15x4_20260725`
- 60 个任务，其中 21 个触发 Repair。
- 2 个任务由确定性机械修复恢复。
- 19 个任务实际进入 Claude Repair Agent。

## 2. 结论

| 猜想 | 结论 | 依据 |
| --- | --- | --- |
| Agent 没有自主调用 MCP | 不成立 | 19/19 个 Agent Repair 任务均调用 MCP，且全部调用 `submit_repair` |
| MCP 结果没有返回给模型 | 基本不成立 | 后续请求中持续出现 `tool_result`；代理代码完整转换结果；模型多次使用了仅由工具反馈提供的信息 |
| MCP 工具没有帮助模型得到真正原因 | 部分成立 | 工具通常能定位结构性故障，但输出不总能转化为确定、可执行的修复动作 |

当前主要问题不是 MCP 没有运行，而是：

> 证据已经到达模型，但模型仍需根据较复杂的 JSON 自由重写整条 SQL；这个“证据到 SQL”的最后一步失败率极高。

## 3. MCP 调用审计

### 3.1 Agent 是否主动调用工具

19 个实际进入 Agent Repair 的任务中：

| 指标 | 数量 |
| --- | ---: |
| 至少调用一次 MCP | 19/19 |
| 调用 `submit_repair` | 19/19 |
| 首次调用 `find_semantic_evidence` | 10 |
| 首次调用 `explain_empty_result` | 4 |
| 首次调用 `verify_join_path` | 2 |
| 按路由直接调用 `submit_repair` | 3 |

需要 evidence tool 的 16 个任务中，第一次 evidence 调用有 15 个成功。唯一失败是模型给 `verify_join_path` 提供了不存在的列，因此返回 `repair_column_not_found`。

这说明 Claude Agent SDK 的自主 tool-calling 正常，MCP 初始化和工具发现也正常。

### 3.2 工具结果是否进入后续模型请求

19 个 Agent Repair 任务产生：

| 指标 | 数量 |
| --- | ---: |
| 模型请求 | 67 |
| HTTP 200 | 67 |
| 含 `tool_result` 的后续请求 | 48 |
| 后续请求中累计携带的 tool result blocks | 88 |

代码链路也没有截断工具结果：

1. Repair MCP 返回 `context.core.record_tool_call(...)`。
2. `record_tool_call` 只为结果文件生成摘要，但直接返回原始 `response`。
3. Anthropic-to-OpenAI proxy 将 `tool_result` 转换为 `role=tool`，并保留 `tool_call_id` 和完整 content。

因此，结果文件里的 `summary` 很短只是可观测性设计，不代表模型只看到了摘要。

### 3.3 模型是否实际使用了工具反馈

有明确的行为证据说明模型读到了返回值：

- `spider__apartment_rentals__01238/l3`：evidence 找到 `data_s97x.facility_code`、`dump_6d4r.facility_code` 以及与 `export_joay` 的支持 JOIN。模型下一轮确实加入了 `data_s97x`，随后又改为 `dump_6d4r`。
- `spider__assets_maintenance__03144/l3`：`submit_repair` 返回精确的 offset normalization expression。模型下一轮逐字使用了该表达式。
- `spider__aircraft__04822/l3`：`explain_empty_result` 明确返回 `join_2` 是首个归零阶段，模型也把 failure hypothesis 写成该 JOIN 不产生结果。

这进一步排除了“工具结果没有到达模型”的猜想。

## 4. 工具证据质量抽查

### 4.1 Semantic evidence 能找到正确结构

对 `spider__apartment_rentals__01238/l3` 离线重放：

- 输出列候选：`data_s97x.facility_code`、`dump_6d4r.facility_code`
- 谓词列候选：`export_joay.bedroom_count`
- 支持 JOIN：

```sql
(data_s97x.apt_id - 14395) = (export_joay.apt_id - 17896)
```

该证据已经形成完整的 output binding、predicate binding 和数据支持的 JOIN path。工具在这个 case 中不是没有找到原因，而是模型在重写时仍然保留了错误的 `e.facility_code`，也没有使用返回的 normalization expression。

### 4.2 Empty diagnosis 能准确定位故障阶段

对 `spider__aircraft__04822/l3`：

| 阶段 | 行数 |
| --- | ---: |
| base table | 5 |
| join 1 | 5 |
| join 2 | 0 |

工具还明确报告：

- `dump_j748.Aircraft = export_q5yo.field_572` 有值重叠。
- `MATCH.col_887 = export_q5yo.col_115` 没有值重叠。

诊断是正确的，但只给出 `change_join_path`，没有返回经过验证的替代 JOIN。模型因此原样提交了旧 SQL。

### 4.3 Semantic evidence 也可能给出过多“相关但不充分”的路径

对 `spider__assets_maintenance__03144/l3`，问题要求找 fault 数量最少的 part。工具能找到：

- `tmp_2skw.part_name`
- `data_b15i.part_fault_id`
- 多条有值重叠的 JOIN

但工具没有表达“需要按 part 聚合 fault 并升序取最小值”的 query intent。它返回的部分 coherent path 在列值层面可关联，却不足以证明完整业务语义。模型因此围绕绑定和 JOIN 修补，没有恢复正确 aggregation。

## 5. 真正的失败位置

37 次 `submit_repair` 全部失败：

| 失败类型 | 数量 |
| --- | ---: |
| `unchanged_repair_sql` | 17 |
| `repair_static_validation_failed` | 14 |
| `repair_budget_exhausted` | 3 |
| `repair_unsupported_raw_join` | 1 |
| 执行后 `unknown` | 1 |
| 执行后 `empty_result` | 1 |

其中 35/37 次没有进入正常 SQL 执行。Agent Repair 的主要瓶颈因此不是执行器，也不是 MCP 通信，而是：

1. 模型收到证据后仍重复原 SQL。
2. 模型生成的新 SQL存在未绑定表、错误列或输出契约错误。
3. 工具返回的是描述性证据，模型仍需自由生成整条 SQL。
4. 不同错误类型的 evidence tool 还不够专用。
5. `submit_repair` 在静态校验之前消耗 submission budget，导致无效 SQL 也占用两次执行预算。

最后一点已经在 `spider__assets_maintenance__03144/l3` 中实际发生：模型第三次提交已使用工具要求的 normalization expression，却因前两次静态无效 submission 已消耗预算而被拒绝。

## 6. 路由问题

当前路由对以下 failure class 只暴露 `submit_repair`：

- `syntax_or_binding`
- `missing_output_contract`

这对纯语法错误合理，但对 `column_not_found` 过于粗糙。例如 `spider__apartment_rentals__01238/l1` 的真实问题是输出列属于另一张表，需要 provider 和 JOIN 证据；当前分类将其视为普通 binding error，只允许模型根据 compact schema 自行修改，最终两次提交都保留了错误的 `Apartments.facility_code`。

因此，“按错误类型限制工具”这个方向是对的，但 failure taxonomy 还需从粗分类细化为可执行的 repair operation。

## 7. 下一轮建议

### 7.1 优先修复协议问题

1. AST 等价、静态校验失败和 unsupported raw join 不应消耗 executable submission budget。
2. 重复 evidence call 应返回缓存的上一次证据，而不是只返回 budget exhausted。
3. 结果中持久化脱敏后的 evidence payload、payload hash、长度和下一轮 delivery 标记，补齐审计能力。

### 7.2 从“查证据”改为“生成受约束修复计划”

建议按错误类型提供不同工具：

| 错误类型 | 专用工具输出 |
| --- | --- |
| unknown/misbound output column | 返回唯一 provider、必要 JOIN 和 AST projection patch |
| missing output contract | 返回 projection/alias patch，不让模型重写 FROM/WHERE |
| empty JOIN | 返回归零 JOIN及经过值重叠验证的替代 JOIN 候选 |
| empty predicate | 返回逐 predicate 行数和最小可验证 predicate patch |
| dirty column binding | 返回 output、predicate、join 三者组成的完整 binding plan |
| aggregation/order error | 返回 group key、measure、aggregation、ordering 和 limit 的 query-intent contract |
| type conversion | 返回两侧 dtype、可安全 cast 方向和经过执行验证的表达式 |

`submit_repair` 不应继续只接收任意 SQL。更稳妥的接口是接收 `repair_plan_id` 和有限 AST patch，工具层负责将 patch 应用到 Direct SQL、静态验证并执行。

### 7.3 验证顺序

下一轮不需要先跑 4x15。建议先从当前 19 个 Agent Repair 失败中选取：

- 4 个 binding/output
- 4 个 empty join/predicate
- 4 个 dirty schema/join
- 4 个 aggregation/type-conversion

使用离线重放验证每个专用工具能否输出唯一、可执行的 RepairPlan，再运行 paired Agent test。这样可以先证明工具本身真的能把故障原因转化为动作，避免继续为无效 Agent turns 付出时延。
