# DataFlow-Table SDK 通用能力与作弊补丁审计

- 审计日期：2026-07-20
- 审计快照：`b0bd2fc81d2f0ad5fed87c6fddf552f5f34ae7cc`（`wsh/multi-agent-sdk-v1`）
- 审计范围：当前已跟踪主线中的 processing runtime、tabular IR/optimizer、lesson/hygiene、public finalizer、benchmark adapter 与 offline scorer
- 审计方式：静态数据流追踪、关键模式全库搜索、离线单元测试；未调用 provider
- 变更边界：本轮仅新增本审计文档，没有修改运行代码，没有执行 `git add`、`commit` 或 `merge`

## 1. 结论

本轮没有发现按任务编号直接分支、按 Gold 分数改写结果、把 evaluator 反馈送回 Agent 修复、或 optimizer 读取隐藏答案的主线代码。当前 tabular IR、join optimizer、incremental execution 和 SpreadsheetBench v2 adapter 的公开数据边界总体清楚。

仍有两项必须优先处理：

1. **Workbook preservation 没有形成完整硬门。** 现有 evidence 能检查目标区域和少数特定 preservation 场景，但普通 workbook 编辑没有基于 raw workbook 与公开目标语义的非目标区域改动预算；同时顶层 `workbook_evidence_report.valid` 和 `blocking_issues` 没有直接进入 runtime acceptance。
2. **Expected/example/template sheet 的值仍可进入运行态。** prompt 明确要求模型检查这些 sheet 的 shape 和 values，`inspect_sheet` 又会返回单元格值。对包含答案式 Expected sheet 的公开包，这构成运行态答案通道。

此外，主线仍保留一批任务形状很强的 deterministic validator、hygiene mutation 和 legacy semantic finalizer。它们没有读取 Gold，但会把少数历史样本的解法固化到 runtime，因此不能计为通用 Agent 能力。

## 2. 严重度与总表

| 编号 | 严重度 | 类型 | 结论 | 是否删改 |
|---|---|---|---|---|
| A-01 | Critical | runtime acceptance 缺陷 | Workbook 非目标区域保护不完整，顶层 evidence blocker 未接入 acceptance | 必须改 |
| A-02 | Critical | 明确 runtime 答案通道 | Expected/example/template sheet 的值可由 prompt 和工具读取 | 必须改 |
| A-03 | High | 任务形状软补丁 | S-to-vowel word-pair 专用 validator、lesson 和 checklist 固化完整解法 | 必须删改 |
| A-04 | High | 主动语义 mutation | interval、`group_count`、`violation_severity` 等 exact-pattern hygiene 会直接改生成脚本 | 必须泛化或删除 |
| A-05 | High | 潜在 semantic finalizer mutation | `legacy_semantic` 默认关闭，但生产 runtime 仍可启用大量任务形状 finalizer | 应移出生产 runtime |
| A-06 | High | benchmark 口径污染 | offline scorer 合法隔离，但 benchmark 可按离线分数选 attempt，并可按离线失败重跑整题 | 必须拆分指标口径 |
| A-07 | Medium | benchmark-derived memory | runtime memory 含任务 provenance、具体列名和单样本式 trigger | 应清理 |
| A-08 | Medium | lesson 供应链边界 | 外部 lesson overlay 缺少 task-id/oracle/答案常量静态拒绝，promotion 默认 observe | 应加硬门 |
| A-09 | Medium | API 边界隐患 | `score_rule` 虽被忽略仍进入 runtime API；`workbook_task_contract` 未递归清洗 | 应收紧 |
| A-10 | Low | 命名与分层 | `runtime/preservation_gate.py` 实际是数据集 checkpoint gate，易与 workbook artifact gate 混淆 | 建议迁移/改名 |

## 3. 详细发现

### A-01 Workbook preservation 硬门不完整

**证据位置**

