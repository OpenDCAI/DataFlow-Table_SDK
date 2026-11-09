# Extraction 本地冻结与验收

审阅日期：2026-11-09。此文档是当前推荐导航；旧日期报告仍是历史证据，不能按其中的旧进度启动任务。本次经用户批准提交独立审阅分支，不自动合并、不启动付费评测。

## 1. 冻结的是什么

冻结当前工作区的代码内容，而不是声称整个工作区已经提交。`FREEZE_MANIFEST.json` 记录基准 commit、每个文件的 SHA256、大小和分类。外部数据、GT、凭据、虚拟环境、原始轨迹和旧源码快照不进入包。已有结果报告不改写；模型成绩见 `extraction_latest_3models_2bench_3runs_20261108.md`。

上传整理后的导出器还保留已提交的脱敏结果 JSON/Markdown 和报告测试夹具，避免加入结果测试后缺失必要依赖；这不包括原始 JSONL 轨迹。v4 的 646 文件验收仍专指此前固定代码包，新导出包应使用新名称并重新验收。

这不是重新选择“最高分算法”。沿用 `examples/extraction_stable_profile.py` 的显式稳定配置；SDK 默认值、正式实验配置和研究开关不是一回事。尤其不能把 `repair_mode=evidence_v2` 与 `repair_policy_mode=legacy` 混为一谈：前者选有工具的修复运行时，后者选保守的修复策略。

## 2. 产品结构与职责

| 层 | 源码 | 职责及边界 |
|---|---|---|
| 公共入口 | `src/tableflow/extraction/extraction_entry.py`、`config.py` | 参数解析、数据源和问题交接、选择 hybrid/claude；不加载 benchmark GT |
| 条件控制器 | `agents/hybrid_sql_agent.py` | 快速尝试、接受判定、失败时进入修复；不是始终运行的多 agent 辩论 |
| 快速 SQL 路线 | `agents/openai_sql_agent.py` | 紧凑上下文、结构化回复、校验与执行；候选扩展为独立实验开关 |
| 修复运行时 | `agents/repair_agent.py`、`tools/repair_tools.py` | 根据执行证据分类、局部修复或 SDK 工具循环；受证据/提交预算约束 |
| 单 agent/图像路线 | `agents/sql_agent.py`、`tools/vision.py` | Claude SDK 工具会话、图像描述/表格提取；不能用结构化 SQL 实验宣称图像准确率 |
| SQL 与数据执行 | `core/native_engine.py`、`schema.py`、`tooling.py`、`validation.py` | 数据加载、schema、只读 AST 检查、本地执行及预览；安全检查不证明业务语义正确 |
| 上下文与证据 | `core/planning.py`、`retrieval.py`、`context_retrieval.py`、`logical_inputs.py`、`input_catalog.py` | 问题相关的 schema、文档与依赖；只使用公开输入 |
| 结果与语义检查 | `core/result_checks.py`、`semantic_guard.py`、`output_contract.py`、`repair_policy.py` | 检查可观测的形状/粒度/约束风险；无法保证发现所有“能执行但答错”的 SQL |
| 可选局部规则 | `core/column_alignment.py`、`role_bridge.py`、`result_grain.py`、`property_binding.py` | 数据证据支持的列标签、关系角色、粒度和描述绑定；启发式，不是 ground truth |
| 公共模型传输 | `src/tableflow/core/` | 配置、协议与 usage 等共享能力；模型兼容不通过复制三套取数算法实现 |

```text
问题 + 数据源 + 公开文档
  -> ExtractionEntry -> HybridSQLAgent
       -> 快速模型生成 -> 只读检查 -> 本地执行 -> 可观测结果检查
            -> 接受：保存表格/查询/执行证据
            -> 拒绝：分类失败 -> 可选局部修复
                          -> 有预算时 SDK 模型/工具/观察/再提交循环
                          -> 接受结果或明确失败
图像输入 -> SDK 图像工具路线，而不是无条件先 OCR 再走相同 SQL 路线
```

