# 纠错工具按错误类型审计

## 范围与方法

本次只做代码审计、历史记录统计和本地合成数据的真实 SQL 反例，不改变生产工具权限、分类器、提示词、预算、论文或正式分数。没有付费模型调用。不是以“工具数多”为目标，而是检查：是否进入修复、分类是否适当、现有工具是否已有所需能力、证据能否支持下一步，以及停止条件是否合理。

离线审计用例：`packages/tableflow-bench/extraction/tests/test_repair_error_type_audit.py`，11 项全部通过。这里的通过指成功复现代码现状（包括不足），不是 11 项问题均已修复。原始响应和分类写入 `docs/evidence/repair_error_type_audit_20261029.xml` 的 audit 属性。

## 1. 首先核对真实失败是否进入过纠错

直接读取冻结的 52/60 运行 `runs/extraction_goal52_20261019/relational_grain60/records.jsonl`：60 条记录、52 个正确，剩余 8 个错误的 `hybrid_metrics.escalated` 全部为 false。三条实际升级修复的记录均获得官方正确评分，分别为 museum l2、flight company l3、gymnast l2，其中 museum 的缺失值评分局限仍保留，不能将通过等同于语义证明。

因此，不能将这 8 个未通过直接归因于“纠错 agent 工具太少”。即使增加工具，只要这些结果仍被快路接受，也不会自动得到纠错机会。已有分析将 4 个 mountain-photo 变体列为问题/参考答案口径冲突；其余涉及字段、实体成员集合及来源关系。该诊断不更改官方分母、不把冲突记录删除，也不把隐藏映射输入求解器。

Spider 的 30 个已交付错误中有 20 个行集合/粒度不匹配、8 个数值/混合不匹配、2 个必需关系缺失。这是项目结果层的后验分类，不能直接当作 30 次 SDK 修复器工具不足，也不能与 HDRBench 的 8 个错误合并计算。

## 2. 必须修正的笼统判断

`repair_bindings` 内部会调用 `find_semantic_evidence`；`build_semantic_repair_plan` 也会调用它。因此“没有直接开放 find_semantic_evidence”不等于“模型从来拿不到跨表语义证据”。反例已确认绑定工具能发现另一张表的真实字段。

同样，`explain_empty_result` 会逐步测 FROM、JOIN 和 WHERE，输出关联证据；若零行首先出现在 JOIN，还会尝试关联候选。它不是只能返回“空集”两个字，不能无条件给所有空集再加一次关联诊断。

但复合工具自动检索词、截断和候选构造不等于模型可带新假设继续检索。后续是否需要直接检索入口，应看当前证据是否缺失或错误，而不是单凭工具名或数量决定。

## 3. 分类结论

| 类型 | 已确认的现有能力或问题 | 是否应增加可调用工具 |
| --- | --- | --- |
| 纯语法错误 | 已有 parser/AST 反馈；当前例子归为 ambiguous binding，并在 bindings 里先做语义搜索后才返回 parse error，浪费一次证据额度 | 不优先加表/关联工具。先改善语法路由和 parser 错误利用，允许基于已有错误改 SQL |
| 真实不存在/找错提供表的字段 | bindings 已能跨表检索、找字段提供者并生成候选 | 保留现有工具；只有无候选、多个互相冲突候选或原检索词不足时，考虑开放带参数的现有检索工具 |
| 匿名字段或业务含义不足 | 名称/取值检索不能恢复完全缺失的字段语义，尤其多个全 NULL 字段 | 只有存在调用方公开定义时才值得检索。没有定义时应保留不确定性或澄清，不增加“猜测工具” |
| JOIN 路径/行数放大 | verify_join_path 已测重合、join_rows、fan_out；反例中 support=high 且 fan_out=2，说明重合强并不证明粒度正确 | 条件开放现有指定关联测量比新增同类工具合理；先限制资源并明确粒度契约，不能见放大就自动去重 |
| 空集来自 JOIN | 现有 empty 工具已定位 join_1 且返回 join_evidence | 初次诊断通常无需再加工具。只有无法解释、没有候选或证据指向其他源时才切换工具 |
| 空集来自过滤值/错误来源 | 能定位 predicate_1，但不自动得知 completed 是否等于 paid；另一个反例中当前精简包没包含的来源可由现有 semantic plan 找到 | 必要时开放定向取值剖析或现有带参数检索/语义计划，不给所有空集全套工具，不自动放宽过滤条件 |
| 合法空集 | 修复提交路径将执行成功但 0 行的结果判为失败；反例的确没有 paid 数据 | 不是缺工具。需要单独设计“有证据接受合法空集”的结束政策，不能为了非空无限改 SQL |
| 类型错误 | repair_type_mismatch 主要构造 JOIN 类型/键修复；无 JOIN 的 WHERE CAST(code AS INTEGER) 遇到 unknown 时，工具生成 0 个候选 | 确有能力不匹配。区分关联类型与表达式/过滤转换，后者适合增加有界表达式/坏值剖析，而非再查关联 |
| 聚合/排序/粒度 | 真实缺 GROUP BY 的 Binder Error 被分到 syntax_or_binding；语义计划虽识别 sum，候选构造也不是通用多列 GROUP BY 修复器 | 先改分类、保留错误和分组输出契约；必要时增加只读粒度/聚合诊断。单纯改开另一个工具名并不足够 |
| 可执行但业务错误 | 原 52 分剩余 8 错均未升级；正则过转义也是执行不报错但变换不生效的例子 | 先设计有来源的异常触发，再给对应诊断。不能给所有成功结果统一增加一个模型审计 |
| HTTP/额度/进程问题 | 是基础设施事件，不是 SQL 逻辑失败 | 不交给 SQL 工具探索；有限恢复并保留费用和失败类别 |

