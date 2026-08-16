# DataFlow-Table Analysis / Visualization 测评报告

日期：2026-08-16

仓库基线：`9d78b08`

测评分支：`eval/analysis-visualization-20260814`

## 测评范围与环境

测评 runner 分别独立执行 Analysis 和 Visualization 模块，不执行
extraction -> processing -> analysis -> visualization 的完整流程。所有代理
统一使用 `claude-sonnet-5` 模型、相同版本的 benchmark 压缩包、无头模式、
随机种子 `20260813` 和并发数 `2`。

| 数据集 | 固定版本 | 本地记录数 | 测评样本 |
|---|---|---:|---:|
| DABench | `b455d578e30fee513abd79936cbdf7a6de026cb5` | 257 | 全部 257 |
| T2RBench | `c68eff25ed64b91e17ed7a8aed8be88f3adc1562` | 386（中文 261 / 英文 125） | 100（中文 50 / 英文 50） |
| VisEval | `e31f904bce65b029d2b5fa0edb3be786a73a5452` | 1,150（单表 688 / 多表 462） | 300（单表 150 / 多表 150） |

benchmark 压缩包和运行结果均为本地忽略产物，数据集和结果 JSONL 未加入
Git。测评时使用的 CLI 版本为 Claude Code `2.1.233` 和 Codex package
`@openai/codex 0.147.0`（本地 wrapper 显示为 `10.147.0.2`）。

## 指标定义

- **DABench Accuracy**：与发布的 `common_answers` 标签进行数值精确匹配，
  统一数值格式，并使用 `1e-6` 的绝对/相对误差容忍度。分母为已完成任务数，
  失败任务单独统计。
- **T2RBench NAC / ICC / GEC**：由
  `analysis/src/analysis/scorer.py` 实现的可复现本地代理指标，分别表示数值
  关键点召回率、关键点 token 召回率和等权重报告质量代理指标。`AVG` 为三者
  的算术平均值。发布版本不包含论文中的外部 coder、BERTScore 或 GEC judge
  服务，因此这些不是论文官方分数。
- **VisEval Validity / Legality / Readability**：由
  `visualization/src/visualization/scorer.py` 实现的确定性产物契约指标。失败
  任务在聚合指标中计为 0，因此 VisEval 合同指标的分母是全部 300 个样本，
  `Completed/Failed` 另行展示。
- **VisEval 语义分数**：将图表类型、X 字段、Y 字段匹配分数等权平均，参考
  发布数据中的 `chart` 和 `vis_obj` 字段。`horizontal_bar`/`bar`、
  `area`/`line`、`donut`/`pie` 会被归一化；当 gold 指标是派生的
  `COUNT(...)` 时，省略物理 Y 字段也视为正确。该指标是透明的附加诊断指标，
  不替代 VisEval 发布的合同分数。
- **效率**：每个任务的 wall-clock 延迟，单位为毫秒。Analysis 的百分位数
  只使用已完成任务；Visualization 的百分位数使用全部结果行，与 runner 的
  聚合实现一致。报告均值、P50 和 P95。
- **API cost**：
  `(input_tokens * input_rate + output_tokens * output_rate + cache_read_tokens * cache_read_rate + cache_write_tokens * cache_write_rate) / 1,000,000`。
  Sonnet 默认价格为输入 `$3/M`、输出 `$15/M`、cache read `$0.30/M`、
  cache write `$3.75/M`；可通过 `TABLE_PRICE_JSON` 覆盖，网关返回的显式成本
  字段优先。Codex 本次只暴露聚合 token 文本，因此保守地将其计费全部归入
  output tokens。

## Analysis 测评结果

### 准确率与报告质量

| Benchmark | Agent | 任务数 | 完成 | 失败 | Accuracy | NAC | ICC | GEC | T2R AVG |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| DABench | Our SDK | 257 | 257 | 0 | 24.90% | - | - | - | - |
| DABench | Claude Code | 257 | 257 | 0 | 23.74% | - | - | - | - |
| DABench | Codex | 257 | 256 | 1 | 14.84% | - | - | - | - |
| T2RBench | Our SDK | 100 | 100 | 0 | - | 44.06% | 60.27% | 67.41% | 57.25% |
| T2RBench | Claude Code | 100 | 100 | 0 | - | 41.72% | 63.42% | 69.57% | 58.24% |
| T2RBench | Codex | 100 | 100 | 0 | - | 38.44% | 70.87% | 71.43% | 60.25% |

### 效率与成本

| Benchmark | Agent | 平均毫秒 | P50 毫秒 | P95 毫秒 | 输入 tokens | 输出 tokens | 成本 |
|---|---|---:|---:|---:|---:|---:|---:|
| DABench | Our SDK | 109,346 | 95,703 | 205,458 | 934,924 | 2,911,754 | $48.8853 |
| DABench | Claude Code | 191,739 | 184,466 | 342,163 | 24,136,916 | 41,101,148 | $759.6418 |
| DABench | Codex | 29,079 | 28,790 | 37,397 | 0* | 995,705* | $14.9356 |
| T2RBench | Our SDK | 142,707 | 130,136 | 286,901 | 446,199 | 1,441,225 | $24.1043 |
| T2RBench | Claude Code | 221,355 | 214,701 | 501,780 | 4,383,943 | 8,005,968 | $146.7264 |
| T2RBench | Codex | 60,920 | 54,173 | 108,554 | 0* | 479,532* | $7.1930 |

