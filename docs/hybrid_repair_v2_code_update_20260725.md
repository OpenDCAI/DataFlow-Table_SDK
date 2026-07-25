# Hybrid Direct + Repair v2 代码更新说明

## 1. 更新目的

本次更新将正式取数流程调整为 Hybrid pipeline：

```text
Direct fast path
  -> 成功且满足确定性输出契约：直接返回
  -> 执行失败、缺列或空结果：进入 Repair v2
  -> Repair 成功：返回 repaired result
  -> Repair 失败：保留失败信息，不使用 benchmark fallback
```

目标是在不修改 benchmark、不读取 gold、不暴露 column mapping 的前提下：

- 保留 Direct path 接近 Core 的速度。
- 只在显式失败时支付 Claude SDK Repair 成本。
- 让 Repair 获得 Direct 没有使用过的运行时证据。
- 降低无效 Agent turns、重复 SQL 和 token 消耗。
- 完整记录 Direct、Repair、模型请求、工具调用和候选选择过程。

## 2. 更新前的问题

旧 Repair v2 已经能够调用 MCP 工具，但工具主要返回松散证据，例如候选列、join overlap 或空结果提示。模型仍需自行完成：

1. 理解 evidence。
2. 重新选择 datasource 和物理列。
3. 构造 join。
4. 维护 required output alias。
5. 重新生成完整 SQL。

4x15 旧版实验中，Repair 共调用 `submit_repair` 37 次，但没有一次自由提交产生可接受恢复。主要错误为：

- 提交与 Direct AST 等价的 SQL。
- 生成不存在的列或 provider table。
- 修正列名但遗漏必要 join。
- 找到值证据却没有反映到 SQL。
- 静态无效提案过早消耗 submission budget。

根因不是 MCP 没有被调用，也不是结果没有回传，而是工具与 Agent 之间的协议仍把最容易出错的 SQL 重构工作交给了模型。

## 3. 新系统架构

### 3.1 Direct fast path

`HybridSQLAgent` 首先调用 `OpenAISQLAgent` 完成 Direct：

1. 加载 datasource 和 compact schema。
2. 根据 question、required columns、公开 schema 与 sample values 构造上下文。
3. 调用快速模型生成 SQL。
4. 使用 Core execution layer 做只读校验和本地执行。
5. 检查 required output aliases。
6. 根据执行结果生成 Hybrid escalation signals。

当前第一阶段只在以下显式失败时进入 Repair：

- SQL 执行失败。
- 没有 query result。
- 缺少 required output columns。
- 结果为空。

已经执行成功且非空的 Direct 结果默认不会被 Repair 替换。`repair_high_risk_gate` 仍为 `false`，避免在没有可靠风险判定时增加时延或降低已有成功率。

### 3.2 Repair v2

Repair v2 使用独立 `ClaudeRepairAgent`、`RepairToolContext` 和 Repair MCP server，不复用完整 Claude SQL Agent prompt。

```text
Direct failure
  -> failure classifier
  -> RepairPacket
  -> safe mechanical repair
  -> one type-specific evidence probe
  -> candidate generation
  -> AST validation
  -> local preflight execution
  -> submit_candidate(candidate_id)
  -> immediate deterministic return
```

只有专用工具无法构造 candidate 时才启动 Claude。此时 prompt 已包含预计算 evidence，并只允许提交最多两个真正进入执行层的不同 SQL。

## 4. RepairPacket

RepairPacket 是 Direct 与 Repair 之间的紧凑协议，包含：

```text
failure_class
previous_sql
normalized_sql
execution_error
required_columns
generation_plan
ast_diagnostics
referenced_schema
candidate_schema
result_metadata
attempted_sql_fingerprints
allowed_evidence_tools
```

约束：

- 不包含 gold SQL 或 gold CSV。
- 不包含 column mapping。
- 不包含 benchmark level。
- schema 只保留最相关表列，完整 datasource 仅存在于本地工具上下文。
- 历史 SQL 使用 AST fingerprint 去重。

## 5. 错误分类

Repair v2 将错误统一分类为：

