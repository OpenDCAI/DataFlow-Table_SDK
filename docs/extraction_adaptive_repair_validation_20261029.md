# Extraction：可观测错误触发与有界修复验证

## 结论与适用范围

已实现一个显式启用的新策略 `repair_policy_mode="adaptive_evidence"`。它解决的是运行时看得见的问题没有触发修复、诊断没有结论却收口，以及部分工具与错误类型不匹配的问题。没有承诺识别所有业务语义错误，也没有把本次结果替换为既有 52/60、Spider 或 BIRD 的正式成绩。

旧策略保留，默认仍为 `legacy`。本次代码尚未提交或推送。论文原 section 不提前改成采用了本次新策略的成绩。

## 为什么有错误却不修复

1. **看起来能执行，不代表业务正确。** 旧版主要拦截执行失败、空结果和缺少输出列。SQL 可执行、非空、列名齐全但选错总体或聚合口径时，可能直接交付；官方评分器事后判错并不意味着运行时已有相同信息。
2. **已知要求检查太晚。** 调用者显式提供的唯一键、非空字段和最小行数约束，原来可能在最终返回时才被检查，没有接回 Hybrid 的修复路径。
3. **工具运行成功不等于查明原因。** 旧版前置诊断返回 `success=True`、但没有候选时，可能只留下 `submit_repair`；一些需要继续检查的情况因此过早收口。

此前 60 题开发记录为：49 条正确且未修复、3 条经修复正确、8 条错误且未进入修复。不能从这组小样本推出修复成功率普遍为 100%，也不能声称本次已经修好原来的 8 条。

## 本次改动

### 1. 将公开约束违例接回修复

新策略在快速结果被接受前，检查显式调用者输出契约，以及现有文档解析器能够可靠提取的行级公式。违例或契约无法验证会触发修复；修复提交和 Hybrid 最终选择时再次检查真实结果，不信任模型自报的 PASS。

`observe` 模式不会被擅自变成契约强制执行。没有明确声明的非空、唯一性或最小行数要求，不会自动猜出来。公式观测只针对已有受支持的文档公式，不解释任意业务文字；采样一致也不等于整个结果正确。

### 2. 不再因诊断接口成功而提前关闭工具

新策略保留错误类别相关的原有工具，并增加有界 `inspect_repair_evidence`。诊断结果区分 `issue_observed` 与 `inconclusive`。模型可以在同一个证据总预算内选择进一步检查或提交，不重复白送新预算；缓存命中不重复计费。

前置证据生成的语义候选不再由程序直接盲选执行，而由修复 agent 根据问题和证据选择 `submit_candidate` 或自由编写 `submit_repair`。纯标识符机械修复仍可本地执行，但也不能绕过公开约束检查。

### 3. 补齐确实缺失的观察能力

- 分组 Binder 错误路由到聚合/粒度诊断，展示 SELECT 表达式、聚合表达式、非聚合投影和 GROUP BY，而不是只按普通字段绑定错误处理。
- 非 JOIN 的 CAST 错误可检查缓存样本中的转换失败值、类型、样本规模和是否完整；不擅自将 CAST 换成 TRY_CAST 或丢掉坏数据。
- 语法错误直接复用解析器错误，不先全源扫描。
- `focus="source_search"` 提供一次单独计入预算的跨源样本检索：至多 64 个表、每表 32 列、每列 128 行缓存样本，返回最多 8 个命中。它不是任意 shell、文件搜索或全表查询。

### 4. 合法空结果有独立结束方式

空结果先经过原有 `explain_empty_result`。如果 agent 根据问题与实测证据判断该总体确实为空，可以调用 `accept_empty_result`，说明理由，并重新执行原始 SQL、检查输出约束后交付 0 行。不得放宽过滤条件制造非空；要求至少一行的契约仍不能被绕过。

这个动作表示“有依据地接受当前空总体”，不是证明业务语义绝对正确。

### 5. 避免诊断关联本身造成内存爆炸

`verify_join_path` 的等值关联行数改为按规范化键频次数积求和，而不是物化可能呈平方增长的 JOIN。保留原有键比较语义、空键排除和 fan-out 定义。20,000 × 20,000 行的两键测试准确算出 200,000,000 个匹配、fan-out=10,000，测试禁止调用 `DataFrame.merge`。

这不代表所有旧工具都已变成有界采样工具：部分原有候选生成仍会加载完整来源，本次没有无条件开放这些工具。

## 小规模真实模型对照

