# 数据预览与对话可视化链路优化规划

## 核心调整

可视化能力拆成两条独立链路，而不是把上传预览和聊天可视化混在一起：

1. **快速预览链路**：上传文件后立即展示表格预览，提供轻量图表控件。该链路不调用大模型，不自动生成图表，只用于快速查看数据结构和手动出图。
2. **对话可视化链路**：用户在聊天中明确提出“把刚刚结果画图 / 可视化这个取数结果 / 按地区画柱状图”时，进入独立 visualization stage。该链路可以调用大模型理解用户需求，生成图表规划，再由本地 renderer 输出 PNG / JSON artifact。

两条链路可以复用底层 `tableflow.visualization` 服务，但触发方式、耗时目标和智能程度不同。

```text
上传 / 选择文件
  -> 快速预览链路
     -> build_preview / recommend_charts / render_chart
     -> 无 LLM，用户手动确认

聊天可视化请求
  -> system router
  -> visualization stage
     -> artifact resolver
     -> preview/profile context
     -> LLM chart planner
     -> plan validation
     -> render_chart
     -> PNG / JSON artifacts
```

## 目标

### 产品目标

- 上传后快速返回数据预览，解决“看不到数据”的问题。
- 数据预览支持折叠，避免长期占用主工作区。
- 快速预览面板不自动画图，图表必须由用户主动选择或点击生成。
- 聊天中出现可视化需求时，不再切入完整 analysis 链路。
- 对话可视化可以根据用户具体需求调用大模型做图表规划，例如识别“按地区比较销售额”“看时间趋势”“看两个字段的关系”。
- 大模型只负责规划，不直接修改数据、不直接写文件、不编造字段；最终图表由本地 renderer 生成，保证可复现和可下载。

### 非目标

- 不把快速预览链路变成大模型分析。
- 不用 visualization stage 生成长篇分析报告。
- 不在用户上传文件后自动生成图表。
- 不让大模型绕过字段校验直接生成任意图片。

## 链路 A：快速预览与手动图表

### 触发方式

- 用户上传 CSV / Excel / JSON 等表格文件。
- 用户在文件或结果 artifact 上点击预览 / 可视化入口。
- 用户在预览面板中手动选择图表类型和字段。

### 能力边界

该链路只做快速反馈：

- 读取表格样例。
- 展示行数、列数、字段类型、缺失值、数值统计。
- 展示前若干行数据。
- 给出规则式图表推荐。
- 用户确认后生成基础图表。

该链路不调用大模型，避免上传后立即产生额外等待。

### 当前支持图表

- `bar`：柱状图 / 类别比较。
- `line`：折线图 / 时间趋势。
- `scatter`：散点图 / 两个数值字段关系。
- `histogram`：直方图 / 单个数值字段分布。

### UI 设计

预览面板默认展开，用户可以收起。收起后只保留摘要：

```text
数据预览：input.csv · 1,024 行 · 18 列    [展开]
```

展开后展示：

- preview table
- 图表类型选择
- X / Y 字段选择
- 标题与展示条数
- 快速推荐按钮
- 已生成图表缩略图

折叠状态只影响 UI，不影响已加载的 preview 数据和图表配置。

## 链路 B：对话可视化

### 触发方式

用户在聊天中表达可视化意图，例如：

```text
把刚刚的结果画个图
对这个 csv 做个柱状图
把这个结果按地区画柱状图
帮我可视化一下刚才取出来的数据
用 region 做 X 轴，sales 做 Y 轴，画柱状图
```

系统 router 应路由到 `visualization` stage，而不是 `analysis` stage。

### 设计原则

对话可视化不是“快速预览面板的复制”，而是更智能的聊天链路：

- 能理解自然语言中的图表意图。
- 能从“刚刚的结果”“取数得到的结果”解析到最新 tabular artifact。
- 能结合 preview/profile 判断字段是否存在、类型是否合适。
- 能在需求明确时直接生成图表。
- 能在需求不明确时返回推荐配置或追问，而不是随意画错图。
- 能把生成的 PNG / JSON 作为对话结果 artifact 返回，并在聊天结果里显示图片缩略图。

### Stage 流程

```text
run_visualization(inputs_json)
  -> 解析 source
     - explicit path
     - latest_tabular_artifact
     - artifact_paths
     - upstream extracted_csv
     - processed_folder 最新表格
  -> build_preview(source)
  -> recommend_charts(source)
  -> LLM planner(task + preview + recommendations)
  -> normalize / validate plan
     - chart_type 必须在支持列表内
     - x / y 必须是真实字段
     - limit 限制在安全范围
  -> 如果需要确认：返回 recommendations + planner_message
  -> 如果计划可执行：render_chart(source, plan)
  -> 返回 image_path / spec_path / chart metadata
```

### LLM planner 职责

大模型只输出严格 JSON 图表计划：

```json
{
  "needs_confirmation": false,
  "message": "",
  "chart_type": "bar",
  "x": "region",
  "y": "sales",
  "title": "各地区销售额对比",
  "limit": 20,
  "reason": "用户要求按地区比较销售额，柱状图适合类别对比"
}
```

如果需求不明确，则输出：