“表达式剖析”和“聚合诊断”在本表是建议能力，不是已实现、已开放或已测出准确率增益的工具。

## 4. 默认前置诊断存在的控制问题

反例：无 JOIN 的 CAST 错误进入 type_mismatch。默认自动诊断调用 repair_type_mismatch，返回 success=true、generated_candidate_count=0。程序将 success 理解为已有足够证据，进一步将开放列表缩为仅 submit_repair；同时一次证据额度已用掉。

这里 success 表示“诊断函数执行完”，并不代表“已解释失败原因或足以生成正确修复”。因此更优先的修正是分开表达 diagnostic_completed、cause_supported、evidence_insufficient 等概念，基于证据决定是否终止调查。不要简单将一条预算加成十条，也不要把所有类别永久开放全部工具。

这不证明模型一定无法自行修好 CAST；它证明在这一类问题上，当前程序并未给模型继续取证的机会。自由 SQL 提交仍存在，工具调查不足与 SQL 表达能力受限不是同一回事。

## 5. 现有工具在开放前仍要检查开销

`find_semantic_evidence` 会加载数据帧，跨列搜索样本并统计 distinct；不是一个只查元数据的零成本接口。`verify_join_path` 的重合检查只取部分值，但 fan_out 部分会进行实际 DataFrame merge，重复键多时可能产生很大中间表。

所以开放这些现成工具之前，应限定来源、采样量、返回规模、执行时间和证据调用总量。关联行数可以考虑通过键频数计算，避免物化笛卡尔式膨胀；这是后续实现建议，不是本次已完成修复。SQL 执行的现有预算不自动覆盖所有 pandas 探测操作。

## 6. 建议的实施顺序

1. 修复分类和诊断完成语义：聚合 Binder 错误、关联外 CAST 错误、无证据却收缩到仅提交的情况。这些是已复现的控制/能力错配，不先增加所有任务的模型请求。
2. 按证据条件切换到已有工具：空集指向来源问题、字段候选互相冲突或精简上下文漏源时，再开放特定现有检索或关联测量。附带明确的资源界限。
3. 只补确实缺失的观测：过滤值域/坏值与表达式活动率、输出粒度/聚合结构。不增加任意 shell 或不受限数据扫描工具，不自动改变业务要求。
4. 单独研究已执行成功的业务错结果如何可靠触发检查。优先使用公开约束和局部观测，禁止拿隐藏答案或固定任务编号作为触发条件。
5. 用每类少量对照分别判断收益、退化、调用和耗时，不能用“多开放了工具”当成正确率提高的证据。现有 52/60 及 20/62 记录保持原样。

本次不提前改动论文以声称已有自适应探索扩展。若上述设计获采用，先实现与测试，再以实际运行配置更新方法和结果。

## 证据索引

- `src/tableflow/extraction/tools/repair_tools.py:339`：错误分类。
- `src/tableflow/extraction/tools/repair_tools.py:487`：开放工具映射。
- `src/tableflow/extraction/tools/repair_tools.py:1295`：绑定工具内部跨源检索。
- `src/tableflow/extraction/tools/repair_tools.py:1905`：语义计划及候选构造入口。
- `src/tableflow/extraction/tools/repair_tools.py:1935`：指定 JOIN 测量。
- `src/tableflow/extraction/tools/repair_tools.py:2402`：类型工具侧重关联修复。
- `src/tableflow/extraction/tools/repair_tools.py:2674`：分阶段空集诊断。
- `src/tableflow/extraction/tools/repair_tools.py:2908`：提交接受条件。
- `src/tableflow/extraction/agents/repair_agent.py`：自动前置诊断与工具收缩。
- `docs/evidence/repair_error_type_audit_20261029.xml`：11 项真实离线反例回执。
- `runs/extraction_goal52_20261019/relational_grain60/records.jsonl`：60 条闭合运行记录。
- `docs/extraction_goal52_results_20261020.md`：52 分开发集局限。
- `docs/extraction_ordering_failure_profile_20261028.md`：Spider 后验差异及正则观测。
