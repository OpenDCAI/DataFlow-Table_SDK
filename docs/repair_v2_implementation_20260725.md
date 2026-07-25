# Repair v2：证据驱动的差异化修复

## 1. 结论

Repair v2 已在正式项目中实现，并通过单元、集成和真实 SDK smoke
验证。它不会修改 HDR-Bench、gold、datasource 构造或评分逻辑。

当前状态：

- `legacy` 仍是默认 Repair 模式。
- `evidence_v2` 可通过配置显式启用。
- 第一阶段只修复执行失败、缺列和空结果。
- high-risk gate 仍保持关闭，待第一阶段 paired 实验通过后再启用。
- 尚未满足“正式替换 legacy”的全部验收条件，不能直接安排
  `100 x 4`。

## 2. 新流程

```text
Direct rejected
  -> AST diagnosis
  -> safe mechanical repair
  -> compact RepairPacket
  -> one failure-specific evidence call
  -> submit_repair (validation + execution)
  -> stop immediately after success
```

Repair v2 与旧 Repair 的关键区别：

| 项目 | Legacy Repair | Repair v2 |
| --- | --- | --- |
| Agent | 完整 `ClaudeSQLAgent` | 独立 `ClaudeRepairAgent` |
| Prompt | 通用 SQL agent prompt | 只面向失败假设和差异修复 |
| Schema | 可重复携带广泛 Core 上下文 | 最多 6 表、每表 12 列的 RepairPacket |
| 工具 | Core validation/execution | Repair 专用 evidence MCP |
| Evidence | 主要复用 Direct/Core 信息 | 值命中、join overlap、空结果阶段诊断 |
| Submission | validate 与 execute 分离 | `submit_repair` 合并验证与执行 |
| 成功收敛 | 可能继续生成总结或重复 SQL | PostToolUse hook 立即停止 |

## 3. 实现内容

### 3.1 RepairPacket 与 AST 诊断

新增 `sqlglot` 运行依赖，并实现：

- SQL canonicalization 与 AST fingerprint。
- read-only 检查。
- 未加入 `FROM/JOIN` 的表限定符检查。
- 未知列、歧义未限定列和候选真实表检查。
- required/unexpected output 检查。
- Direct 及历史 SQL 的 AST 等价 submission 拒绝。

RepairPacket 不接收 benchmark level、gold、column mapping。默认只包含：

- Direct SQL、规范化 SQL和执行错误。
- 失败类别与 AST diagnostics。
- required columns 和 Direct generation plan。
- 最相关的 6 张表，每表最多 12 列。
- 已尝试 SQL fingerprint 和允许使用的 evidence 工具。

### 3.2 安全机械修复

Claude 启动前以及每次 `submit_repair` 入口都会处理可证明的限定符格式：

```sql
"table.column" -> "table"."column"
```

机械修复不会自动改变 datasource、join、predicate、aggregation 或业务语义。
机械 SQL 执行失败后，新错误会更新回 RepairPacket，避免 Claude 继续修旧错误。

### 3.3 Repair 专用 MCP

只向 Repair Agent 暴露以下工具：

| 工具 | 作用 |
| --- | --- |
| `find_semantic_evidence` | 全 datasource 搜索字段/值语义，返回相关表字段、支持 join 和 coherent paths |
| `verify_join_path` | 返回 raw overlap、null rate、fan-out 和可支持的替代 join |
| `explain_empty_result` | 定位首个归零的 base/join/predicate 阶段 |
| `submit_repair` | AST 校验、输出契约检查、安全检查和 SQL 执行 |

Evidence 预算最多 1 次，接受的不同 SQL 最多 2 条。语义类失败必须先调用
evidence；syntax/binding/output-contract 类可直接 submission。

针对 l3 中不同文件对 key 施加独立数值偏移的情况，join evidence 会在以下条件
全部满足时报告 offset-normalized support：

- 两侧均为 key-like 数值列。
- 去除各自基准偏移后至少有 2 个重叠值。
- normalized overlap ratio 至少为 0.6。

工具只提供从可见数据推导的 offset 与表达式，不读取 column mapping。

### 3.4 ClaudeRepairAgent

`ClaudeRepairAgent` 使用 Claude Agent SDK 编排，并设置：

- `tools=[]`
- `strict_mcp_config=True`
- 只允许 `mcp__repair_sql__*`
- SDK 最大 4 turns
- `PostToolUse` 监听成功的 `submit_repair`
- 成功后直接使用工具层确定性结果并停止

它不能调用文件、Shell、Web、旧 Core discovery 或
`validate_query_plan`。

### 3.5 Hybrid 接线与兼容

配置：

```text
EXTRACTION_REPAIR_MODE=legacy|evidence_v2
EXTRACTION_REPAIR_HIGH_RISK_GATE=0|1
EXTRACTION_REPAIR_MAX_EVIDENCE_CALLS=1
EXTRACTION_REPAIR_MAX_SUBMISSIONS=2
EXTRACTION_REPAIR_COMPACT_CONTEXT=1
```

系统结果新增：

```text
repair_failure_class
repair_trigger_reason
mechanical_repair_applied
repair_evidence_calls
repair_submission_count
repair_sql_changed
repair_selected_source
repair_recovery_status
repair_prompt_tokens
repair_duration_ms
```

