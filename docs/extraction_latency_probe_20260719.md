# 取数阶段 GLM Flash 时延探索与优化记录（2026-07-19）

## 1. 目的与口径

本轮只测试 `tableflow.extraction`，不经过 TableFlow Chat 顶层 router，因此测到的是取数 stage 自身时延，不包含 router、前后端和 SSE 展示时间。

- 模型：`glm-4-flash`（OpenAI-compatible API）。
- Agent 形态：Claude Agent SDK + 本地 OpenAI/Anthropic 协议代理。
- 数据：HDR-Bench 同一个 case 的 l0/l1/l2/l3，共 4 tasks。
- 评测边界：fair，不使用 gold、column mapping、l3 registry/oracle。
- 本轮是时延定位小样本，不用于替代历史 GPT-4.1 25x4 准确率结论。

## 2. 精确计时能力

本轮补充了三层计时：

1. task：从 agent 开始到结果返回的端到端耗时。
2. model request：本地代理实际向上游 OpenAI-compatible API 发请求的开始时间和网络耗时。
3. tool handler：每个 MCP core tool 在本地执行的开始时间和耗时。

任意 run 完成后执行：

```powershell
python -m tableflow.extraction.bench.latency_report `
  --run-dir HDRBench-Exp-Results\extraction_sdk\YOUR_RUN_NAME