- `processing_sdk_cc/internal/runtime/workbook_evidence.py:47-63`：没有解析到公开目标范围时，除“仅新建 sheet”特例外，evidence 明确标记为 advisory 并直接返回。
- `processing_sdk_cc/internal/runtime/workbook_evidence.py:78-121`：常规路径只统计目标范围内是否发生 value/style/formula 变化，没有遍历和约束非目标区域。
- `processing_sdk_cc/internal/runtime/workbook_evidence.py:187-274`：新加入的保护只覆盖任务文本被 `_task_requests_new_sheet_only` 判定为“仅新建 sheet”的场景。该检查有效，但覆盖面有限。
- `processing_sdk_cc/internal/runtime/workbook_evidence.py:709-713`：cell diff 只比较 value 与 `_style`；sheet order、merged ranges、row/column dimensions、defined names、tables 等结构没有进入常规 diff。
- `processing_sdk_cc/internal/runtime/standalone_runner.py:189-195`：`_public_semantic_checks_valid` 只检查 `public_semantic_checks`，忽略顶层 `valid` 与顶层 `blocking_issues`。
- `processing_sdk_cc/internal/runtime/standalone_runner.py:765-776`：candidate evidence 的 `WORKBOOK_PRESERVATION` claim 同样只来自子检查。
- `processing_sdk_cc/internal/runtime/standalone_runner.py:1736-1743`：runtime acceptance 由基础产物、semantic gate 和上述子检查结果组成，顶层 target missing/unchanged blocker 不会直接拒绝。
- `processing_sdk_cc/internal/runtime/prompts.py:170-171,354-359,703-704`：当前 prompt 已要求 write set、mutation budget 和 preservation snapshot，这是正确方向，但目前属于模型自律，没有确定性 post-artifact enforcement。

**通用现象证据**

一个 Finch workbook 的 raw-vs-Gold 仅有 `structure_mismatch=1`，`value_mismatch=0`、`style_mismatch=0`；模型输出却出现 `value_mismatch=2347`、`style_mismatch=2043`、`structure_mismatch=1`，runtime 仍接受。该现象不需要在 runtime 读取 Gold 才能防止：raw workbook、公开任务文本、公开目标范围和模型声明的 write set 已足以建立 preservation 约束。Gold diff 只用于离线证明当前门失效。

**建议**

1. 对已有 workbook 的编辑建立 raw-output artifact diff，至少覆盖值、公式、样式、sheet 集合与顺序、merged ranges、row/column dimensions、defined names、tables。
2. 局部任务以公开 target range、公开 task contract 和经验证的 write set 形成允许变更集合；集合外发生实质变化时硬拒绝并进入模型修复。
3. 全局重排、整表格式化、新建汇总 sheet 等结构任务由公开 operation IR 生成对应 mutation budget，不能用 Gold 推导预算。
4. 无法确定已有 workbook 的目标区域时应 fail closed 或请求模型补证据，不能默认 advisory pass。
5. 公式 cache、calc metadata、文档时间戳等非语义噪声单独归一化，避免误拒绝。
6. acceptance 和 candidate selector 必须同时读取顶层 `valid`、顶层 blockers 和子检查结果。
7. 增加 runtime integration tests：目标缺失、目标未改、非目标 value/formula/style/structure 被改、合法全局结构编辑、仅新建 sheet 且旧内容保持。

**误报说明**

- `script_output_guard.py:50-103` 已阻止保存由 `data_only=True` 打开的 workbook handle，能防止一种常见的全表公式破坏。
- `workbook_evidence.py:187-274` 已保护“只新建 sheet”任务中的旧 sheet 内容。
- 这两项都是有效通用控制，但不能替代常规 raw-output preservation gate。

### A-02 Expected/example/template sheet 形成运行态答案通道

**证据位置**

