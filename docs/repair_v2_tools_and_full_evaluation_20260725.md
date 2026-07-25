# Repair v2 工具改进与 4x15 完整评测报告

## 1. 结论摘要

本轮将 Repair v2 从“模型读取诊断信息后自由重写 SQL”改为“按错误类型运行专用诊断，工具生成并验证候选 SQL，模型或系统按 candidate ID 提交”。所有改动均位于正式项目的数据提取系统中，没有修改 HDR-Bench、gold、column mapping、case 顺序或评分逻辑。

在相同的前 15 个 case、4 个难度、共 60 个任务上：

| 版本 | Success | Exact | 平均时延 | P50 | P90 | Total tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 旧 Repair v2 | 41/60 | 20/60 | 25.37s | 10.40s | 50.65s | 360,053 |
| 专用工具 + Agent 选候选 | 53/60 | 24/60 | 15.49s | 8.76s | 39.29s | 346,862 |
| 专用工具 + 自动提交候选 | 51/60 | 24/60 | 15.78s | 9.87s | 29.93s | 251,799 |

相对旧 Repair v2，最终自动候选版本：

- Exact 增加 4 个，从 33.3% 提升到 40.0%。
- 平均时延下降 37.8%。
- P90 时延下降 40.9%。
- 总 token 下降 30.1%。
- Repair input token 从 213,203 降至 108,769，下降 49.0%。
- Repair exact recovery 从 2/21 提升到 6/21，即从 9.5% 提升到 28.6%。
- 60 个任务没有 HTTP、认证或 MCP 初始化错误。

因此，新的 Repair 工具链已经同时带来质量和时延收益，可以启用为默认 Repair 模式。需要保留的结论边界是：当前有效恢复主要来自机械修复和工具生成候选，模型自由重写 SQL 的恢复率仍为 0，l3 也仍没有 exact match。

## 2. 问题验证

此前怀疑 Repair 效果差有两个原因：

1. MCP 工具没有提供真正的新证据。
2. 模型没有正确调用工具，或工具结果没有正确返回模型。

历史运行审计证明，这两个猜想都只解释了一部分问题。

旧 Repair v2 中，模型确实调用了 MCP：

| Tool | Calls |
| --- | ---: |
| `find_semantic_evidence` | 12 |
| `verify_join_path` | 3 |
| `explain_empty_result` | 4 |
| `submit_repair` | 37 |

工具返回也进入了 SDK 对话和结果日志，不是调用失败或结果丢失。但旧 evidence 通常只返回候选列、overlap 或归零阶段，模型仍需自行把证据重新组合成完整 SQL。37 次 `submit_repair` 全部失败，主要表现为：

- 重复提交与 Direct AST 等价的 SQL。
- 生成静态无效 SQL。
- 修改了列名，但没有同步修改 provider table 或 join。
- 找到了证据，但没有将证据落实到可执行 SQL。

所以核心问题不是“模型完全没有调用工具”，而是旧工具协议把最困难、最容易出错的最后一步继续交给了模型。

### 2.1 400-task 历史离线审计

更新后的审计脚本对既有 400-task Hybrid 结果做了无模型重放：

| 指标 | 结果 |
| --- | ---: |
| 历史任务 | 400 |
| Repair 任务 | 112 |
| 模型调用 | 0 |
| 使用 gold | false |
| 使用 column mapping | false |
| Evidence tasks | 106 |
| Evidence success | 101 |
| 生成 candidate 的任务 | 34 |
| Candidate 总数 | 90 |
| Evidence 平均耗时 | 382.4ms |
| Evidence P90 | 889.0ms |

该结果说明专用 evidence 工具本身是低时延且可稳定执行的。112 个历史 Repair 中，34 个已经可以得到经执行验证的候选；剩余任务主要需要继续扩展语义和多跳 join 的候选构造能力，而不是增加通用 Agent turns。

## 3. 新 Repair Pipeline

```text
Direct SQL
  -> 确定性失败分类
  -> 安全机械修复
  -> 按错误类型运行一个专用诊断工具
  -> 工具生成候选 SQL
  -> AST 静态校验
  -> 本地预执行
  -> 只注册可执行且非空的 candidate
  -> submit_candidate(candidate_id)
  -> 成功后立即返回
  -> 无候选时才启动 Claude，允许 submit_repair
```

