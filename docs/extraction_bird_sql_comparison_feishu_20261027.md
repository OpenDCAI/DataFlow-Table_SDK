### BIRD-SQL × Claude Sonnet 5（新旧版本对照）

**完成状态：**已完成一轮新旧 Our Extraction 对照。使用 BIRD-SQL `dev_20240627`，从 11 个数据库按难度固定抽取 33 题，两版使用相同模型配置 `claude-sonnet-5`、相同题目与数据源，每题最多 20 次模型请求。新版有 2 题基础设施失败，主结果按双方共同有效的 31 题比较。

| Run | 旧版 Our Extraction | 新版 Our Extraction |
| --- | --- | --- |
| Run 1 | SQL EX **16/31（51.6%）**；交付表匹配 **16/31（51.6%）**；Latency **78.44 / 49.12 / 205.27 s** | SQL EX **16/31（51.6%）**；交付表匹配 **16/31（51.6%）**；Latency **51.88 / 29.80 / 127.50 s** |

说明：SQL EX 按生成 SQL 与参考 SQL 的执行结果精确比对；交付表匹配单独检查模块实际返回的完整结果表。Latency 按 Mean / P50 / P90 展示，覆盖取数与本地评分，不包含 worker 初始化。当前只有一轮，不报告三轮均值及最高最低差。

**API 用量与费用：**以下统计包含每版全部 33 题的尝试及失败请求，不局限于主结果的 31 题。

| 版本 | 模型请求数 | 已知 Input tokens | 已知 Output tokens | Cached-input tokens | 传输失败／未知 usage |
| --- | ---: | ---: | ---: | ---: | ---: |
| 旧版 Our Extraction | 34 | 332,617 | 7,329 | 114,534 | 0 |
| 新版 Our Extraction | 38 | 382,236 | 8,429 | 120,413 | 2 |

两版合计账户扣额观察值为 **$0.507564（约 $0.508）**。Cached-input 是输入 token 的缓存部分，不另加到 Input 总量；未知 usage 不按零成本处理。该金额是本轮账户余额变化，尚不是逐请求核对的账单，不拆分为两个版本的实际美元费用。

**阶段性结论：**在相同的 31 道有效题上，新旧版本准确率持平。本次新版的 Mean、P50、P90 耗时较低，但单轮结果受模型与网关响应波动影响，不能据此认定为代码优化带来的稳定加速。这是轻量抽样诊断，不代表完整 1,534 题成绩。

**与既有大规模评测的区别：**本表是 BIRD-SQL，不是历史 BIRD-Interact 的 300-task a-interact 评测，因此不适用 P1、P2、Reward，也不能与旧表直接计算涨跌。本轮未重测 Claude Code、Codex，亦未完成三轮重复。

数据来源：`runs/bird_sql_20261026/source_pair_r2/readout.json`，其中质量与耗时取 `quality_paired_rows`，完整用量取 `arms`，费用取 `observed_account_movement_usd`。