```json
{
  "needs_confirmation": true,
  "message": "你想按哪个字段分组，比较哪个数值字段？",
  "chart_type": null,
  "x": null,
  "y": null,
  "title": "",
  "limit": 20,
  "reason": "缺少图表类型或字段选择"
}
```

### 安全约束

- Planner 不能发起 Bash / Read / Write / WebSearch 等工具调用。
- Planner 不能使用 preview 中不存在的字段。
- Planner 不能输出不支持的图表类型。
- Renderer 会再次校验图表类型、字段和行数限制。
- LLM 失败时回退到规则式推荐，不阻断用户。

### 输入参数

`visualization` stage 支持：

```text
task / instruction / objective / question
path / input_paths / artifact_paths / latest_tabular_artifact
chart_type / x / y / title / limit
mode
planning / planner
recommend_only
```

推荐默认：

- 对话链路：`mode=conversation`, `planning=llm`
- 快速链路或测试：`mode=quick`, `planning=rule`

## Router 规则

系统 prompt 中需要明确：

- 用户要结论、洞察、报告时，走 `analysis`。
- 用户要画图、图表、plot、visualize、柱状图、折线图、散点图、直方图时，走 `visualization`。
- “把刚刚结果画图”只需要 `run_visualization`，不需要完整 analysis。
- 如果用户同时要求取数和画图，则先 `run_extraction`，再 `run_visualization`。
- 调用 `run_visualization` 时，把用户原始需求传入 `task`，让 planner 能理解语义。

## Artifact 解析

“刚刚的结果”“这个结果”按以下优先级解析：

1. 用户显式选择的文件 / artifact。
2. 本轮上游产物，例如 `extracted_csv` 或 `processed_folder` 最新表格。
3. Web UI 中显式选择的 `selected_input_paths`。
4. `latest_tabular_artifact`。
5. `artifact_paths` 中最新的 tabular artifact。
6. 上传目录或 `data_folder` 中可用的表格文件。

可作为输入的文件类型：

- CSV / TSV
- Excel
- JSON / JSONL
- Parquet

不应作为输入的文件：

- visualization 生成的 PNG。
- visualization 生成的 chart spec JSON。
- analysis report。
- 内部运行日志和 transcript。

## 前端展示

### 快速预览面板

- 上传后自动加载 preview。
- 用户手动点“推荐图表类型”或“生成图表”。
- 支持折叠 / 展开。
- 不调用对话 LLM planner。

### 聊天结果区

对话可视化完成后，assistant message 应显示：

- 简短说明。
- PNG 图片 artifact 缩略图。
- JSON spec artifact 下载入口。

如果需要确认，则 assistant message 显示：

- planner 的追问或说明。
- 推荐图表配置。
- 后续可接“使用此配置”按钮调用 render API。

## 当前落地状态

已完成：

- 新增 `tableflow.visualization.service`：
  - `build_preview()`
  - `recommend_charts()`
  - `render_chart()`
- 新增 `tableflow.visualization.conversation`：
  - `plan_chart_with_llm()`
  - 严格 JSON planner contract
  - 字段与图表类型归一化
- Web 新增快速预览接口：
  - `GET /api/sessions/{sid}/preview`
  - `GET /api/sessions/{sid}/visualizations/recommendations`
  - `POST /api/sessions/{sid}/visualizations/charts`
- 前端新增 `VisualizationPanel`，支持预览折叠和手动出图。
- System registry 新增 `visualization` stage。
- Router prompt 已要求聊天画图请求走 visualization，而不是 analysis。
- Chat result 已支持 image artifact 缩略图展示。

## 后续优化计划

### Phase 1：对话确认交互

- 当 stage 返回 `recommend_only=true` 时，前端展示推荐图表列表。
- 用户点击推荐配置后直接调用 chart render API。
- 保存用户选择，作为下一轮对话上下文。

### Phase 2：图表能力扩展

- 增加箱线图，用于异常值和分布比较。
- 增加堆叠柱状图，用于类别构成。
- 增加热力图，用于相关性矩阵。
- 增加饼图或环图，但仅用于小类别占比场景。
- 支持多 sheet Excel 的 sheet 选择。

### Phase 3：更强的语义规划

- 让 planner 输出聚合方式，例如 sum / mean / count。
- 支持“按月份汇总”“Top N 类别”“同比环比”等轻量变换。
- 对需要数据变换的图表，自动先走 processing，再走 visualization。
- 将成功的 chart spec 保存为可复用模板。

### Phase 4：缓存与性能

- 对 preview/profile 做 session 级缓存。
- 对大文件做采样读取。
- 对重复 chart spec 复用已有 artifact。
- 限制图表渲染最大类别数，避免图片拥挤和渲染过慢。

## 风险与注意事项

- 快速预览链路必须保持无 LLM，否则上传后等待时间会变长。
- 聊天可视化必须优先走 visualization stage，不能误路由到 analysis。
- “刚刚的结果”解析必须透明，必要时应让用户确认文件。
- LLM planner 只做配置生成，不能绕过本地校验。
- 字段不明确时宁可返回推荐/追问，不要自动猜测并生成误导性图表。
