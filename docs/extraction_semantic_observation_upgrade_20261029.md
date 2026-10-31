# Extraction 低成本语义疑点检查升级

## 本次实现

延续 `repair_policy_mode="adaptive_evidence"`，不增加默认的 LLM-as-judge。由确定性检查给出公开、局部、有范围的证据，原修复 agent 根据证据选择继续检查、修改 SQL，或说明理由保留原查询。硬约束不能被“保留原结果”绕过。

旧默认仍为 `legacy`，已有正式分数、数据和冻结源码不变；本次尚未提交、推送。没有修改当前打开的论文 section，也没有将这些改动归入历史成绩。

### 公开约束真正接入调用链

- SDK 在新策略中读取结构化 `public_model_contract.columns`，将明确的列声明及无条件内置 `unique` / `not_null` 测试转为输出契约。
- 与显式调用者契约合并，保留已有约束；不从任意描述文本猜唯一性或非空，不执行自定义测试、条件测试或带配置的测试。歧义和截断元数据不作为可靠约束。
- enforce / observe 语义不变。约束在交付前检查，并接入已有 Hybrid 修复和修复后检查。
- 系统 stage 现在可透传 `repair_policy_mode`、证据和提交预算；Spider 模块适配器新增显式 `module_repair_policy_mode`，无需只在测试中手动调用新机制。
- 模块回执补记 `hybrid_metrics`、公开约束来源和保留结果的理由，后续可以区分“未修复”和“修复后仍错”。

### 过滤取值与正则活动观察

- 在实际 SQL 执行成功后，检查已有缓存样本；不额外加载完整来源、不增加模型请求来生成检查规则。
- 对可明确绑定物理列的字符串等值过滤，若样本没有原字面值、却有唯一的大小写或首尾空白变体，返回定向复核信号。COUNT 返回一行零也可触发，不再只看结果是否零行。
- 这不代表原值在完整数据中不存在，也不自动替换过滤值。样本没有任何近似值时，不仅凭“未见过”触发修复。
- 对可绑定原始列、字面正则和替换文本的 `regexp_replace`，用 DuckDB 自身语义检查样本匹配数和变化数。只有“原模式零匹配，而一层转义解释改变后能匹配”的具体差异才触发复核；普通 no-op 不自动判错。
- CTE 内部按作用域绑定；CTE 遮蔽物理表、复杂子查询无法安全追溯、OR/NOT 等不支持情况不猜。最多 8 个探测，每个检查不超过 128 行；正则输入限长，过长值不截短后冒充原值。
- 证据随执行 SQL 绑定，不借用已弃用候选的观察来判断最后答案。

### 原 agent 可以修，也可以有依据地不修

新增 `accept_observed_result`，需要先收集证据、说明具体理由，再重执行当前 SQL。只有非空结果及硬约束检查通过，且确实有本次软疑点时才允许接受。

接受回执绑定 SQL 和证据哈希；SQL 或证据变化后旧回执不适用。它表示 agent 已复核，不是语义证明。合法空结果仍走此前的独立复核入口。所有动作继续使用原来的证据、执行提交和外层模型调用预算，不另发免费额度。

### 最终交付完整性

增加通用只读 `check_delivery`：检查调用者明确指定的非空文件、DuckDB 关系是否存在以及必要列是否存在，限制为工作区内的路径；不推断所有项目模型都是必需输出，也不读取评分器要求来生成契约。

系统 stage 发布时可应用 `delivery_contract`；文件写入成功但契约不满足时，明确报告 `delivery_contract_not_satisfied`，不暴露为已接受的下游路径，不伪装成磁盘写入故障。

Spider 项目 agent 的 native-tools / JSON-action 收尾接入同一检查。显式要求的关系缺失时，将诊断返回原 agent，在剩余步数内继续编辑和物化；预算耗尽不会额外扩步。没有显式契约时保留旧行为。此检查是交付接口检查，不是证明表中答案正确。

## 实际验证

### 两个真实历史失败的触发回放：0 次模型调用

读取历史原 SQL 和原始公开数据，并验证数据与历史记录哈希；没有读取隐藏答案来决定触发规则，也没有修改 SQL、数据库或评分。

| 历史案例 | 实际观察 | 新检查 |
| --- | --- | --- |
| BIRD-SQL 第 89 题 | SQL 用 East Bohemia；77 行 district 样本中有 east Bohemia | 触发取值复核 |
| Spider movie_recomm001 | 128 行标题样本，原模式匹配 0、改变 0；转义解释诊断匹配 128 | 触发正则复核 |

