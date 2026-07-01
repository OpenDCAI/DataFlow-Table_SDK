# 高级对话可视化能力优化设计

## 背景与现状

当前 `visualization` 分支已经能把聊天中的画图请求从 analysis 链路中拆出来，但实际体验还比较基础：

- 支持图表少：当前只有 `bar`、`line`、`scatter`、`histogram`。
- 图表语义弱：只能选择 `chart_type / x / y / title / limit`，不能表达聚合、排序、Top N、分组、颜色、分面、标注等需求。
- 美观度有限：当前 renderer 基于固定 matplotlib 样式，缺少主题、布局、配色、标签避让、注释和交互。
- 大模型作用有限：现在 LLM 只做“单图配置规划”，不参与数据变换规划、图表组合、视觉设计或结果自检。

因此，当用户说“更复杂一点”“好看点”“做成图表展示”时，系统只能落到最基础图形，无法生成更像产品级可视化或 dashboard 的结果。

## 当前大模型实际作用

当前对话可视化中的 LLM 位置如下：

```text
用户可视化请求
  -> build_preview / recommend_charts
  -> LLM planner
       只输出 chart_type / x / y / title / limit
  -> 本地 matplotlib renderer
       只支持四种基础图
  -> PNG / JSON artifact
```

也就是说，大模型目前只负责：

- 判断用户大概想画哪类基础图。
- 从 preview 字段里选 `x` 和 `y`。
- 起一个标题。
- 判断是否需要用户确认。

大模型目前不负责：

- 规划复杂数据变换。
- 选择多图组合。
- 设计配色和布局。
- 生成交互式图表。
- 做图表质量自检。
- 根据数据特征自动生成 dashboard。

这也是当前“智能但画得弱”的根本原因：LLM 的输出空间太窄，renderer 的能力也太窄。

## 优化目标

### 产品目标

- 用户说“画得好看点 / 复杂一点 / 做个展示”时，系统能生成更高级的图或多图展示。
- 对话链路仍然比 analysis 短，不生成长报告，不跑完整洞察链路。
- LLM 负责理解意图和规划可视化，代码负责数据处理、校验和渲染。
- 结果既能在聊天中预览，也能下载 PNG / HTML / JSON spec。
- 模糊需求先给方案或追问，明确需求直接生成。

### 技术目标

- 从“固定四图 renderer”升级为“可视化 spec + transform + renderer”架构。
- 支持复杂图表、组合图表和轻量 dashboard。
- 支持静态 PNG 和交互式 HTML。
- 支持主题化美化。
- 保留快速预览链路的低延迟，不把 LLM 引入上传预览。

## 总体架构

建议将对话可视化升级为 6 个子模块：

```text
Conversation Visualization
  1. Intent Parser
  2. Artifact Resolver
  3. Data Profiler
  4. LLM Visualization Planner
  5. Spec Validator + Data Transformer
  6. Renderer
       - static PNG
       - interactive HTML
       - JSON spec
```

详细流程：

```text
用户请求
  -> router 识别 visualization
  -> resolver 找到目标表格
  -> profiler 生成字段画像
       字段类型 / 缺失率 / 唯一值 / 数值范围 / 时间字段 / 类别基数
  -> LLM planner 生成 rich visualization spec
  -> validator 校验字段、聚合、图表类型和行数
  -> transformer 执行 groupby / sort / topN / bin / timeUnit 等轻量变换
  -> renderer 生成 PNG + HTML + JSON
  -> chat message 展示图片和下载入口
```

## Rich Visualization Spec

当前 spec 太窄，需要扩展为可表达复杂图表的结构化 spec。

### 建议 schema

```json
{
  "version": "2.0",
  "needs_confirmation": false,
  "intent": "compare | trend | distribution | relationship | composition | dashboard",
  "output_mode": "single_chart | dashboard",
  "charts": [
    {
      "chart_id": "sales_by_region",
      "chart_type": "bar",
      "title": "各地区销售额对比",
      "subtitle": "按 sales 求和，展示 Top 12 地区",
      "encoding": {
        "x": {"field": "region", "type": "nominal"},
        "y": {"field": "sales", "type": "quantitative", "aggregate": "sum"},
        "color": {"field": "region", "type": "nominal"},
        "tooltip": ["region", "sales"]
      },
      "transform": [
        {"type": "groupby", "by": ["region"], "metrics": [{"field": "sales", "op": "sum", "as": "sales_sum"}]},
        {"type": "sort", "by": "sales_sum", "order": "desc"},
        {"type": "limit", "n": 12}
      ],
      "style": {
        "theme": "business",
        "palette": "tableflow_categorical",
        "label_mode": "outside",
        "show_grid": true,
        "annotation": "突出最高地区"
      }
    }
  ],
  "layout": {
    "columns": 1,
    "width": 1100,
    "height": 680
  },
  "narrative": "这个图用于比较各地区销售额规模，已按销售额降序排列。"
}
```

