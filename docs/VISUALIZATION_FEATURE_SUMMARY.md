# 可视化功能添加总结

## 背景

本周围绕 TableFlow Web 端和系统链路做了可视化能力拆分，主要解决两个问题：

- 完整 analysis 链路耗时较长，用户只是想看数据或画图时成本偏高。
- 上传、取数、处理后的表格结果缺少直接预览和可视化反馈。

本次调整后，可视化能力分成两条线：

1. **快速预览线**：上传或选择表格后立即返回数据预览，用户手动选择是否生成基础图表。
2. **对话可视化线**：用户在聊天中提出可视化需求时，走独立 `visualization` stage，可调用大模型规划图表，但不进入完整 analysis。

## 本次完成内容

### 1. 快速预览链路

上传 CSV、Excel、JSON 等表格文件后，前端会自动请求后端生成数据预览。预览内容包括：

- 文件名、行数、列数
- 字段类型
- 非空数、缺失值数量、唯一值数量
- 数值列 min / max / mean
- 前若干行样例数据

该链路不调用大模型，也不自动生成图表，保证上传后的第一步反馈足够快。

### 2. 预览面板折叠

数据预览区域新增展开 / 收起能力。默认上传后展开；收起后只保留文件名、行数、列数摘要，避免长期占用聊天区域。

### 3. 快速图表生成

预览面板中保留手动图表控制。用户可以选择：

- 图表类型：柱状图、折线图、散点图、直方图
- X 轴 / 分类字段
- Y 轴 / 数值字段
- 图表标题
- 展示条数限制

只有用户点击“生成图表”后才会生成 PNG 和 JSON artifact。快速推荐仍采用规则式推荐，不调用大模型。

### 4. 对话可视化 stage

系统层新增正式 `visualization` stage，并注册到 DataFlow router。聊天中出现以下需求时，可以直接路由到该 stage：

```text
把刚刚的结果画个图
对这个 csv 做个柱状图
把取数得到的结果可视化一下
用 region 做 X 轴，sales 做 Y 轴画柱状图
```

该链路不走 analysis 报告生成流程，只做：

- 解析目标 tabular artifact
- 读取 preview/profile
- 调用 LLM planner 理解用户想画什么图
- 校验图表类型和字段
- 调用本地 renderer 生成 PNG / JSON artifact

### 5. LLM planner 设计

对话可视化中，大模型只负责输出结构化图表计划，不直接画图、不写文件、不编造字段。

Planner 输出严格 JSON，例如：

```json
{
  "needs_confirmation": false,
  "chart_type": "bar",
  "x": "region",
  "y": "sales",
  "title": "各地区销售额对比",
  "limit": 20,
  "reason": "用户要求按地区比较销售额，柱状图适合类别对比"
}
```

如果需求不明确，则返回确认信息和推荐配置，避免系统自动画错图。

### 6. 聊天结果展示

对话可视化生成的图片会作为 artifact 返回。前端聊天结果区已支持 image artifact 缩略图展示，用户可以在对话结果中直接看到生成图，也可以打开或下载 PNG / JSON 文件。

## 技术实现

新增模块：

```text
src/tableflow/visualization/
  __init__.py
  service.py
  conversation.py
```

核心函数：

- `build_preview()`：快速读取表格并返回 preview。
- `recommend_charts()`：规则式推荐基础图表配置。
- `render_chart()`：生成 PNG 图表和 JSON spec。
- `plan_chart_with_llm()`：对话链路中的 LLM 图表规划器。

新增 / 修改系统层：

- `src/tableflow/system/stages.py`：新增 `run_visualization_stage()` 和 `VISUALIZATION_STAGE`。
- `src/tableflow/system/registry.py`：注册 visualization stage。
- `src/tableflow/system/prompts.py`：要求聊天画图请求走 visualization，而不是 analysis。
- `src/tableflow/system/stage_tools.py`：返回可视化结果摘要，包括图片路径、spec 路径和 planner 信息。
- `src/tableflow/system/orchestrator.py`：将 visualization artifact 纳入系统 products。

新增 Web API：

```text
GET  /api/sessions/{sid}/preview
GET  /api/sessions/{sid}/visualizations/recommendations
POST /api/sessions/{sid}/visualizations/charts
```

新增 / 修改前端：

- `VisualizationPanel.tsx`：快速预览、折叠、手动图表生成。
- `MessageItem.tsx` / `Artifacts.tsx`：聊天结果中展示 image artifact 缩略图。

## 当前支持图表

- `bar`：柱状图
- `line`：折线图
- `scatter`：散点图
- `histogram`：直方图

## 当前状态

当前已经形成两个闭环：

- 上传后快速预览：无 LLM、低延迟、用户手动出图。
- 聊天中智能可视化：独立 visualization stage、可调用 LLM planner、输出图片 artifact。

这样可以避免“只是想画图却进入完整 analysis”的耗时问题，同时保留对话场景下更智能的图表选择能力。

## 后续计划

- 对 `recommend_only=true` 的对话结果增加前端“使用此配置”按钮。
- 支持箱线图、热力图、堆叠柱状图等更多图表类型。
- 让 LLM planner 支持聚合方式，例如 sum / mean / count。
- 支持“Top N”“按月份汇总”等轻量数据变换。
- 对 preview/profile 做 session 缓存，减少重复读取大文件。