- `processing_sdk_cc/internal/bench/run_benchmark_smoke.py:148-150`：标准 adapter 将任务 `raw` 目录中的所有文件作为输入，没有 workbook sheet-role 清洗。
- `processing_sdk_cc/internal/runtime/standalone_runner.py:139-160`：runtime 原样复制所有 input artifacts 到 Agent workspace。
- `processing_sdk_cc/internal/runtime/experience_replay.py:1725`：要求模型检查 Expected/example/template sheet。
- `processing_sdk_cc/internal/runtime/experience_replay.py:1771-1775`：preflight 明确要求检查这些 sheet 的目标 shape **和 values**。
- `processing_sdk_cc/memory/lessons/core_table_lessons.yaml:656-671`：lesson 再次鼓励检查 Expected/example/template sheet。
- `processing_sdk_cc/internal/runtime/tools.py:255-280`：`inspect_sheet` 返回 sheet 前 20 行、30 列的实际 values。

本地离线扫描 400 个公开 workbook 时发现 2 个含字面名 `Expected` 的 sheet，另有 1 个含 `Sample Data` sheet。是否每个特殊 sheet 都是答案需要逐包确认，但当前 runtime 没有角色隔离，已足以构成高风险答案通道。

**建议**

1. adapter/staging 层为 workbook sheet 建立 `input/source/template-shape/answer-like/target` 角色。
2. 对 answer-like sheet 禁止向 runtime 暴露值；如确需模板，只提供结构、样式签名、公式形状和空白目标边界。
3. 删除 prompt 中“检查 Expected sheet values”的要求，并在 `inspect_sheet` 增加 sheet-role policy。
4. 当目标 sheet 本身名为 Expected 时，不能简单删除整张 sheet；应保留公开初始状态和目标边界，同时遮蔽已填充的答案式区域。
5. 用 adapter-level 测试证明 Gold/Expected/answer/template values 不会进入 prompt、tool result、repair context 或 runtime trace。

**误报说明**

- `processing_sdk_cc/internal/finalizers/workbook/parts/workbook_001_importfrom.py:1007-1012` 已明确禁用 Expected/template value copy。
- `processing_sdk_cc/internal/finalizers/workbook/parts/workbook_007_write_rectangular_values.py:22-67` 的两个 copy helper 当前只返回 disabled report。
- 因此本项泄漏来自 raw workbook、prompt 和 inspection tool，不是现有 finalizer 直接复制。

### A-03 Word-pair 专用 validator 固化了完整任务解法

**证据位置**

- `processing_sdk_cc/internal/runtime/workbook_word_pair_evidence.py:14-30`：模块声明为 S-to-vowel word-pair 专用检查。
- `processing_sdk_cc/internal/runtime/workbook_word_pair_evidence.py:95-168`：从公开输入推导完整 expected pair set、方向、排序和 header 约束，并以 blocker 拒绝输出。
- `processing_sdk_cc/internal/runtime/workbook_word_pair_evidence.py:172-181`：通过固定任务措辞启用。
- `processing_sdk_cc/internal/runtime/workbook_word_pair_evidence.py:201-252`：实现该题型的 expected-pair 求解器。
- `processing_sdk_cc/internal/runtime/workbook_evidence.py:122-131`：检查被无条件接入 workbook evidence 路径。
- `processing_sdk_cc/internal/runtime/experience_replay.py:1466,1756-1759,1793-1794`：feature、lesson 和 checklist 都针对同一题型。
- `processing_sdk_cc/memory/lessons/core_table_lessons.yaml:690-705`：lesson bank 再次保存专用解法。

该模块只用公开输入，不属于 hidden-Gold 泄漏；但它把一个窄任务的完整算法写进 runtime，效果等价于公开输入 oracle，不是可迁移的表格能力。

**建议**

删除专用模块和专用 lesson，改为由通用 task IR 表达：`source range`、`pairwise predicate`、`character-position transform`、`orientation`、`dedup`、`sort contract`。validator 只解释 IR 中的公开约束，不认识字母 S、vowel 或 word-pair 题名。