工具并非对所有失败全部开放。`_allowed_evidence_tools()` 将绑定、空结果、连接、类型、聚合等错误映射到相应诊断工具和提交工具；保守策略还可先计算证据并缩减剩余工具。`adaptive_evidence` 是另一个可选策略，不应归入稳定配置的实测收益。

## 3. 评测适配矩阵

| 模块 | 产品调用路径 | 输入/工具 | 评分与不可混淆的地方 |
|---|---|---|---|
| HDRBench | `tableflow_bench.extraction.hdrbench` -> 产品入口/agent | 本地表格、l0–l3 问题 | 开发集表格比较；离线 smoke 不是模型准确率 |
| BIRD-SQL | `extraction/bird_sql/` 与 `experiments/bird_sql/` | SQLite + 公开问题/证据 | 非交互 SQL 结果比较；不能报成 BIRD-Interact P1/P2 |
| BIRD-Interact | `bird_interact/adapters.py`、`runner.py` -> `InteractiveSQLAgent` | 官方数据库、SQL 执行、ask_user、提交、模拟用户 | 官方 P1/P2/reward/bird-coins；不是相同的 Entry 修复路径 |
| Spider2-DBT 模块实验 | `spider2_dbt/module_adapter.py` -> `ExtractionEntry` | DBT 项目、公开文档、逻辑依赖、写回与物化 | 官方 DuckDB matcher；公开已有表复用与模型 SQL 分开记录 |
| Spider2-DBT 项目 agent/CLI | `spider2_dbt/runner.py` | Our 项目动作或外部 CLI 工作区工具 | 与模块实验不是同一 agent；普通 CLI 的默认参数不等于正式冻结 profile |
| Spider2-Lite | `extraction/spider2/` | SQLite/BigQuery/Snowflake | 独立旧适配器，不是本次 67 题 DBT 实验 |

三方桥接仅负责协议/工具表达：`claude_messages_bridge.py` 转换 Messages，`codex_responses_bridge.py` 转换 Responses；`native_mcp.py` 提供官方工具；`step_budget.py` 负责实际调用预算，`usage_ledger.py`/forwarder 负责尝试和用量。修正工具声明属于运行配置变化，不能隐藏成完全相同测量。

正式实验的 20 次求解调用、0 grace、1800s 卡死保护和 Spider 8GiB 进程树保护属于评测契约，不是产品默认，也不是 benchmark 论文强制规定。模拟用户请求另行计数、记账。并行只允许隔离项目/数据库/端口；不能直接把 BIRD 提到与 API 并发上限相同的数量。

## 4. 干净环境与安全入口