### Spec 能力边界

第一版 rich spec 重点支持：

- 字段映射：`x / y / color / size / facet / tooltip`
- 聚合：`sum / mean / median / count / min / max`
- 排序：升序 / 降序
- 截断：Top N / Bottom N
- 时间粒度：day / week / month / quarter / year
- 分箱：数值 histogram bin
- 多图：最多 4 个 chart
- 样式：主题、配色、标签、网格、注释

不建议第一版支持：

- 任意 Python 代码生成。
- 任意 SQL 生成。
- 超复杂 dashboard 布局。
- 大模型直接生成图片像素。

## 图表类型扩展

### 第一批必须补充

| 场景 | 图表 | 价值 |
|---|---|---|
| 类别比较 | horizontal_bar | 类别名长时更可读 |
| 排名 | ranked_bar / lollipop | Top N 展示更好看 |
| 时间趋势 | area / multi_line | 比单线更丰富 |
| 分布 | box / violin | 展示分布和异常值 |
| 关系 | bubble / scatter_with_trend | 看相关关系和规模 |
| 构成 | stacked_bar / 100pct_stacked_bar | 展示组成结构 |
| 相关性 | heatmap | 多数值字段关系 |
| 指标展示 | kpi_card | dashboard 顶部摘要 |

### 第二批增强

- treemap：适合层级或占比。
- calendar_heatmap：适合日期活跃度。
- pareto：适合累计贡献。
- dual_axis_line_bar：适合量级差异大的趋势对比。
- small_multiples：适合按类别拆分趋势。
- pairplot：适合多个数值字段探索。

### 图表选择规则

LLM planner 应结合 profiler 判断：

- 类别字段唯一值过多：优先 horizontal bar + Top N。
- 时间字段 + 数值字段：line / area / multi_line。
- 两个数值字段：scatter / bubble。
- 三个以上数值字段：correlation heatmap。
- 一个数值字段 + 一个类别字段：box / violin / grouped bar。
- 用户说“展示整体情况”：dashboard，而不是单图。
- 用户说“好看点”：使用主题、注释、排序、Top N、多图布局。

## 渲染器设计

### 推荐方案：Plotly + 静态导出

第一阶段建议引入 Plotly 作为高级 renderer：

- 支持丰富图表类型。
- 支持交互式 HTML。
- 可用 Kaleido 导出 PNG。
- 配色、hover、legend、facet、annotation 都更成熟。

输出 artifact：

```text
visualization/
  charts/
    chart_xxx.png
    chart_xxx.html
    chart_xxx.json
```

### 前端交互方案：ECharts 可选

第二阶段可以增加 ECharts renderer：

- 后端生成 ECharts option JSON。
- 前端直接渲染交互式图表。
- 适合 dashboard 和 Web 展示。

建议先做 Plotly，等 spec 稳定后再接 ECharts。

### Matplotlib 保留为 fallback

当前 matplotlib renderer 可保留：

- 用于简单图。
- 用于无 Plotly/Kaleido 环境时 fallback。
- 用于快速预览链路。

但对话可视化默认应优先使用高级 renderer。

## 美观优化设计

### 主题

建议内置 4 套主题：

- `business`：浅色、适合汇报和工作场景。
- `presentation`：大标题、大字号、强对比。
- `minimal`：轻网格、低装饰、适合嵌入报告。
- `dark`：深色展示屏。

### 视觉规则

- 默认使用更宽画布：`1100x680`。
- 标题、subtitle、轴标签层级明确。
- 类别过多自动 Top N，避免拥挤。
- 类别名长时自动 horizontal bar。
- 数值标签只在 Top N 或柱状图中显示。
- 时间序列自动排序。
- 中文字体优先使用系统可用字体。
- 颜色不要只靠单一蓝色，使用离散调色板。
- 对最高值、最低值或异常值增加可选 annotation。