这是检测覆盖验证，**不是这两道完整任务已重新取得正确评分**。证据：`runs/repair_improvement_20261029_r1/semantic_historical_trigger_replay.json`。

### 真实 SDK / MCP 修复小对照

预先固定 3 个受控案例及同一初始 SQL，期望答案只用于本地评分。两策略同模型，每分支最多 4 次真实调用、2 次证据、2 次执行提交，无自动重试或扩题；不重新生成初始 SQL。

| 案例 | 旧策略 | 新策略 | 新版调用 / 修复耗时 |
| --- | --- | --- | --- |
| 拼写导致 COUNT=0，但题目要求按实际地区取数 | 未触发复核，错误 | 修正取值，正确 | 1 / 7.38 s |
| 年份后缀正则过转义，未清洗任何标题 | 未触发复核，错误 | 查看证据并修正，正确 | 2 / 16.41 s |
| 明确要求大小写精确比较，零计数合法 | 正确 | 保留原 SQL，正确 | 1 / 10.41 s |

本组旧策略 1/3、新策略 3/3；旧策略没有修复调用，新策略共 4 次。不能用这个针对性小样本声称全量正确率提高，也不能说新版一定更省调用。

4 次开始、4 次回执、0 HTTP 错误、0 用量未知；输入 43,044 token，输出 1,403。观察到账户扣额 **$0.01724**，按既有 500,000 quota units/USD 换算，不是独立逐请求发票。

真实工具调用轨迹已在最终代码上离线回放，6 个分支的正确/错误结果与实测一致，不另发模型请求。期望答案没有用于运行时触发或修复。

### 开销与回归

128 行缓存样本、每种 20 次暖测：普通投影观察中位数 8.94 ms、过滤取值 8.87 ms、正则观察 10.25 ms。**只测观察器，不含源加载、画像、原 SQL 或模型耗时。**

正常、无疑点的结果不增加修复模型调用。但被标为软疑点的正确结果仍有代价：本次精确大小写负对照增加 1 次调用、约 10.4 秒。因此默认未切换，后续应在代表性任务集统计触发率、误报和净收益，再决定是否默认开启。

最终回归 **354 项通过，0 失败、0 错误**，其中本次新增测试 26 项。覆盖公开约束、作用域遮蔽、合法零值、无效/无匹配正则、证据绑定、硬约束不能绕过、只读数据库、路径边界、项目补物化、步数不扩张以及 stage 发布状态。22 条 warning 是 JUnit xunit2 对 `record_property` 的兼容提示。最终 JUnit：`runs/repair_improvement_20261029_r1/semantic_regression_final.xml`。早期失败测试回执保留，不覆盖。

原 BIRD 对照的 140 个冻结文件和 15 个运行时文件哈希均未变化；`git diff --check` 通过。本轮模型验证已结束，无自动扩题或后台补跑。

## 使用

SDK：`ExtractionEntry(repair_policy_mode="adaptive_evidence", repair_max_evidence_calls=2)`。stage inputs 可传同名字段。

Spider 模块适配器：`ModuleDbtGenerator(..., module_repair_policy_mode="adaptive_evidence")`。

项目收尾契约示例：

```python
delivery_contract = {
    "required_files": ["models/result.sql"],
    "required_relations": [{
        "database": "project.duckdb",
        "schema": "main",
        "name": "result",
        "required_columns": ["id"],
    }],
}
```

该契约适用于项目 agent。取数 stage 的文件路径相对于本次产物目录，如 `required_files=["extracted.csv"]`，不是项目工作区。

## 仍未覆盖

任意字段业务含义、看似合理但错误的 JOIN、没有明确公开定义的总体或粒度、跨引擎 FLOAT 精度、任意表达式和所有正则/SQL 方言，仍不能自动可靠判断。本次没有新增全量 judge、候选集成或大规模重跑；原来的 52/60、Spider 和 BIRD 分数保持原样。

## 原始证据与代码

- `src/tableflow/extraction/core/semantic_observations.py`
- `src/tableflow/extraction/core/public_constraints.py`
- `src/tableflow/extraction/core/delivery_contract.py`
- `packages/tableflow-bench/extraction/tests/test_semantic_observation_upgrade.py`
- `runs/repair_improvement_20261029_r1/semantic_live_sdk/`：固定输入、请求、回执、所有轨迹与费用。
- `runs/repair_improvement_20261029_r1/semantic_summary.json`：独立对账和实际工具离线回放。
- `runs/repair_improvement_20261029_r1/semantic_candidate_source_final/`、`semantic_integration_source/`：源码及阶段/项目接入快照。
- `runs/repair_improvement_20261029_r1/before_semantic_upgrade/`：本次升级前取数源码。