推荐 Python 3.12，现存开发锁文件用于重建已测环境；Windows 是正式调度验证平台，不能宣称 Linux 的进程树保护已验证。先解压到空目录并在该目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-extraction-dev.lock
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m tableflow_bench.extraction doctor
.\.venv\Scripts\python.exe -m tableflow_bench.extraction guide
.\.venv\Scripts\python.exe -m pytest packages/tableflow-bench/extraction/tests -q
```

安装依赖需要网络；doctor、guide 和这里的离线测试不请求模型。doctor 只检查 Python 与安装元数据，不冒充数据库/网关预检。环境锁不是跨平台通用安装保证。

轻量数据预检（无模型调用，需要自行提供 HDRBench 数据）：

```powershell
python -m tableflow_bench.extraction.hdrbench --preflight-only --bench-root <HDRBench目录> --limit 3 --levels l0,l1,l2,l3 --results-root runs --run-name smoke01
```

Spider 资源预检（不传 `--backend`，不发模型请求；DBT 可在单独环境安装 `dbt-duckdb`）：

```powershell
python -m tableflow_bench.extraction.spider2_dbt.cli --root <spider2-dbt目录> --dbt-executable <dbt路径> --output runs/spider-preflight01.json
```

该命令只检查资源，不能保证每题 gold 数据完整、也不能代替正式模块 adapter。`--backend our` 会走项目 agent 路线，不应把它误当新版模块实验。

BIRD 的 `preflight` 默认包含模拟用户探针，**可能付费**，不是本地 doctor。真实运行前须先恢复上游数据、官方 scorer/模拟器源码、PostgreSQL 和隔离服务，明确模型与凭据，再审阅 CLI `--help` 和正式 manifest。绝不自动替用户下载受控数据、调用模型或接续旧任务。

生产接入用稳定构造器，凭据通过调用参数/环境提供。快速路线需要 Chat-Completions 兼容端点；SDK 修复路线需要 Messages 兼容端点或经过验证的桥接。只填快速端点并不意味着修复已经配置成功。不要把密钥写进示例、命令行、Git 或冻结包。

## 5. 冗余与兼容性处理

- 本次仅删除 `pyproject.toml` 中重复的 duckdb 依赖，不改产品求解参数，不改历史评分。
- 修复续跑控制器的一处报错文案/测试契约不一致，以及研究补丁暂存器在父 Git 仓库下解压时跳过补丁的问题；这些不是求解算法修改。
- 冻结导出跟踪动态字符串导入和必要补丁；解压后的清单读取不借用父目录 Git 状态，避免原工作区掩盖缺失文件。
- 源码保留一份；不复制到新的产品目录，不增加每模型分支。正式 profile 的示例仍是唯一显式构造器。
- `experiments/` 中只打包当前调度入口的保守依赖闭包及测试引用；它们标记为研究支持，不是公开一键运行承诺。动态加载依赖仍需真实环境验证。
- 日期化恢复/诊断脚本不作为默认入口；历史审计材料不直接删除。保留旧路径是为了避免破坏证据，不代表建议新用户全部使用。
- 当前正式调度器仍依赖站点特有的余额接口、部分旧 run 路径以及本机服务布局。这是尚未完成的公开化工作，**冻结包是候选审阅版，不是已认证的完整大规模一键复现发行版**。不能为了“开箱即用”暗改原运行行为。

## 6. 最后验收方式

```powershell
python scripts/freeze_extraction.py inventory
python scripts/freeze_extraction.py freeze --archive runs/releases/extraction-review-20261109.zip
python scripts/freeze_extraction.py verify --archive runs/releases/extraction-review-20261109.zip
```

已有同名包会拒绝覆盖；重新整理要新建包名。manifest 校验文件集合、重复路径和内容哈希；导出拒绝明显 token/私钥，输出只含文件名，不回显敏感内容。扫描不是完整的秘密审计，发布前仍需人工审查和凭据轮换。

另有 `scripts/check_extraction_freeze.py --archive <冻结包> --output <全新目录>`，在空目录解压、离线构建并非 editable 安装两个 wheel，断言导入来自新安装位置，再验证三类 CLI 帮助和真实本地 SQL smoke。构建解释器须预装 pip/setuptools；可用 `--build-python <解释器>` 指定。此检查复用运行解释器已验证的第三方依赖，不冒充从互联网重新安装整套锁文件。

验收分三层，不把代码测试当作模型准确率：

| 层 | 验收内容 | 通过标准 |
|---|---|---|
| A 本地可交付 | 源码语法、冻结完整性、秘密特征扫描、离线回归、打包安装 | 输出测试数与失败项；压缩包解到空目录后安装/导入/帮助通过 |
| B 外部配套 | 三类数据与 scorer、CLI/DBT、BIRD 数据库与模拟器、隔离端口 | 逐项真实预检；缺失必须报未验证，不能补零 |
| C 小额在线 | 快速成功、可恢复 SQL 错误、格式失败、预算耗尽、记账闭合 | 另行明确启动；保存所有尝试，不用历史正确答案代替实测 |

本轮只执行 A，不执行付费 C；B 的公开数据分发和服务安装仍是外部前置条件。请先审核上述边界，再决定是否批准候选冻结及后续公开化。
