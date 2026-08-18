# Processing 模块 SpreadsheetBench 2 烟测报告

## 1. 评测设置

本轮三个系统统一使用 `openai/gpt-oss-120b`，通过本地 New API 入口运行。群文档指定模型为 Claude-sonnet-5；当前网关未提供该模型，因此本报告属于工程预评测。模型条件与正式要求有偏差，技术报告中的正式横向结论应在指定模型可用后复测。

评测对象为 Processing 单模块。本轮每套系统抽取 3 个非可视任务，覆盖 Debugging、Financial_Model、Template，结果用于验证评测链路和观察典型行为，不外推为全量性能。SpreadsheetBench 2 全集共 321 个任务：Debugging 100、Financial_Model 100、Template 97、Visualization 24。

运行时只向 Agent 提供原始工作簿、任务文本和目标输出路径。Gold 工作簿、answer_position、可视化 rubric、官方评分脚本和数据集任务编号均留在运行目录之外。本轮并发数为 3，网络、限流和 provider 超时配置为最多尝试 3 次；为控制烟测耗时，本次在第 1 轮结束后停止后续补跑。模型正常返回但答案错误时不重新采样。

## 2. 总体结果

| 系统 | 有效工作簿 | Agent 失败 | 基础设施失败 | Exact | 原内容保持 | 目标修改 | P50(s) | P95(s) | 可计费 tokens | 估算费用(USD) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| our | 1 | 1 | 1 | 0.00% (0/3) | 33.33% | 0.00% | 739.1 | 833.5 | 116551 | 0.1166 |
| claude_code | 1 | 0 | 2 | 0.00% (0/3) | 33.33% | 29.73% | 900.3 | 900.3 | N/A | N/A |
| codex | 1 | 1 | 1 | 0.00% (0/3) | 33.33% | 29.73% | 768.7 | 770.6 | 466862 | 0.4669 |

### 分类别准确率

| 系统 | Debugging | Financial Model | Template |
|---|---:|---:|---:|
| our | 0.00% (0/1) | 0.00% (0/1) | 0.00% (0/1) |
| claude_code | 0.00% (0/1) | 0.00% (0/1) | 0.00% (0/1) |
| codex | 0.00% (0/1) | 0.00% (0/1) | 0.00% (0/1) |

exact accuracy 只有在该任务的 regression cells 与 modification cells 全部通过时才记为 1。`runtime_accept` 不参与判分，生成的工作簿只要存在且可读取，就交给官方 Gold evaluator。

## 3. 错误分布

| 系统 | 缺少工作簿 | 修改目标错误 | 原内容回归 | 工作表缺失 | 其他 |
|---|---:|---:|---:|---:|---:|
| our | 2 | 1 | 0 | 0 | 0 |
| claude_code | 2 | 1 | 0 | 0 | 0 |
| codex | 2 | 1 | 0 | 0 | 0 |

### 逐任务结果

| 系统 | 任务 | 运行状态 | Exact | 原内容保持 | 目标修改 | 延迟(s) | 首个差异 |
|---|---|---|---:|---:|---:|---:|---|
| our | Debugging/01_09 | agent_failure | 0.00% | 0.00% | 0.00% | 739.1 | output file not exist |
| our | Financial_Model/02_01 | infra_failure | 0.00% | 0.00% | 0.00% | 710.7 | output file not exist |
| our | Template/01_02 | completed | 0.00% | 100.00% | 0.00% | 844.0 | Modification error at OID_Bond!C9: answer=413.669565112777, output=None |
| claude_code | Debugging/01_09 | completed | 0.00% | 100.00% | 89.18% | 900.3 | Modification error at Ex 1 - LBO!C11: answer=18.2034, output=14.20339495363908 |
| claude_code | Financial_Model/02_01 | infra_failure | 0.00% | 0.00% | 0.00% | 900.3 | output file not exist |
| claude_code | Template/01_02 | infra_failure | 0.00% | 0.00% | 0.00% | 900.3 | output file not exist |
| codex | Debugging/01_09 | completed | 0.00% | 100.00% | 89.18% | 768.7 | Modification error at Ex 1 - LBO!C11: answer=18.2034, output=14.20339495363908 |
| codex | Financial_Model/02_01 | infra_failure | 0.00% | 0.00% | 0.00% | 770.8 | output file not exist |
| codex | Template/01_02 | agent_failure | 0.00% | 0.00% | 0.00% | 448.3 | output file not exist |