```

会生成：

- `task_timing.csv`
- `request_timeline.csv`
- `tool_timeline.csv`
- `latency_summary.json`

这些文件可以分别回答“哪个 task 慢”“每次模型调度花了多久”“本地工具是否慢”。日志不保存 API key，也不保存完整 prompt。

## 3. Baseline 实际行为

Baseline run：`glm_flash_extraction_instrumented_1x4_20260719`

每个 task 的实际调用链都是：

```text
model -> analyze_question
model -> rank_datasources
model -> suggest_join_hints
model -> validate_sql
model -> execute_sql
model -> final answer
```

也就是说，虽然最终只执行了一条 SQL，但每题发生了 6 次串行模型请求。四题合计：

- task 平均时延：`40.105s`
- 模型请求：`24` 次，平均 `6` 次/task
- 上游模型请求累计耗时：`151.634s`
- 本地工具 handler 累计耗时：`393.555ms`
- exact：`2/4`（l0、l1 正确；l2、l3 失败）
- token：`1,309,352`

模型请求约占各 task 端到端时间的 94.5%，本地工具只占约 0.24%。因此主要问题不是 DuckDB、schema profiling 或 Python 工具慢，而是 agent 把已经内联到 prompt 的 schema/join 信息再次通过多个工具逐轮查询，每个工具调用都触发一次新的模型往返。

## 4. `latency_fast` 消融

`latency_fast` 保留 compact inline schema 和 `execute_sql`，暂时不向 agent 暴露重复的分析、ranking、join、validation 工具。

Run：`glm_flash_extraction_latency_fast_1x4_20260719`

| 指标 | Baseline | latency_fast | 变化 |
| --- | ---: | ---: | ---: |
| Exact | 2/4 | 2/4 | 持平 |
| 平均 task 时延 | 40.105s | 24.680s | -38.5% |
| 模型请求数 | 24 | 9 | -62.5% |
| 平均请求数/task | 6.00 | 2.25 | -62.5% |
| Token | 1,309,352 | 474,248 | -63.8% |
| 本地工具调用数 | 20 | 6 | -70.0% |

l0/l1 都只进行一次 `execute_sql`，然后返回最终结果，各为 2 次模型请求，并保持 exact。l2 仍为空结果；l3 因 SQL error 连续尝试了 3 次 `execute_sql`，说明仅减少工具不能解决 dirty schema 和干扰 datasource 的准确率问题。

结果 JSON 中的 `cost` 是 Claude SDK 按请求的 Claude model name 推算的账面字段，不代表免费 GLM 的真实账单，因此本轮只将 token 和请求次数作为用量指标。

## 5. 自适应优化

真实 Chat 不应对所有任务一刀切。本轮新增 `latency_adaptive`：

- 单表/少量表、自然列名、schema 正常：使用 `latency_fast`。
- 脏列占比较高：回退 `baseline`。
- datasource 超过 3 个：回退 `baseline`。
- schema 加载异常或显式 semantic hint：回退 `baseline`。
- benchmark 显式 l2/l3：回退 `baseline`。
- 图片输入：仍保留图片 extraction/description tools。

进一步单独验证了“SQL 执行完成后不再请求模型总结”的单轮模式：

| Level | Exact | 时延 | 模型请求 |
| --- | ---: | ---: | ---: |
| l0 | 1/1 | 7.862s | 1 |
| l1 | 1/1 | 11.298s | 1 |

取数 runtime 会在 `execute_sql` handler 中保存完整 `query_result_data`，下游直接把该结构转成 CSV，因此非图片快路径无需第二次模型请求。`latency_fast` 现在会自动使用单轮；复杂任务的 baseline 仍保留原 `max_turns` 供错误修复。图片任务暂不启用单轮退出，避免影响图像提取后的整理逻辑。

`latency_adaptive` 后续被定位为时延诊断消融，不作为正式默认。正式默认已恢复为 `baseline`，等待保留 agent 自主工具选择的 capability aggregation 方案通过更大样本后再决定是否切换。仍可通过环境变量显式切换：

```powershell
$env:EXTRACTION_SDK_TOOL_POLICY = "baseline"          # 完整工具链/回滚
$env:EXTRACTION_SDK_TOOL_POLICY = "latency_fast"      # 强制快路径消融
$env:EXTRACTION_SDK_TOOL_POLICY = "latency_adaptive"  # 外部 heuristic 消融
```

取数完成日志会包含 `policy=latency_fast` 或 `policy=baseline`，便于确认实际路由。

## 6. 复现实验命令

以下命令在正式仓库根目录运行，并复用旧目录中的 HDR-Bench 数据；正式 SDK 代码本身不依赖旧仓库代码。

```powershell
python -c "import os,runpy; runpy.run_path('config.local.py'); os.environ['ANTHROPIC_BASE_URL']='http://127.0.0.1:18085'; from tableflow.core.openai_anthropic_proxy import ensure_local_proxy_running; ensure_local_proxy_running(); runpy.run_module('tableflow.extraction.bench.run_hdrbench',run_name='__main__')" `
  --bench-root "D:\projects\Dataflow-Table\Dataflow-Table\hdrbench_full150_v1" `
  --results-root "HDRBench-Exp-Results\extraction_sdk" `
  --run-name glm_flash_extraction_latency_probe `
  --model claude-sonnet-4-5 `
  --levels l0,l1,l2,l3 `
  --limit 1 `
  --max-turns 3 `
  --case-timeout 120 `
  --backend claude `
  --openai-target-model glm-4-flash `
  --tool-policy latency_fast
```

API key 从被 Git 忽略的 `config.local.py` 读取，不应写进命令、日志或仓库。

## 7. 当前结论与下一步

1. 取数 stage 的主要时延来自串行模型请求，不来自本地 SQL/core tools。
2. 对简单 schema，减少重复工具往返可以在本轮样本中降低约 38.5% 端到端时延，且 l0/l1 正确性未下降。
3. l2/l3 的核心仍是语义映射、错误修复和 datasource 选择；不能为了速度默认关闭所有辅助能力。
4. 下一步建议用 GLM 再做 3 cases × l0/l1 的 baseline/fast 小样本，确认快路径收益稳定；之后用正式目标模型做少量复核。
5. 总系统时延还要额外测 router。当前报告只说明 extraction stage 内部，不应把约 24.7 秒直接当作 Chat 全链路耗时。
