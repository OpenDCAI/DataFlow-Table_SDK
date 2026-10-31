# Extraction 版本与论文描述核对

> 本文保留为补丁前核对快照。同日已补齐接口透传、图片导出和发布状态，补丁后状态与验证见 `extraction_stage_handoff_patch_20261029.md`；不将旧限制误认为仍未修复，也不追溯改变历史评测成绩。

核对日期：2026-10-29。范围是本地开发仓库、实际 SDK 与 stage adapter、冻结评测快照、远程分支指针和当前 Data Extraction section；不推断未检查的最新主分支能力。本次没有付费模型调用，没有修改生产代码、评测快照、运行限制或正式成绩，也没有提交或推送代码。

## 1. “最优版本”必须按实验层级回答

| 层级 | 已验证配置或结果 | 远程状态和适用边界 |
| --- | --- | --- |
| 轻量独立取数模块 | 52/60，HDRBench 固定开发集；Mean 14.76 s，63 次请求 | 已推送 `dev/extraction52-review-20261021`，提交 `1dcc2029305515aece2f5c1be233cb9df6f8bd82`；这是显式启用的配置，不是默认构造参数，不是保留集泛化结果 |
| Spider 项目级模块辅助方案 | 20/62（32.3%），53 个有效结果、50 个有效交付；包含 8 个提供数据复用或关系补全成功 | 后续本地工作未提交在上述分支；不能将项目级成功率称为单次 SDK SQL 准确率，也不能将 20 个全部称为 SQL 推理成功 |
| BIRD 新旧交互代理比较 | 固定 300 题每版，共 600 个版本-任务，未闭合 | 不能定为完整 BIRD 最优版本或用局部结果取代旧正式结果 |

已通过 `git ls-remote --heads origin` 实时核对远程分支指针，与本地 HEAD 一致。对已发布证据中的 39 个 Python 文件逐项检查：远程对应 HEAD 内容与评测冻结快照的 LF 归一化哈希全部一致，冻结快照原始字节哈希全部一致。

但当前工作区已有其中 11 个文件发生内容变化，且还存在多个新增未跟踪模块。因此不能凭当前 HEAD 将整个工作区称为已发布或已冻结版本。52 分分支的存在也不代表已合入主分支。

建议将 52 分提交作为可追溯基线；后续能力需要单独冻结、归档及复核后再作为论文实现版本。尚无证据证明所有后续功能组合起来在准确率、时间和费用上全面优于该基线。

## 2. Section 逐项核对

| 文稿主张 | 实际实现 | 核对结论 |
| --- | --- | --- |
| 原问题、数据源、必需列作为输入 | `ExtractionEntry.extract` 与 `run_extraction_stage` | 一致；stage 按 question/task/query 优先级选择文本，不做模型转述 |
| 支持业务说明 | SDK 支持 `semantic_context`；当前 stage 未透传 | 仅 SDK 能力，不能描述为系统入口默认启用；已修正文稿 |
| CSV、SQLite、Parquet 通过 SQL 执行 | `native_engine`、`execute_sql_payload` | 一致；完整结果先物化为 DataFrame，不能描述为流式或外存执行 |
| 图片使用视觉路径 | `HybridSQLAgent._run_image_path` | 路径存在；未验证图片真实识别准确率，不推断任意混合图像/数据库任务都受支持；图片分支未透传 semantic_context |
| schema、样例、候选关系证据 | `CoreToolContext` 和 `OpenAISQLAgent` | 一致；样例有界，但完整 schema/调用方文档不等于统一总 token 硬上限；候选关系不等于真实外键 |
| 工具仅返回结果预览、保留完整结果 | `CoreToolContext.execute_sql` | 真实 12 行 fixture 验证：工具 preview 3 行、runtime 保留 12 行，导出 12 行；已将宽泛表述收紧为 SQL 工具响应 |
| 快速路径后按需修复 | `HybridSQLAgent.run` | 一致；默认 1 个 fast turn；可选 adaptive 模式为 2；存在先本地修复/候选再 SDK 的路径，不能描述为每次必调第二模型 |
| 执行错误、缺列、空集可触发修复 | `_rejection_reasons` | 一致；空集触发是启发式，修复后依旧可被拒绝，不能称为已证明空集错误 |
| 修复保留原问题及执行证据 | `_repair_context`、`ClaudeRepairAgent.run` | 一致；测试核对原问题、SQL、错误和业务说明透传到 evidence_v2 修复路径 |
| 修复有界 | repair 配置、工具计数及 SDK turn 限制 | 一致但非统一 20 次真实模型请求；SDK 修复 options 目前为 4 turns，默认 evidence calls 1、submissions 2；评测共享 20-call cap 属于外层 harness |
| 只读 SQL 检查 | `validate_candidate_sql` | 存在 AST 检查并拒绝非单条 Query、DDL/DML/INTO；这不等于完整安全沙箱或所有数据库副作用都被证明隔离 |
| 输出契约 | `validate_output_contract`、Entry 结束检查 | 本地新增可选 SDK 能力，52 分远程提交没有该模块；stage 未透传。检查在取数完成后，拒绝不自动调用修复；已明确写入 section |
| 契约检查不悄悄改行值 | `output_contract.py` | 一致；真实重复键 fixture 仍保留 12 行、单次生成、返回 violated；唯一键对 NULL 的处理需配合 not_null，不把未声明约束自动推断为要求 |
| 输出 query history、检查和运行指标 | OpenAI、hybrid、repair 结果汇总 | 结构化路径成立；不表示所有分支都含同样字段、所有失败调用都已知 token、或金额等于已对账账单 |
| 文件 artifact 交接 | `extraction_result_to_csv` 和 stage 发布条件 | 仅满足条件且序列化成功时成立；导出异常仅记录 warning，原 success 可仍为 true；已修正无条件发布表述 |
| 图片结构保真导出 | serializer 可写 structured_table 为 XLSX | 上层调用目前还要求 query_result_data；仅 structured_table 的返回可能无法到达 serializer，不承诺所有图片成功都已发布 |
| 为全局验证提供证据 | 本地返回表及检查；stage 提供文件路径 | 可以作为后续检查输入，不代表模块已经实现标准化 provenance 全量传播、Typed Artifact Bus 或 V1-V3；已收紧措辞 |