现有 Hybrid/Claude/Direct 字段保持兼容。由于本轮遵守“不修改 benchmark”
约束，现有 HDR-Bench runner 仍按其原字段集合落盘；新增字段可从系统
`HybridSQLAgent.run()` 返回值读取。

## 4. 离线审计

审计对象为当前可复现的 400-task Hybrid 正式结果，其中 112 个任务触发
Repair。之前口头记录的 118 不再沿用。

审计不调用模型、不读取 gold、不传 column mapping hints。

| 指标 | 结果 |
| --- | ---: |
| 历史任务 | 400 |
| Repair 任务 | 112 |
| 机械修复 eligible | 7 |
| 机械修复可执行恢复 | 6 |
| 机械修复平均耗时 | 29.3ms |
| RepairPacket 平均字符数 | 5,181.7 |
| RepairPacket P90 字符数 | 6,842 |
| Evidence probe 任务 | 90 |
| Evidence probe 成功 | 88 |
| Evidence 平均耗时 | 171.5ms |
| Evidence P90 | 386.4ms |

失败分类：

| 类别 | 数量 |
| --- | ---: |
| `ambiguous_column_binding` | 38 |
| `empty_result` | 34 |
| `weak_join_path` | 24 |
| `missing_output_contract` | 10 |
| `syntax_or_binding` | 6 |

详细结果见 `docs/repair_v2_offline_audit.json`。

## 5. 真实 SDK Smoke

所有 smoke 均使用：

- GLM-4-Flash。
- Claude Agent SDK。
- 本地 Anthropic-to-OpenAI proxy。
- 相同 HDR-Bench datasource 和 scorer。
- 无 HTTP/auth error。

### 5.1 3 x 4 链路 smoke

初版 `3 x 4`：

- 12 tasks，8 execution success，5 exact。
- 4 个 Repair 触发，Repair recovery 为 0。
- Repair 平均约 26.6s。
- 模型直接 submission，没有使用新 evidence。

强制 evidence 后，同一 `3 x 4`：

- 12 tasks，8 execution success，5 exact。
- Repair recovery 仍为 0。
- Repair 平均约 20.5s。
- Tool history 已出现 `verify_join_path`、
  `find_semantic_evidence` 和 `explain_empty_result`。

这两次 smoke 不构成严格质量对比，因为 Direct 模型输出具有随机性；它们只用于
验证链路和定位 Repair 协议问题。

### 5.2 Targeted recovery

在 l1 `spider__apartment_rentals__01238` 上：

- Direct 因 `"table.column"` 绑定错误失败。
- 机械修复暴露了新的错误列限定符。
- Claude 提交正确列语义，submission 入口规范化引号。
- 结果恢复为 `exact_match`。
- Repair 仅 1 次 API request，Repair 时延约 14.2s。

在 l3 同 case 上：

- semantic evidence 找到输出表和 predicate 表。
- offset-normalized evidence 找到跨文件 key join。
- raw equality submission 被拒绝后，模型采用 normalized join。
- 执行从 `result_empty` 恢复为非空成功。
- 最终为 `row_count_mismatch`，未达到 exact match。
- 剩余问题是脏 predicate 列语义，而不是 join 或 MCP 链路失败。

## 6. 验收状态

| 门槛 | 当前状态 |
| --- | --- |
| Repair exact recovery >= 15% | 未验证，需要 24-case paired |
| 可接受结果数不低于 legacy | 未验证 |
| Repair 平均时延 < 30s | 小样本达到，正式 paired 未验证 |
| Repair P90 <= 60s | 小样本达到，正式 paired 未验证 |
| Repair input tokens 至少下降 50% | 未做 contemporaneous legacy paired |
| 无新增认证/MCP/usage/解析错误 | smoke 通过 |
| 4 x 15 overall exact 不降低 | 尚未运行 |
| high-risk gate | 保持关闭 |

因此当前不能把 `evidence_v2` 改为默认，也不能直接运行新的 `100 x 4`。

## 7. 验证命令

全量测试：

```powershell
python -m pytest -q
```

离线审计：

```powershell
$env:PYTHONPATH = "src"
conda run -n hdrbench python scripts/audit_repair_v2.py
```

安全 smoke 启动器会在进程内读取网关设置，不把 key 放入命令行：

```powershell
$env:PYTHONPATH = "src"
conda run -n hdrbench python scripts/run_repair_v2_smoke.py `
  --gateway-settings "<gateway-settings.json>" `
  --repair-mode evidence_v2 `
  --bench-root "<hdrbench-root>" `
  --run-name "repair_v2_smoke" `
  --model "claude-sonnet-4-6" `
  --backend hybrid `
  --openai-target-model "glm-4-flash" `
  --hybrid-fast-model "glm-4-flash" `
  --levels "l0,l1,l2,l3" `
  --limit 3
```

下一步应先按原计划选择 24 个显式失败任务做 `legacy/evidence_v2`
paired Repair 实验。只有通过质量和时延门槛后，才运行同批
`15 cases x 4 levels`，再考虑 high-risk gate。