错误分布按官方 evaluator 返回的首个错误归类，用于快速定位失败阶段；它不替代逐任务轨迹分析。每条任务的 stdout/stderr、SDK result、重试记录、token 使用和最终工作簿均保留在本地运行目录。

## 4. 结果分析

- 三套系统均未通过任务级 exact 判定。样本量只有 3 条，本轮数据适合检查链路和定位问题，不能据此排列系统能力。
- Debugging/01_09 上，Claude Code 与 Codex 都保持了全部原始正确单元格，并完成 89.18% 的目标修改。两者在 `Ex 1 - LBO!C11` 留下相同的错误值，说明该样本的关键计算关系没有被完整恢复。
- Our 在 Template/01_02 中保持了原工作簿内容，目标区域没有完成，首个缺失位置为 `OID_Bond!C9`。运行轨迹显示系统能生成并验证工作簿，模板中的会计语义和隐含输入仍需更强的读取与规划能力。
- Financial_Model/02_01 在三个系统上都没有进入可评分产物阶段。该任务工作簿较大、目标跨多个 sheet，120B provider 的单次响应与工具循环超过烟测窗口，当前数据只支持判定链路超时。
- 有效产物的端到端延迟为 768.7–900.3 秒。这个速度不适合交互式使用；后续评测应拆分规划、检查、写入和验证阶段耗时，并为长模型调用提供阶段进度。

## 5. 效率与 API 成本

延迟按单任务端到端墙钟时间统计，P50/P95 取每个任务的最终记录。网络补跑产生的 tokens 和时长计入总消耗，避免只报告成功尝试。

```text
cost = (input_tokens * input_rate
      + output_tokens * output_rate
      + cache_read_tokens * cache_read_rate
      + cache_write_tokens * cache_write_rate) / 1,000,000
```

本轮按本地 New API 的结算配置计算：input $1/M、output $1/M、cache read $1/M、cache write $1/M。

## 6. 公平性与可复现性

- 三个系统使用同一模型、同一份任务文本、同一输入工作簿和同一输出要求。
- 每个任务在独立目录运行，Agent 无法访问 Gold、answer_position、评分脚本或其他任务。
- Our 关闭 script replay、public finalizer、Gold runtime repair 和任务 ID 分支。
- 输出统一命名为官方要求的 `<id>_output.xlsx`。官方 evaluator 的 Git commit 与 SHA-256 写入评分 JSON。
- API key 只从环境变量读取，不进入 manifest、轨迹、报告或 PR。
- 评测代码位于 `packages/tableflow-bench/processing`；数据集、Gold、运行工作区和生成文件不进入 PR。

## 7. 已知限制

- 当前模型与群文档指定模型不同，本轮结果只能反映 120B 条件下的工程表现。
- 上游接口的 Responses 与 Anthropic Messages 流式返回不可用；CLI 基线通过本地 StreamBridge 将同一非流式响应转换成标准 SSE 事件，桥接层不修改提示词、工具调用或模型输出。
- Visualization 的 24 个任务需要具备图像输入能力的官方 checklist 评分模型，目前保持未评分。
- 公式缓存值在评分前由桌面 Excel 执行 CalculateFullRebuild；刷新失败会记录在评分 JSON 中。
- 对 `src/tableflow/processing` 的静态扫描仍发现 legacy script replay 和 phrase-based finalizer 相关实现。它们可能引入评测耦合，需要单独审查；本轮 Our 配置已关闭这两条路径，本 PR 不修改 `src` 核心代码。

## 8. 交付物

- 统一评测 CLI、三套 adapter、断点续跑与基础设施重试。
- 官方非可视 scorer 封装、Excel 公式刷新、核心代码风险扫描。
- 运行 manifest、逐任务 JSONL、完整轨迹、评分 JSON 和本报告。