### A-04 Active hygiene 中仍有具体任务语义 mutation

**1. Interval blank upper-bound patch**

- `processing_sdk_cc/internal/hygiene/code/parts/code_002_patch_categorical_unknown_fillna.py:1498-1518`：仅凭宽泛的 range/between/start/end 文本和代码形状触发。
- `processing_sdk_cc/internal/hygiene/code/parts/code_003_patch_workbook_interval_lookup_blank_upper_bound.py:1-37`：将 blank upper bound 直接改成正无穷。
- 同文件 `:39-103`：进一步假设 key/start 位于 B/C 列，并用下一 start 减 1 生成上界。
- `processing_sdk_cc/internal/hygiene/code/parts/code_001_importfrom.py:345-351` 与 `code_007_patch_column_position_swap_reorders_columns_only.py:1672`：该 patch 当前会进入 review 和自动改写路径。

触发器没有验证 raw workbook 的 interval 结构，也没有证明 blank 表示 open-ended。该规则可能把合法 blank/unknown 语义改成无限区间。

**2. Exact-column aggregate patch**

- `processing_sdk_cc/internal/hygiene/code/parts/code_005_detect_nonunique_duplicate_payload_merge.py:841`：只接受目标列字面值 `group_count`。
- 同文件 `:872-930`：依赖任务文本和代码中的 `group_count` 判断 grain。
- `processing_sdk_cc/internal/hygiene/code/parts/code_007_patch_column_position_swap_reorders_columns_only.py:1749-1752`：默认 memory profile 下启用三项 count detector。
- `processing_sdk_cc/internal/hygiene/code/parts/code_002_patch_categorical_unknown_fillna.py:993-1104`：patch 会重写 groupby 结果、去重、列序和 payload 保留方式。

该能力应由 aggregate IR 的 `group keys`、`aggregate output role`、`grain after`、`downstream required columns` 驱动，不能由列名 `group_count` 驱动。

**3. Exact domain field sort patch**

- `processing_sdk_cc/internal/hygiene/code/parts/code_005_detect_nonunique_duplicate_payload_merge.py:156-180`：只识别 `violation_severity` 和 `_severity_rank`。
- `processing_sdk_cc/internal/hygiene/code/parts/code_007_patch_column_position_swap_reorders_columns_only.py:1739`：当前主动调用 detector。
- `processing_sdk_cc/internal/hygiene/code/parts/code_001_importfrom.py:921-927`：命中后直接改写 sort direction。

通用版本应从 task IR 的“命名列 + 自定义 rank mapping + sort direction”解析，不应认识具体领域字段。

**死代码残留**

- `code_002_patch_categorical_unknown_fillna.py:939-986` 含 `price_category/avg_price/type1` 专用 patch。
- 同文件 `:1387-1422` 含 `Year.Built/neighborhood_priority` 专用排序 patch。
- `code_003_patch_workbook_interval_lookup_blank_upper_bound.py:1191-1458` 与 `code_004_pivot_hair_reference_whitelist_vars.py:1-389` 含 latitude/longitude、school、hair 等具体领域规则。

当前 `review_generated_script` 没有调用对应 detector，因此这些残留不是当前生效分支。建议删除，避免后续误接回 runtime。

### A-05 Legacy semantic finalizer 仍在生产 runtime 可达

**证据位置**