当前默认配置：

```text
repair_mode=evidence_v2
repair_auto_submit_candidates=true
repair_max_evidence_calls=1
repair_max_submissions=2
repair_high_risk_gate=false
```

候选自动提交不会读取 benchmark 答案。它只依据 question、required output contract、Direct SQL、执行错误、公开 datasource schema、sample values 和本地执行结果。

## 4. 错误分类与工具路由

| Failure class | 首选工具 | 处理目标 |
| --- | --- | --- |
| `syntax_or_binding` | `repair_bindings` | 修正可证明的表列绑定和限定符错误 |
| `missing_output_contract` | `repair_bindings` | 修正 projection、required alias 和输出列 |
| `ambiguous_column_binding` | `repair_bindings` | 用 dtype、literal、sample 和语义相似度选择 provider |
| `column_provider_mismatch` | `repair_bindings` | 找到真实拥有该列的表，并补足受支持 join |
| `empty_result` | `explain_empty_result` | 定位首个归零 join/predicate，并生成放宽候选 |
| `weak_join_path` | `repair_join_path` | 比较 overlap、null、distinct 和 fan-out，替换弱 join |
| `type_mismatch` | `repair_type_mismatch` | 检查 literal/column 类型，生成类型兼容谓词或 join |
| `aggregation_or_order` | `build_semantic_repair_plan` | 恢复 count/sum/avg/max/min、least/most 和排序结构 |
| `high_semantic_risk` | `build_semantic_repair_plan` | 综合输出、谓词、join 和聚合证据生成候选 |

### 4.1 `repair_bindings`

该工具不是简单返回“可能是某列”，而是执行以下步骤：

1. 用 AST 找出 SELECT、WHERE、JOIN、GROUP BY 和 ORDER BY 中的列引用。
2. 将引用列与所有 datasource 的真实物理列对照。
3. 对唯一 provider 做确定性 rebinding。
4. 对脏列使用 required column、question term、数据类型、literal 和 sample value 评分。
5. 需要跨表时，只使用有 overlap 支持的 join。
6. 生成完整 SQL，并通过静态校验和本地预执行后注册 candidate。

### 4.2 `explain_empty_result`

该工具对空结果 SQL 做阶段化执行：

1. 执行去除 WHERE 的基线查询。
2. 逐个加入 JOIN，记录每一步行数。
3. 逐个加入 predicate，记录首个归零阶段。
4. 检查 predicate literal 是否出现在其它候选列。
5. 生成只改变归零假设的候选 SQL。

这样返回的不只是“结果为空”，而是“哪个 join 或 predicate 首先把结果变为 0”。

### 4.3 `repair_join_path`

该工具对 join 候选计算：

- 左右列值 overlap。
- distinct 数和 null rate。
- join 后行数。
- fan-out。
- key/name 特征。
- offset-normalized key 支持。

只有有数据支持的 join 才能生成 candidate。原始 SQL 中未经支持的 join 不会被直接接受。

### 4.4 `repair_type_mismatch`

该工具区分数值、字符串、日期和 identifier，检查：

- 比较两侧的数据类型。
- literal 是否与物理列类型兼容。
- cast 是否安全。
- join key 是否需要规范化。

它只生成能够通过本地预执行的候选，不把猜测性 cast 直接交给执行层。

### 4.5 `build_semantic_repair_plan`

该工具处理 SQL 能执行但查询结构明显错误的情况，综合推断：

- required output 应来自哪一列。
- question 中的实体值应绑定到哪一列。
- 是否要求 `COUNT`、`AVG`、`SUM`、`MAX` 或 `MIN`。
- “least/most”是否需要排序和 limit。
- 输出列、predicate 列之间需要哪条受支持 join。

它输出的是完整候选计划和 candidate，而不是只给模型一组松散提示。

### 4.6 `submit_candidate`

每个 candidate 在注册前必须满足：

- SQL 为只读查询。
- AST 可以解析。
- 表和列可以解析。
- required output contract 完整。
- 本地执行成功。
- 结果非空。
- 与历史 SQL fingerprint 不重复。

`submit_candidate` 接收 candidate ID，由工具层执行保存的 SQL。模型无法在提交过程中抄错、改错或丢失 alias。

### 4.7 `submit_repair`

