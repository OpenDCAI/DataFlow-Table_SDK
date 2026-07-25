# 取数链路迭代说明（2026-07-25）

## 1. 本轮目标

本轮只改正式项目的取数链路，不修改 HDR-Bench 数据、输入构造或评分逻辑。工作目标来自当前“先稳定取数—处理—分析通用链路”的项目方向：

1. 保留已经验证有效的 Hybrid Direct + Repair v2。
2. 补齐图片数据源在默认 Hybrid pipeline 中的正式入口。
3. 建立少量、可解释、贴近产品使用方式的真实回归用例。
4. 同时观测质量、时延、模型 turns、token 和工具使用情况。
5. 为“执行成功但语义可能错误”的结果增加只读风险信号，不默认增加模型调用。

## 2. 当前正式取数 Pipeline

### 2.1 表格数据

```text
用户问题 + datasource + required columns
  -> ExtractionEntry
  -> HybridSQLAgent
  -> Direct fast path
     -> compact schema
     -> 快速模型生成 SQL
     -> 本地只读校验与执行
     -> 输出契约检查
  -> Direct 可接受：立即返回
  -> Direct 显式失败：Repair v2
     -> failure class
     -> RepairPacket
     -> 安全机械修复
     -> 类型专用 evidence 工具
     -> 本地候选生成/验证
     -> 必要时 Claude SDK Repair
     -> 成功候选立即返回
```

Direct 仍负责大部分任务的低时延首答；Repair 只为执行失败、空结果、缺失 required columns 等显式问题付费。Repair v2 不读取 gold、benchmark level 或 column mapping。

### 2.2 图片数据

```text
image datasource
  -> ExtractionEntry
  -> HybridSQLAgent image route
  -> ClaudeSQLAgent(image_extraction policy)
  -> describe_image / extract_image_table / image_metadata
  -> 确定性结构化结果
```

图片任务不会先进入不支持视觉输入的 Direct SQL path，也不会把失败图片交给 SQL Repair。图片 agent 只看到三个图片 MCP 工具，不暴露文件、Shell、Web、通用 schema 或 SQL 工具。

当前支持两类图片结果：

- 表格截图：`extract_image_table` 返回列、数据行和行数。
- 图表或业务图片：`describe_image` 将描述写入一行结构化结果；如果视觉后端判断为 `TABLE_IMAGE`，必须改用表格提取，不把占位文本当成功。

混合图片与表格 datasource 会选择 `multimodal_extraction` policy，同时提供必要的 schema、SQL 和图片工具。该能力已完成路由保护，但复杂跨模态 join 仍需要后续真实样本验证。

## 3. 本轮实现

### 3.1 图片路由

- Hybrid 在运行 Direct 前识别 image datasource。
- 纯图片任务不再要求配置 Direct fast model 的 API key/base。
- 图片工具被禁用时立即返回明确错误，不消耗 Direct 或 Repair 调用。
- image-only policy 不再自动附加 `execute_sql`。
- 图片描述与表格提取都能形成统一的 `query_result_data`，供后续处理链路消费。
- 结果记录 `selected_phase=image`、图片阶段时延、token 和工具历史。

### 3.2 产品回归用例

新增 5 个小型产品回归用例。这些用例不是 benchmark，也不参与 HDR-Bench 分数：

| 用例 | 场景 | 主要验证点 |
| --- | --- | --- |
| `clean_customer_revenue` | 两张干净业务表 | join、聚合、过滤与排序 |
| `dirty_ticket_binding` | 匿名物理列名 | 基于类型和值的 schema binding |
| `distractor_q2_region` | 相关表与干扰文件混放 | datasource 筛选与多表 join |
| `table_screenshot_extract` | KPI 表格截图 | OCR、表格结构和列名保持 |
| `chart_image_summary` | 月度销售图 | 图表描述转结构化取数结果 |

每个用例都记录：

- 用户背景与原始问题。
- 可继续追问的问题。
- datasource 和 required columns。
- 确定性质量检查。
- 单任务时延预算。
- 已知风险。