- `processing_sdk_cc/internal/config.py:226-228`：默认模式为 `contract_only`。
- `processing_sdk_cc/internal/runtime/standalone_runner.py:1293-1303`：`legacy`、`semantic`、`semantic_repair` 等别名仍映射到 `legacy_semantic`。
- `processing_sdk_cc/internal/runtime/standalone_runner.py:1320-1366`：启用后会执行 CSV/workbook semantic mutating finalizer。
- `processing_sdk_cc/internal/bench/run_benchmark_smoke.py:773-779`：`fresh_online` 已禁止 legacy，属于有效保护。
- `processing_sdk_cc/internal/finalizers/workbook/parts/workbook_001_importfrom.py:23-115`：dispatcher 汇集大量任务措辞 matcher；全 workbook finalizer 目录共检出 89 个 `_mentions_*` 和 115 个 `_apply_*` 定义。
- `processing_sdk_cc/internal/finalizers/workbook/parts/workbook_001_importfrom.py:641-726`：包含 risk matrix、lighting、truck、固定 `0-15`、固定 `chassis` 等任务形状 mutation。
- `processing_sdk_cc/internal/finalizers/csv/parts/csv_001_importfrom.py:130-152` 与 `csv_002_undo_future_composite_family.py:287-429`：包含 brewery/style、venue aggregation、movie order 等具体 schema/domain 修复。

**结论与建议**

默认 clean run 不会触发这些代码，因此不认定为当前默认 runtime 泄漏。它们仍可由通用 runtime 环境变量启用，容易被误用于效果声明。建议迁到 `internal/bench/historical_reproduction`，生产 `run_processing_task` 对 legacy mode 直接报错；历史复现实验单独入口、单独 summary schema。

### A-06 Offline scorer 合法隔离，但结果选择口径会污染 one-shot 声明

**合法边界**

- `processing_sdk_cc/internal/bench/run_benchmark_smoke.py:347-360`：runtime 先完整结束。
- 同文件 `:363-397`：离线评分发生在 run 之后。
- 同文件 `:410-417`：明确记录 `visible_to_runtime=false`、`used_for_repair=false`。
- `processing_sdk_cc/internal/bench/external_offline_scorer.py:97-100,231-236`：SheetRM/Finch scorer 同样标记为 runtime 不可见。
- `processing_sdk_cc/internal/bench/spreadsheetbench_v2_adapter.py:163-210,272-316,358-368`：公开输入与 Gold/answer locator 分离，并递归拒绝 oracle keys。

**口径问题**

- `run_benchmark_smoke.py:196-212`：收集每个 runtime attempt 的 artifact，包括 runtime 未接受的 artifact。
- 同文件 `:398-417`：按 offline score 选择最佳 attempt 作为主 benchmark report。
- 同文件 `:836-842,915-938`：当 `task_retries>0` 时，用 offline success 决定整题重跑，并按 offline score 保留最佳 row。
- parser 默认 `task_retries=0`（`:695-699`），最新 parallel cycle 也固定传 `--task-retries 0`，再用 infrastructure-only round-robin retry；这部分是正确修正。

**建议**

保留 offline scorer，但必须同时输出并明确命名：

1. `first_attempt_one_shot`：第一次在线生成的结果。
2. `public_repair_best`：同一次 runtime 内公开 validator 驱动的修复结果。
3. `offline_attempt_union`：只用于分析，不能称为 one-shot。
4. `whole_task_retry_union`：只用于稳定性或上界分析。
5. provider/timeout 等基础设施失败可补跑；Gold/offline failure 不应触发 clean accuracy 的整题重跑。

本项是 benchmark claim integrity 问题，不是 runtime Gold 泄漏。

### A-07 Runtime memory 仍带 benchmark provenance 和具体样本词

**证据位置**

- `processing_sdk_cc/internal/runtime/hygiene_memory.py:23-122`：11 条默认启用规则的 `source` 带具体历史任务编号。
- 同文件 `:86-93`：aggregate alias lesson 使用 `average_abv`、`abv_avg` 具体例子。
- `processing_sdk_cc/memory/lessons/core_table_lessons.yaml:220-242`：numbered family trigger 固定 `vehicle_size/interior_space`。
- `processing_sdk_cc/internal/runtime/prompts.py:151`：系统 prompt 重复 `vehicle_size1/2` 示例。
- `processing_sdk_cc/internal/runtime/semantic_risk.py:47-49`：注释写有具体失败任务编号。