| Failure class | 含义 |
| --- | --- |
| `syntax_or_binding` | SQL 语法或表列绑定错误 |
| `missing_output_contract` | required output alias 或 projection 不完整 |
| `ambiguous_column_binding` | 多张表存在相似列，provider 不确定 |
| `column_provider_mismatch` | 引用列属于另一张未正确连接的表 |
| `empty_result` | SQL 可执行但返回空结果 |
| `weak_join_path` | join overlap 弱、fan-out 异常或 key 不可信 |
| `type_mismatch` | literal、predicate 或 join 两侧类型不兼容 |
| `aggregation_or_order` | 聚合、least/most、排序或 limit 结构错误 |
| `high_semantic_risk` | 预留给第二阶段非空结果审计 |

分类只依据 Direct SQL、AST、执行错误、输出契约和公开 datasource，不读取 benchmark 难度。

## 6. Repair MCP 工具

### 6.1 `repair_bindings`

用于 binding、provider 和 output contract 错误：

- 检查 AST 中的 SELECT、WHERE、JOIN、GROUP BY 和 ORDER BY 列。
- 找出真实拥有引用列的 datasource。
- 对唯一 provider 做确定性 rebinding。
- 使用 required columns、question term、dtype、literal 与 sample value 推断脏列。
- 必要时补充有数据 overlap 支持的 join。
- 生成完整候选并执行 preflight。

### 6.2 `find_semantic_evidence`

在全部可见 datasource 中查找：

- question entity 的实际值命中。
- dtype 和 distinct 信息。
- required output 的语义候选。
- candidate table 和 physical column。

该工具是底层 evidence 能力，可被复合诊断调用；重复相同请求会命中缓存。

### 6.3 `explain_empty_result`

对空结果 SQL 做阶段化诊断：

- 去除 WHERE 后的基线行数。
- 每个 join 加入后的行数。
- 每个 predicate 加入后的行数。
- 首个把结果变成 0 的阶段。
- literal 在其它候选列中的值命中。

工具只针对已定位的归零假设生成候选，不做无依据的大范围重写。

### 6.4 `verify_join_path`

用于验证指定 join：

- value overlap。
- distinct 与 null rate。
- join rows。
- fan-out。
- key/name 特征。
- support level。

### 6.5 `repair_join_path`

在 `verify_join_path` 基础上搜索替代 join，并对候选做本地执行。支持常规 key overlap 和 offset-normalized identifier。

### 6.6 `repair_type_mismatch`

检查字符串、数值、日期和 identifier 的兼容性，只生成能够通过静态校验与本地执行的 cast、predicate 或 join 候选。

### 6.7 `build_semantic_repair_plan`

组合 question intent、required output、值命中、provider 与 join evidence，恢复：

- 输出列和 alias。
- predicate binding。
- `COUNT`、`AVG`、`SUM`、`MAX`、`MIN`。
- least/most 对应的排序方向。
- 必要的 limit。

### 6.8 `submit_candidate`

候选注册前必须：

- 为只读 SQL。
- AST 可解析。
- 表列可解析。
- required output contract 完整。
- 本地执行成功且非空。
- 与 Direct 和历史 submission 不重复。

Agent 只提交 candidate ID，工具层执行保存的 SQL，避免模型复制候选时再次引入错误。

### 6.9 `submit_repair`

仅用于没有 candidate 的 fallback：

- AST 等价 SQL 直接拒绝。
- 静态无效 SQL 不消耗 execution submission budget。
- 最多执行两个不同 SQL。
- 必须声明 failure hypothesis 与 changed assumptions。
- 成功后立即终止 SDK turns。

## 7. 自动候选收敛

`repair_auto_submit_candidates=true` 时，Repair Agent 会在启动 Claude 前运行与 failure class 对应的确定性诊断。

如果工具已经生成推荐的非空 candidate：

1. 本地调用 `submit_candidate`。
2. 直接返回确定性结果。
3. 不启动 Claude SDK。
4. Repair input/output token 为 0。

同一 Direct 输出回放中，Agent 选择候选与自动候选：

- Repair selected 均为 14。
- Repair exact 均为 6。
- 12 个 candidate 任务选择一致率为 12/12。