### 图表说明

每个图表输出一段短 narrative：

```text
已按 sales 求和并选取 Top 12 地区，柱状图按销售额降序排列，便于比较地区规模差异。
```

这段说明不等同 analysis，只解释图表构造方式，避免用户不知道图是怎么来的。

## LLM 角色升级

大模型不应该直接画图，而应该升级为 “Visualization Designer”：

### 1. 意图理解

识别用户要：

- 比较
- 趋势
- 分布
- 相关性
- 构成
- 排名
- dashboard 总览

### 2. 字段语义选择

根据字段名、类型、样例值判断：

- 哪些是指标字段。
- 哪些是维度字段。
- 哪些是时间字段。
- 哪些字段适合做颜色、分面、tooltip。

### 3. 数据变换规划

生成可校验的 transform：

- groupby
- aggregate
- sort
- limit
- time bucket
- bin
- filter null

### 4. 视觉方案规划

选择：

- 图表类型
- 单图 / 多图 / dashboard
- 布局
- 主题
- 标签策略
- 注释策略

### 5. 澄清与确认

当无法安全判断时，提出具体问题：

```text
你希望按哪个字段分组？目前可选维度有 dev_type、region、team。
```

### 6. 可选自检

渲染前做 spec 自检：

- 字段是否存在。
- 聚合是否适合字段类型。
- 图表是否适合数据规模。
- 是否会出现类别过多。
- 是否需要 Top N。

后续还可以增加“render 后 critic”：

- 检查标题是否清晰。
- 检查标签是否过密。
- 检查图表类型是否和目标一致。

## 对话体验设计

### 明确请求

用户：

```text
按 dev_type 展示不同类型的 usage，占比和数量都想看，好看点
```

系统：

- 生成一个 dashboard：
  - KPI：总 usage、类型数量、Top dev_type
  - bar：Top 10 dev_type usage
  - donut 或 100% stacked：usage 占比
- 返回 PNG + HTML + JSON。

### 模糊请求

用户：

```text
给我一个复杂点的图表展示
```

系统可以不直接只画一个基础柱状图，而是：

1. 读取数据画像。
2. 自动选择一个“概览 dashboard”。
3. 如果字段过多且目标不明确，返回 2-3 个方案：
   - 方案 A：整体分布概览
   - 方案 B：Top N 排名
   - 方案 C：趋势与分组对比

推荐第一版策略：如果数据字段结构清晰，直接生成 dashboard；如果不清晰，再让用户选方案。

## 后端模块拆分

建议改成：

```text
src/tableflow/visualization/
  service.py              # 快速预览与旧 renderer fallback
  conversation.py         # LLM planner
  spec.py                 # rich spec schema / validation
  profiler.py             # 数据画像增强
  transforms.py           # pandas transform executor
  renderers/
    matplotlib_renderer.py
    plotly_renderer.py
    echarts_renderer.py
  themes.py               # 主题、配色、字体
```

## API 设计

保留当前快速接口：

```text
GET  /api/sessions/{sid}/preview
GET  /api/sessions/{sid}/visualizations/recommendations
POST /api/sessions/{sid}/visualizations/charts
```

新增高级接口：

```text
POST /api/sessions/{sid}/visualizations/plan
POST /api/sessions/{sid}/visualizations/render
```

`plan` 只生成 spec，不渲染：

```json
{
  "path": "uploads/input.csv",
  "task": "做一个好看的 dashboard",
  "mode": "advanced"
}
```

`render` 根据 spec 生成 artifact：

```json
{
  "path": "uploads/input.csv",
  "spec": {}
}
```

聊天链路可以内部调用 plan + render；前端也可以未来做“先预览方案，再生成图”。

## 实施路线

### Phase 1：Rich Spec + Plotly 单图

目标：

- 新增 rich spec schema。
- LLM planner 输出 rich spec。
- 支持 transform：groupby / aggregate / sort / limit / timeUnit。
- Plotly renderer 支持：
  - bar / horizontal_bar
  - line / area
  - scatter / bubble
  - histogram / box
  - heatmap
- 输出 PNG / HTML / JSON。

验收：

- “好看点的柱状图”不再只是基础 matplotlib bar。
- “按地区汇总销售额 Top 10”能自动 groupby + sort + limit。
- “展示整体情况”可以生成至少 2 个图的 dashboard 雏形。