任务编号当前只作为 provenance/注释，没有进入 matcher 或分支，因此不是 task-id runtime patch。仍建议将 source 改为通用 evidence family/hash，将列名示例改为 `metric_1/metric_2`、`source_stat` 等角色占位符，避免未来规则演化围绕单题过拟合。

### A-08 External lesson overlay 缺少内容完整性硬门

**证据位置**

- `processing_sdk_cc/internal/runtime/lesson_bank.py:486-510`：`lesson_from_dict` 直接接受 trigger、prompt、repair 和 hygiene 内容，没有拒绝 task ID、Gold/oracle/evaluator 术语或答案常量。
- 同文件 `:513-537`：`DF_PROCESSING_SDK_LESSON_BANK_PATH` 可加载任意外部 YAML。
- `processing_sdk_cc/internal/runtime/memory_promotion_policy.py:14-18`：未配置 policy 时返回空 policy；默认 mode 为 observe。
- 同文件 `:60-77`：只有配置为 enforce 时才会真正抑制未批准 memory。

当前环境中 lesson bank path 和 promotion policy path 均未配置，因此没有发现活跃外部 overlay 泄漏。建议所有 runtime lesson 在加载时做 forbidden-content AST/schema scan；生产环境强制 enforce，overlay 需要版本化 promotion manifest 和内容 hash。

### A-09 Runtime API 仍保留不必要的评测元数据入口

**证据位置**

- `processing_sdk_cc/internal/entry.py:17-20`：`ProcessingTask` 暴露 `score_rule` 和任意 `workbook_task_contract`。
- `processing_sdk_cc/internal/bench/run_benchmark_smoke.py:347-353`：标准 RIT/Spreadsheet adapter 仍把 meta 中的 `score_rule` 传给 runtime task。
- `processing_sdk_cc/internal/runtime/orchestrator.py:473-500`：`score_rule` 被显式忽略，当前不会进入 prompt；`workbook_task_contract` 则原样进入 payload。
- `processing_sdk_cc/internal/runtime/orchestrator.py:550-566`：`_prompt_safe_payload` 会压缩 manifest/profile/IR，但没有递归清洗 `workbook_task_contract` 的 oracle-like keys。

`score_rule` 当前是已验证误报，不构成实际泄漏。建议从 runtime task API 移除，benchmark 自己持有。`workbook_task_contract` 应使用 allowlist schema，并递归拒绝 gold/expected/answer/oracle/evaluator/task-id 等键。

### A-10 `preservation_gate.py` 名称会掩盖 artifact gate 缺失

- `processing_sdk_cc/internal/runtime/preservation_gate.py:43-64`：硬编码 RITBench 90/75 和 SpreadsheetBench 400/356 checkpoint 阈值。
- 同文件 `:78-162`：只评估 benchmark summary，不读取或保护 workbook artifact。
- 主线引用来自 public wrapper、测试和 benchmark/checkpoint 工具，没有接入 `run_processing_task` 的 workbook acceptance。

这些数据集名和阈值没有改写任务输出，不属于作弊补丁。建议迁到 `internal/bench/benchmark_checkpoint_gate.py`，给真正的 raw-output workbook gate 留出清晰命名。

## 4. 已验证为正常或误报的区域

### 4.1 Task ID 与 workspace 路径

- 全量搜索未发现 `T###`/`S###` 参与 runtime 条件分支。
- 命中的任务编号只出现在 `hygiene_memory.py` provenance 和 `semantic_risk.py` 注释。
- `orchestrator.py:1064-1079` 将 workspace manifest 压缩为 `local_name/suffix/hash prefix`，不会把源目录中的任务编号送进 prompt。
- `tools.py:13-36` 将所有路径限制在当前 workspace root；默认工具集禁止 Bash、Edit、Write 和 Web。

### 4.2 Tabular IR、public profile 与 optimizer