采用 3 个预先固定的受控反例，先由真实 SQL 引擎执行同一初始 SQL，再让旧/新修复控制器处理。使用相同的 `claude-sonnet-5` 和真实 Claude SDK/MCP 工具，而不是模拟模型输出；每个分支最多 4 次实际模型调用、相同的 2 次证据预算和 2 次执行提交预算，无自动重跑。期望答案只用于本地检查，没有传给模型。

这验证的是 **修复子流程**，不包括重新生成最初 SQL，也不是 BIRD/Spider 全量准确率。

| 固定案例 | 旧策略 | 新策略 | 旧/新实际模型调用 | 旧/新修复耗时 |
| --- | --- | --- | --- | --- |
| 非空但违反每地区一行的明确要求 | 未触发修复，结果不正确 | 触发修复，按地区求和后正确 | 0 / 1 | 0.01 / 11.69 s |
| 聚合缺少 GROUP BY | 修复正确 | 修复正确 | 1 / 1 | 8.00 / 7.03 s |
| 数据确实没有 paid 订单 | 反复改写仍不能交付合法空集 | 保留原过滤条件，复核后正确交付空集 | 3 / 1 | 26.72 / 13.57 s |
| 合计 | 1/3 | 3/3 | 4 / 3 | 不据此推断总体速度提升 |

调用账本：7 次开始、7 次回执、0 条 HTTP 错误、0 条用量未知；输入 42,446 token，其中缓存输入 38,015，输出 2,810。观察到账户扣额 **$0.035522**，按既有 500,000 quota units/USD 换算；这是账户观测差，不是逐请求价格发票。结束时读到余额 $126.656424，非持续实时余额。

随后对最终代码离线回放了本次 6 个分支实际选择的工具和 SQL，结果全部与实测相符，不增加模型调用。后续新增的机械修复再分类与巨大 JOIN 防护通过离线回归；没有为这些保护重复购买整轮模型评测。

## 回归与边界

最终回归集合 **218 项通过，0 失败、0 错误**，其中新策略测试 26 项；覆盖原阶段交接、SQL 修复、输出契约、作用域和原生执行预算。最终回执见 `runs/repair_improvement_20261029_r1/regression_final.xml`。22 条 warning 来自 JUnit xunit2 对 `record_property` 的兼容提示，不是运行失败。早期测试回执也保留，包括新增测试误用关键字接口时的失败回执，不覆盖审计记录。

原 BIRD 对照的 140 个冻结文件和 15 个运行时文件逐项核对，哈希均未变化。`git diff --check` 通过。

正常结果的离线控制测试不产生额外修复模型调用。新策略不默认增加所有请求的提示长度，不默认开全工具；只有触发公开问题的任务才进入修复。生产配置中的模型轮数、诊断次数和执行提交次数是不同预算，不能把它们当作同一个“20 步”；完整评测仍需外层实际调用计数 harness。

本实验只支持“可观测问题的闭环得到改善”，尚不能支持“52/60 提升到某个新分数”、所有业务错误可检测，或大规模延迟/费用必然下降。下一轮应冻结配置后做独立配对，不能拼接历史最好答案。

## 使用方法与证据

```python
entry = ExtractionEntry(
    repair_policy_mode="adaptive_evidence",
    repair_max_evidence_calls=2,
    repair_max_submissions=2,
    # 模型、端点等仍显式使用项目当前配置。
)
result = entry.extract(
    question=question,
    datasource_specs=sources,
    required_columns=required_columns,
    output_contract=caller_declared_contract,
    semantic_context=business_documentation,
)
```

- `src/tableflow/extraction/core/repair_policy.py`：公开结果检查和有界诊断。
- `src/tableflow/extraction/agents/hybrid_sql_agent.py`：修复触发和返回前再检查。
- `src/tableflow/extraction/agents/repair_agent.py`：新策略工具选择和停止控制。
- `src/tableflow/extraction/tools/repair_tools.py`：证据预算、空结果复核和实际 SQL 提交。
- `packages/tableflow-bench/extraction/tests/test_adaptive_repair_policy.py`：新策略测试。
- `experiments/repair_policy_pilot_20261029.py`：固定 3 题真实 SDK 小对照，不默认发起模型调用。
- `experiments/audit_repair_policy_pilot_20261029.py`：全部请求对账和真实工具轨迹离线回放。
- `runs/repair_improvement_20261029_r1/summary.json`：结果、用量与回放汇总。
- `runs/repair_improvement_20261029_r1/baseline_extraction`：本次修改前代码。
- `runs/repair_improvement_20261029_r1/candidate_source_final`：最终候选代码快照。
- `runs/repair_improvement_20261029_r1/live_sdk`：原始请求、回执、费用、初始数据及执行结果；真实小试对应源码哈希单列在该目录 manifest 中。