回归脚本会分别报告质量是否通过和时延是否通过，避免用“执行成功”替代取数正确性，也避免通过降低质量换速度。

### 3.3 非空语义风险审计

Hybrid 现在会对 Direct 成功结果记录轻量、确定性的风险信号：

- 模型 generation plan 置信度低。
- SQL 包含 join，但计划没有报告 join evidence。
- datasource 较多但没有选择表记录。
- 所有结果值为 null。
- required output column 全为 null。
- 问题明确要求聚合或排名，但 SQL 没有对应结构。
- 问题要求唯一结果，但输出存在重复行。

输出字段为：

```text
semantic_risk_level
semantic_risk_score
semantic_risk_signals
semantic_risk_gate_triggered
```

默认 `repair_high_risk_gate=false`，因此这些信号只用于报告和错误分析，不触发 Repair，不增加默认时延。若单独开启 gate，Repair 结果只有在可执行、满足输出契约且风险分数更低时才能替换 Direct；否则保留原 Direct 结果。

这不是语义正确性证明。它只能发现部分可解释的高风险形态，不能使用它替代真实答案核验。

## 4. 运行方式

准备并检查 5 个产品用例，不调用模型：

```powershell
python scripts/run_extraction_regression_cases.py --validate-only
```

运行默认 Hybrid 产品回归：

```powershell
python scripts/run_extraction_regression_cases.py --pipeline-mode hybrid
```

只运行指定用例：

```powershell
python scripts/run_extraction_regression_cases.py `
  --pipeline-mode hybrid `
  --case clean_customer_revenue `
  --case table_screenshot_extract
```

结果写入被 git 忽略的 `tableflow_runs/extraction_product_regression/`，包括：

- `summary.json`：完整任务结果、工具历史和指标。
- `report.md`：质量、时延、P50/P90、token、phase、风险和工具调用汇总。

## 5. 测试边界

自动测试覆盖：

- 纯图片和混合 datasource 的工具 policy。
- 图片任务绕过 Direct 和 Repair。
- 图片工具关闭时快速失败。
- 图片表格和图片描述的结构化结果。
- 5 个回归用例的资源完整性和检查规则。
- 质量与时延指标分离。
- phase、tool、token、P50/P90 和风险汇总。
- 高风险 gate 默认不触发 Repair。
- gate 开启后的 Repair 触发和 Direct 结果保底。
- 只有风险降低的 Repair 才能替换非空 Direct 结果。
- `high_semantic_risk` 进入独立 Repair failure class。

HDR-Bench harness 和评分文件未被修改。本轮新增的 bench runner 字段只负责记录风险信号，不改变 case 输入、执行或 exact-match 判定。

## 6. 当前判断

已经完成：

- Hybrid Direct + Repair v2 作为正式表格取数主路径。
- 图片 datasource 在 Hybrid 中的正式路由和最小工具 policy。
- 3–5 个真实产品用例及统一回归 runner。
- 质量、时延、token、turns、phase 和工具调用的统一结果载体。
- 非空语义风险的 observe-only 诊断。

仍需真实环境验证：

- 5 个产品用例在正式模型和视觉后端上的实际质量与时延。
- 表格截图 OCR 在复杂合并单元格、低清图片和中文表头上的稳定性。
- 混合图片与表格 datasource 的跨模态取数。
- high-risk gate 是否能在不降低成功率、不过度增加时延的前提下提升准确率。
- l3/full-view 的 datasource 选择和复杂 join 仍是最明显的能力缺口。

## 7. 后续优先级

1. 在正式配置下运行 5 个产品回归用例，先建立产品侧基线。
2. 根据失败记录区分 schema binding、datasource selection、SQL semantics、vision/OCR 和基础设施问题。
3. 只对高频且可泛化的失败增加系统能力，不做 case-specific hardcode。
4. high-risk gate 保持关闭，直到 paired experiment 同时满足准确率不降、成功率不降和平均时延增幅可控。
5. 产品回归稳定后，再扩充连续追问和跨模态用例；不把这组小用例包装成正式 benchmark。