- `public_profile.py`、`workbook_public_profile.py`、`tabular_ir.py`、`query_optimizer.py`、`tabular_optimizer.py`、`incremental_execution.py` 未发现数据集专名、任务编号或 hidden score 参与规划。
- `tabular_optimizer.py:90-148` 依据公开 task binding、列名相似度、key likelihood、value overlap 和 cardinality risk 选 join key。
- `tabular_optimizer.py:151-202,620-670` 依据公开 profile 估算 many-to-many 风险、join validate 和物化预算。
- `tabular_optimizer.py:1047-1064` 明确要求 public data only，禁止 cost 覆盖语义，dedup/pre-aggregation 需要公开证据。
- `workbook_public_profile.py:511-623` 只读取公开 workbook 和公开任务文本，candidate target 是 hypothesis；该实现属于通用数据画像能力。

固定阈值如 key likelihood 0.72、overlap 0.7、内存/行数风险阈值属于通用 planner heuristic，不是 benchmark answer patch。后续可用跨数据集 calibration 调整，但不能按数据集或任务编号切换。

### 4.3 SpreadsheetBench v2 adapter 与 offline scorer

- v2 adapter 只 stage 单个 public input、公开 instruction 和经过 allowlist 的 manifest。
- Gold workbook、answer locator、criteria 和 evaluator 只存在于 `OfflineEvaluationSpec`。
- offline scorer 的结果未送入 runtime repair。该部分符合离线评分边界。

### 4.4 Public finalizer 与 replay

- 默认 `public_finalizer_mode=contract_only`，fresh-online 明确禁止 legacy semantic mutation。
- Expected/template 直接 value-copy helper 已禁用。
- script replay 使用公开 task text 和完整公开输入 hash 的 fingerprint；fresh-online 禁止 replay。它不是 hidden-Gold 泄漏，但 replay 成绩必须单独报告，不能视为一次在线生成能力。

## 5. 优先整改顺序

1. **先封 A-02。** 删除 Expected/template values 的 prompt 指令，给 workbook sheet 加 runtime role 与工具访问控制。
2. **完成 A-01。** 将模型 write set/mutation budget 变成 raw-output deterministic preservation gate，并把顶层 evidence blockers 接入 acceptance。
3. **删除或 IR 化 A-03/A-04。** validator 和 hygiene 只解释通用 operation contract，不认识具体字母、领域列名或固定列位置。
4. **隔离 A-05。** legacy finalizer 移到历史复现实验入口，生产 runtime 不可启用。
5. **修正 A-06 口径。** one-shot、public repair、offline union、whole-task retry 分开统计。
6. **收紧 A-07/A-08/A-09。** 清理 benchmark provenance，lesson enforce-by-default，runtime task contract 使用 allowlist。

## 6. 验证要求

整改后至少执行以下离线与在线验证：

- 离线 unit/integration：workbook 非目标区 value/formula/style/structure mutation 全部可拒绝；合法局部和全局编辑不误拒。
- 安全 canary：在 answer-like sheet 中放置唯一 canary，证明 prompt、tool、trace、repair context 和输出脚本都无法看到该值。
- 通用性对照：任务/列名重命名、同构 schema、不同领域数据、不同 sheet 名和不同目标位置下保持效果。
- benchmark 统计：首轮 one-shot 为主指标；公开 validator repair、offline attempt union、基础设施补跑分别列示。
- clean run metadata：`fresh_online`、script replay off、`contract_only`；禁止 `legacy_semantic`。

本轮离线测试命令：

```powershell
python -m pytest tests/test_workbook_evidence.py tests/test_workbook_new_sheet_preservation.py tests/test_spreadsheetbench_v2_adapter.py tests/test_spreadsheetbench_v2_offline.py -q
```

结果：`39 passed`。这些测试证明现有局部检查与 v2 adapter 隔离按当前设计工作；它们尚未覆盖 A-01 所述的常规非目标区域 preservation acceptance。