因此自动提交只去除了无业务价值的 Agent turns，没有改变候选质量。

## 8. 可观测性更新

每个任务新增以下 Repair 字段：

```text
repair_failure_class
repair_trigger_reason
mechanical_repair_applied
repair_evidence_calls
repair_submission_count
repair_proposal_count
repair_static_rejection_count
repair_candidate_count
repair_candidate_ids
repair_evidence_history
repair_selected_source
repair_recovery_status
repair_prompt_tokens
repair_duration_ms
```

同时记录：

- Direct 与 Repair 分阶段时延。
- Direct 与 Repair 分阶段 token/cost。
- SDK turns。
- HTTP/model request 数。
- tool handler 开始时间和执行耗时。
- evidence payload 长度、SHA-256 与完整 payload。

这些字段可以验证工具是否被调用、结果是否回传、候选如何生成以及最终使用了哪个结果。

## 9. 配置与默认值

```python
pipeline_mode = "hybrid"
repair_mode = "evidence_v2"
repair_high_risk_gate = False
repair_max_evidence_calls = 1
repair_max_submissions = 2
repair_compact_context = True
repair_auto_submit_candidates = True
```

环境变量：

```text
EXTRACTION_PIPELINE_MODE=hybrid
EXTRACTION_REPAIR_MODE=evidence_v2
```

回滚方式：

- 使用 `EXTRACTION_PIPELINE_MODE=claude` 跳过 Hybrid。
- 使用 `EXTRACTION_REPAIR_MODE=legacy` 回到旧 Repair。
- 将 `repair_auto_submit_candidates=False` 保留新工具但恢复 Agent 选择 candidate。

## 10. Benchmark 与公平性

本次更新没有修改 HDR-Bench 文件或评分逻辑：

- l0 仍暴露完整 SQLite user tables。
- l1/l2 仍按 manifest registry 暴露相关表。
- l3 仍使用 full directory view，包含干扰 datasource。
- 不使用 gold、column mapping、benchmark level 或 case-specific hardcode。
- native fallback 和 SQL cache 在正式实验中均关闭。

Repair 工具的本地执行只用于验证候选是否安全、可执行且非空，不参与 exact 评分，也不能访问 gold。

## 11. 实验结果

固定前 15 个 case、4 个 level、共 60 个任务：

| 指标 | 旧 Repair v2 | 新 Repair v2 |
| --- | ---: | ---: |
| Success | 41/60 | 51/60 |
| Exact | 20/60 | 24/60 |
| Avg latency | 25.37s | 15.78s |
| P90 latency | 50.65s | 29.93s |
| Total tokens | 360,053 | 251,799 |
| Repair exact recovery | 2/21 | 6/21 |
| Repair avg latency | 37.66s | 13.52s |
| Repair input tokens | 213,203 | 108,769 |

400-task 历史无模型审计：

| 指标 | 结果 |
| --- | ---: |
| Repair tasks | 112 |
| Evidence tasks | 106 |
| Evidence success | 101 |
| Tasks with candidates | 34 |
| Candidates | 90 |
| Evidence avg latency | 382.4ms |
| Evidence P90 | 889.0ms |

## 12. 测试

```powershell
$env:PYTHONPATH=(Resolve-Path 'src').Path
python -m pytest -q
```

结果：

```text
60 passed
```

覆盖：

- Direct/Hybrid 路由。
- 每类 Repair evidence 工具。
- Candidate 生成、注册和提交。
- AST 等价 SQL 拒绝。
- Evidence cache 和 budget。
- 静态拒绝不消耗执行预算。
- 成功 hook 立即终止。
- 自动候选跳过 SDK。
- Benchmark 公平边界。
- Legacy 和 direct-only 兼容。

## 13. 已知限制

1. 无 candidate 时，Claude 自由 `submit_repair` 在本轮仍没有 exact 恢复。
2. l3 仍为 0 exact，复杂 datasource 选择和多跳 join 需要后续专用工具。
3. 当前只修显式失败，不审计非空但语义错误的 Direct 结果。
4. Candidate 的非空预执行不能替代最终语义正确性判断。
5. High-risk gate 保持关闭，直到单独实验满足质量和时延门槛。