输出契约状态包括 passed、violated、unverified、not_applicable 和上游失败时的 not_evaluated。通过契约不证明业务口径正确；观察模式不会强制失败，enforce 会在 violated/unverified 时拒绝结果。检查代码不额外授权模型请求。

## 3. 尚不能消除的版本差距

1. 当前 section 描述的是经收紧后的本地 SDK 能力，不是对远程 52 分提交所有功能的等价描述；可选输出契约等能力需要新的可复现提交。
2. stage 只传模型名，fast 路径模型还可由独立配置或 fallback 解析。同模型比较必须显式配置两条路线，不能只凭 model_name 相同作推断。
3. 输出成功与文件发布成功未合并成明确统一状态；检查到导出异常时不能宣称已有可消费文件。
4. 传入业务说明、输出契约与图像产物的集成工作应独立变更和测试，不能为了匹配论文而静默改动正在评测的冻结版本。
5. 单实体并列与描述字段偏好等 52 分策略默认关闭；是带假设的可选策略，不是完整语义证明。不能把其开发集分数赋给默认入口。

## 4. 验证执行

新增 `packages/tableflow-bench/extraction/tests/test_paper_section_audit.py`，7 项离线检查通过：真实 SQL 执行与完整行保留、语义上下文到生成端、真实 CSV 导出、契约拒绝不自动重试、修复上下文、图片分流及导出失败语义。模型 I/O 均模拟且禁止 requests 网络访问，不把这组测试称为新准确率评测。

连同现有输出契约、快速修复、通用能力、执行预算及作用域检查，共 153 项通过。当前 `.tex` 已在原文件中修订，经本地 pdflatex 编译通过，生成 1 页；不依赖不存在的编辑器 compile 工具，也未打开替代文档。

重要补充：核对到 BIRD 队列的最后状态为 2026-10-28 11:23 HKT 的 stopped，142 条有效结果，9 条未评分，触发 three_consecutive_infrastructure_failures。因此上次确认“运行中”不代表它此后持续运行；此次审稿核对没有擅自重启付费任务，也不将该未闭合结果用作最优版本结论。

## 5. 关键源码定位

- `src/tableflow/extraction/extraction_entry.py:161`：SDK 输入、输出契约结束检查。
- `src/tableflow/extraction/agents/hybrid_sql_agent.py:30`：fast/repair 模型及选项构造。
- `src/tableflow/extraction/agents/hybrid_sql_agent.py:355`：图片独立路径。
- `src/tableflow/extraction/agents/hybrid_sql_agent.py:437`：拒绝条件。
- `src/tableflow/extraction/agents/repair_agent.py`：本地修复、SDK agent 及工具范围。
- `src/tableflow/extraction/tools/core_tools.py:2131`：SQL 检查、执行、预览与完整结果。
- `src/tableflow/extraction/core/output_contract.py:149`：完整结果契约验证。
- `src/tableflow/system/stages.py:169`：CSV/XLSX serializer。
- `src/tableflow/system/stages.py:317`：stage 实际输入及文件发布条件。
- `docs/evidence/extraction52_20261020.json`：52 分配置与 39 文件原始/归一化哈希。
- `docs/extraction_ordering_closed_results_20261027.md`：Spider 闭合结果与成功机制。