### Phase 2：Dashboard

目标：

- 支持多图 spec。
- 自动生成 KPI cards。
- 支持 2x2 dashboard layout。
- 前端聊天结果展示 HTML 或多图缩略图。

验收：

- 用户说“做个复杂点的展示”，系统生成 dashboard，而不是单个基础图。
- dashboard 包含标题、说明、图表、下载入口。

### Phase 3：交互与确认

目标：

- plan 阶段返回多个候选方案。
- 前端提供“使用此方案 / 换一个 / 调整字段”按钮。
- 支持用户基于上一张图继续修改：
  - “换成横向柱状图”
  - “只看 Top 20”
  - “颜色好看点”
  - “加上占比”

验收：

- 用户可以通过对话迭代图表，而不是每次重新开始。

### Phase 4：质量自检

目标：

- spec validator 增加图表适配性检查。
- LLM critic 对 spec 做二次审核。
- 可选 render 后视觉检查。

验收：

- 类别过多、字段错误、图表类型不合适等问题明显减少。

## 风险与控制

- Plotly/Kaleido 可能增加依赖体积，需要确认环境可安装。
- HTML artifact 需要前端安全展示策略，避免执行不可信脚本。
- LLM 输出 rich spec 后必须严格校验，不能直接执行任意代码。
- 大表需要采样和聚合限制，避免渲染过慢。
- dashboard 自动生成可能误读业务目标，模糊场景要允许用户选择方案。

## 建议优先级

优先做：

1. Rich spec schema。
2. Plotly renderer。
3. 聚合 / 排序 / Top N transform。
4. 主题和美化。
5. 对话 planner 升级。

随后做：

1. 多图 dashboard。
2. 前端方案确认交互。
3. HTML 交互式图表展示。
4. critic 自检。

这样可以最快解决“图表弱、不好看”的核心体验问题，同时保留现有快速预览链路的轻量优势。

## Phase 1 落地记录

本轮已按“适合 TableFlow 的方案”落地第一版高级对话可视化：

- 新增 `src/tableflow/visualization/advanced.py`。
- 对话 visualization stage 默认生成 ECharts JSON artifact。
- 快速预览链路仍然保留原有轻量 preview / matplotlib PNG，不引入 LLM。
- LLM planner schema 已扩展，支持：
  - `output_mode`
  - `horizontal_bar`
  - `area`
  - `bubble`
  - `box`
  - `pie`
  - `donut`
  - `heatmap`
  - `dashboard`
- 后端 advanced renderer 已支持：
  - 类别 + 数值：自动 groupby / sum / Top N / 横向柱状图。
  - 时间 + 数值：自动时间解析 / 重采样 / line 或 area。
  - 多数值字段：相关性 heatmap。
  - 单数值字段：histogram / box。
  - “复杂 / 好看 / 展示 / dashboard / 看板 / 概览”类请求：优先生成 dashboard 风格 spec。
- 前端已新增 ECharts 渲染：
  - 新增 `ChartArtifactPreview.tsx`。
  - 聊天结果中的 `visualization/*.echarts.json` 会自动内嵌渲染。
  - JSON artifact 仍保留下载入口。
- 新增前端依赖：
  - `echarts`
  - `echarts-for-react`

### 已验证

已完成以下验证：

```bash
python -m py_compile src/tableflow/visualization/advanced.py src/tableflow/visualization/conversation.py src/tableflow/visualization/service.py src/tableflow/visualization/__init__.py src/tableflow/system/stages.py src/tableflow/system/stage_tools.py src/tableflow/system/prompts.py webapp/backend/main.py webapp/backend/schemas.py
npm run build
git diff --check
```

直接调用 `run_visualization_stage()` 验证：

- 输入“给我一个更复杂好看的图表展示”。
- `recommend_only = false`。
- 输出 `chart_type = dashboard`。
- 生成 `kind = echarts` 的 JSON spec。
- 不再依赖 PNG 才能在聊天中展示图表。

### 当前注意事项

- 引入 ECharts 后，前端 bundle 明显变大，Vite build 会提示 chunk size warning；后续建议对 ECharts 组件做动态加载。
- 当前 dashboard 仍是第一版自动概览，不是完整拖拽式 dashboard builder。
- ECharts artifact 是交互式 JSON 渲染，暂未生成 PNG 快照；如后续需要报告导出，可增加服务端截图或前端导出。