`*` Codex 使用聚合 token 回退值。

## Visualization 测评结果

第一次本地 smoke/formal 测评使用了任务目录中任意的第一个 CSV，并且没有
读取 VisEval 的 `nl_queries` 字段，因此得到的旧合同分数不具备可比性，以下
结果已将其替换。修正后的 runner 会将每个任务的
`vis_query.data_part.sql_part` 物化为 `query_result.csv`，将查询结果置于
代理输入的首位，再提供 SQL 中引用的源表。样本仍按单表 150 个、多表 150
个进行分层抽样。

| Agent | 任务数 | 完成 | 失败 | Validity | Legality | Readability | Vis AVG |
|---|---:|---:|---:|---:|---:|---:|---:|
| Our SDK | 300 | 294 | 6 | 98.00% | 98.00% | 98.00% | 98.00% |
| Claude Code | 300 | 294 | 6 | 98.00% | 98.00% | 98.00% | 98.00% |
| Codex | 300 | 294 | 6 | 98.00% | 98.00% | 98.00% | 98.00% |

| Agent | 语义平均 | 图表类型 | X 字段 | Y 字段 |
|---|---:|---:|---:|---:|
| Our SDK | 84.47% | 76.53% | 82.31% | 94.56% |
| Claude Code | 76.42% | 55.78% | 80.61% | 92.86% |
| Codex | 77.89% | 60.88% | 80.27% | 92.52% |

| Agent | 平均毫秒 | P50 毫秒 | P95 毫秒 | 输入 tokens | 输出 tokens | 成本 |
|---|---:|---:|---:|---:|---:|---:|
| Our SDK | 13,176 | 12,707 | 18,632 | 1,761,453 | 1,132,390 | $20.2647 |
| Claude Code | 19,264 | 17,297 | 30,781 | 201,756 | 554,972 | $11.4174 |
| Codex | 18,445 | 18,325 | 21,715 | 0* | 296,616* | $4.4492 |

## 失败任务说明

- Analysis 中，所有代理均完成了 Claude DABench 重试和全部 100 个 T2R
  任务；Codex 有 1 个 DABench 超时/异常。
- Visualization 的失败行会被显式保留。修正后，三种代理都在同样的 6 个任务
  上失败：任务 `1307@y_name@DESC` 和 `1309` 包含非法的 `SUM(COUNT(*))`；
  任务 `158` 存在歧义字段 `year`；任务 `2051@x_name@ASC` 使用了错误的
  `EXCEPT` 别名；任务 `4020` 引用了其声明的 `customer_deliveries` 数据库
  中不存在的表；任务 `676` 的 `GROUP BY` 缺少连接条件。这些属于发布数据
  或 SQL 本身的不一致，不是代理或渲染器故障，因此没有加入针对单个任务的
  别名兼容逻辑。
- 修正后的 materializer 能处理 VisEval 中 bundled `.sqlite` 文件为空的情况，
  将引用的 CSV 表加载到隔离的内存 SQLite 数据库中；同时不会把任意 SQL 或
  数据字符串传给路径解析器。
- Analysis runner 现在按语言为 T2R 任务 ID 加作用域（如 `zh-0`、`en-0`），
  避免两个语言分片在 resume 时发生 ID 冲突。Visualization sampler 支持只有
  1 个任务的 smoke 样本，并保留 single/multiple 分层信息。

## 代码与核心改动

测评代码位于 `packages/tableflow-bench`，包括独立 runner、预检、scorer、
数据物化、测试和本报告。通用的核心 Visualization 改动包括：

- 显式指定的图表类型优先于自动时间字段推断；
- 数字类型的 ID 字段不再被当作日期；
- histogram/count 图表使用派生计数，不再伪造物理 `count` 列；
- LLM 图表计划会被规范化为合法的通道类型，并支持声明
  `aggregate=count`；
- 当模型计划非法或不可绘制时，渲染器可以尝试确定性的候选回退计划。

这些改动保持向后兼容，并由聚焦的单元测试覆盖。没有向
`src/tableflow/analysis` 或 `src/tableflow/visualization` 添加 benchmark
gold answer、评测器或任务特定约束。

## 复现方式

```bash
export TABLE_API_URL="https://<gateway>"
export TABLE_API_KEY="<key>"
export TABLE_MODEL="claude-sonnet-5"

python packages/tableflow-bench/scripts/run_matrix.py \
  --skip-download \
  --data-root packages/tableflow-bench \
  --output-root runs/formal-final \
  --concurrency 2
```

独立 runner 也支持 `--resume`；测评过程中不会上传 benchmark 数据。必需的
环境变量名为 `TABLE_API_URL` 和 `TABLE_API_KEY`，`TABLE_MODEL` 为可选项，
默认使用已配置的模型。