当专用工具无法生成 candidate 时，才允许 Claude 自由提交 SQL。改进后的预算规则为：

- AST 等价 SQL直接拒绝。
- 静态无效 SQL 不消耗执行 submission budget。
- 只有真正进入执行层的不同 SQL 才计入最多 2 次 submission。
- 每次提交必须说明 failure hypothesis 和 changed assumptions。

该路径仍然保留，是为了覆盖工具尚未建模的错误；但当前 4x15 中它仍没有恢复任务。

## 5. 可观测性与证据回传

结果 JSON 新增或完善以下字段：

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
repair_sql_changed
repair_selected_source
repair_recovery_status
repair_prompt_tokens
repair_duration_ms
```

`repair_evidence_history` 保存每次 evidence 的工具名、参数缓存键、payload 长度、SHA-256 和完整 payload。由此可以审计：

- 工具是否真的被调用。
- 返回是否成功。
- 返回内容是否进入上下文。
- 是否重复调用同一证据。
- 候选是否由该证据生成。

相同 evidence 请求会命中缓存，不重复消耗 evidence budget。

## 6. 实验设置

| 项目 | 设置 |
| --- | --- |
| 项目 | `DataFlow-Table_SDK` 正式项目 |
| Benchmark | `hdrbench_full150_v1` |
| Case | 固定前 15 个 |
| Levels | `l0,l1,l2,l3` |
| Tasks | `15 x 4 = 60` |
| Variant | A |
| Backend | Hybrid Direct + Repair |
| Direct model | GLM-4-Flash |
| Repair orchestration | Claude Agent SDK |
| SQL cache | disabled |
| Native fallback | disabled |
| Column mapping hints | disabled |
| l3 | full directory view，包含干扰 datasource |
| Scoring | 与既有 HDR-Bench runner 完全一致 |

三个版本都没有修改 benchmark。模型和 Repair 工具均不可访问 gold、benchmark level 特例或 column mapping。

## 7. 总体结果

| 指标 | 旧 Repair v2 | Agent 选候选 | 自动提交候选 |
| --- | ---: | ---: | ---: |
| Tasks | 60 | 60 | 60 |
| Success | 41 | 53 | 51 |
| Exact | 20 | 24 | 24 |
| Avg latency | 25.37s | 15.49s | 15.78s |
| P50 latency | 10.40s | 8.76s | 9.87s |
| P90 latency | 50.65s | 39.29s | 29.93s |
| Input tokens | 339,546 | 330,243 | 235,132 |
| Output tokens | 20,507 | 16,619 | 16,667 |
| Total tokens | 360,053 | 346,862 | 251,799 |
| Proxy requests | 67 | 51 | 28 |
| Model requests | 127 | 111 | 88 |
| SDK turns | 135 | 127 | 92 |
| HTTP errors | 0 | 0 | 0 |

自动版本与 Agent 选候选版本的 Exact 相同。Success 的 53 与 51 差异来自两次完整运行中 Direct 模型输出的随机差异，不是自动提交候选导致。

## 8. Repair 专项结果

| 指标 | 旧 Repair v2 | Agent 选候选 | 自动提交候选 |
| --- | ---: | ---: | ---: |
| Repair triggers | 21 | 21 | 21 |
| Repair selected | 2 | 14 | 12 |
| Repair exact | 2 | 6 | 6 |
| Repair exact recovery | 9.5% | 28.6% | 28.6% |
| Avg Repair latency | 37.66s | 14.43s | 13.52s |
| Repair input tokens | 213,203 | 203,818 | 108,769 |
| Tasks with candidate | 0 | 12 | 10 |
| Registered candidates | 0 | 55 | 47 |
| Actual submissions | 37 | 14 | 14 |

自动版本的 Repair 来源：

| Source | Tasks |
| --- | ---: |
| `deterministic_repair` | 2 |
| `deterministic_candidate_repair` | 10 |
| `none` | 9 |

其中 12 个被 Repair 接管的任务包含 6 个 exact。无 candidate 后启动 Claude 的自由提交路径没有产生成功恢复。

## 9. 同一 Direct 输出回放

为了排除 GLM 每次生成不同 Direct SQL 的影响，将“Agent 选候选”运行中的 21 份 Direct 输出原样交给自动候选实现回放：

- Agent 版本 Repair selected：14。
- 自动版本 Repair selected：14。
- Agent 版本 Repair exact：6。
- 自动版本 Repair exact：6。
- 12 个有 candidate 的任务中，双方选择相同 candidate：12/12。
- candidate mismatch：0。

这说明在同一 Direct 输入下，自动提交没有降低质量。它只是去掉了模型读取候选、复制 SQL、再次调用工具的多余 turns。

## 10. 分难度结果

最终自动候选版本：

| Level | Success | Exact | Avg | P90 | Tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| l0 | 15/15 | 10/15 | 8.83s | 12.52s | 20,802 |
| l1 | 15/15 | 10/15 | 9.14s | 13.38s | 21,172 |
| l2 | 14/15 | 4/15 | 10.85s | 16.64s | 36,971 |
| l3 | 7/15 | 0/15 | 34.32s | 66.02s | 172,854 |

结论：

- l0/l1 已接近“Direct 快速完成，Repair 只做低成本兜底”的目标。
- l2 有 1 个 Repair exact 恢复，证明 dirty-column 工具开始有效，但仍有较大空间。
- l3 仍是主要瓶颈，占总 token 的 68.6%，且没有 exact。当前候选可以提高执行成功率，但还不能可靠恢复复杂语义和干扰 datasource 选择。

## 11. 验收结果

| Gate | 目标 | 结果 |
| --- | --- | --- |
| Repair exact recovery | 至少 15% | 28.6%，通过 |
| Repair acceptable | 不低于旧版 | 12 vs 2，通过 |
| Avg Repair latency | 小于 30s | 13.52s，通过 |
| P90 total latency | 明显下降 | 50.65s -> 29.93s，通过 |
| Repair input tokens | 至少下降 50% | 49.0%，四舍五入边界，接近但严格未过 |
| Overall exact | 不低于旧版 | 24 vs 20，通过 |
| Execution success | 不降低 | 51 vs 41，通过 |
| Infra errors | 不新增 | 0，通过 |

综合判断为“可以启用，但仍需继续完善”。质量、平均时延、尾延时和总 token 均有显著改善；Repair input token 距严格 50% 门槛只差约 1 个百分点。

## 12. 测试

完整测试命令：

```powershell
$env:PYTHONPATH=(Resolve-Path 'src').Path
python -m pytest -q
```

结果：

```text
60 passed in 4.54s
```

覆盖包括：

- 各 failure class 的工具路由。
- binding、dirty column、join、empty、aggregation 候选生成。
- candidate 注册和 ID 提交。
- 相同 SQL 拒绝。
- 静态拒绝不消耗 submission budget。
- evidence cache。
- 成功 hook 立即终止。
- 自动候选跳过 SDK。
- compact packet 不包含 gold、mapping 或 benchmark level。
- legacy、direct-only 和 Hybrid 兼容。

## 13. 当前限制与后续优先级

1. 无 candidate 时的 Claude 自由修复仍为 0 次恢复。下一步不应增加通用 turns，而应继续扩大专用工具可构造候选的错误覆盖。
2. l3 的核心问题已从“SQL 不可执行”转为“可执行但语义错误”。需要独立开发 datasource-set evidence、实体到列的值级定位，以及多跳 join graph 候选。
3. 高风险 gate 仍保持关闭。当前系统只修显式失败，不替换已经执行成功但可能语义错误的 Direct 结果。
4. 非空不等于正确。工具预执行只保证候选安全、可执行且非空，最终 exact 提升仍需要更强的无 gold 语义风险判定。
5. 建议下一轮先针对本轮 15 个 l3 case 做错误类型分层，再扩展工具，不直接增加 Agent token 或重试次数。

## 14. 结果文件

- 旧版：`HDRBench-Exp-Results/extraction_sdk/glm_flash_repair_v2_eval_15x4_20260725/summary.json`
- Agent 选候选：`HDRBench-Exp-Results/extraction_sdk/glm_flash_repair_v2_candidates_15x4_20260725/summary.json`
- 自动提交候选：`HDRBench-Exp-Results/extraction_sdk/glm_flash_repair_v2_auto_candidates_15x4_20260725/summary.json`
- 工具证据审计：`docs/repair_v2_mcp_evidence_audit_20260725.md`
- 实现说明：`docs/repair_v2_implementation_20260725.md`
