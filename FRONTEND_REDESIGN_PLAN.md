# DataFlow-Table (TableFlow Chat) 前端改进设计方案
## —— 借鉴 Manus 的交互与视觉设计

> 基于对 Manus 前端设计体系的调研 + 对本仓库 `webapp/frontend` 现有实现的完整代码审查。
> 日期：2026-11-16

---

## 一、Manus 前端设计考查结论

Manus 之所以"好用好看"，核心不是某个单点样式，而是一整套围绕 **Agent 过程透明化** 的设计系统。可提炼为五个层面：

### 1.1 布局架构：对话流 + 实时工作区的双焦点布局

这是 Manus 带火、如今已成为 Agent 产品事实标准的布局：

```
┌──────────┬───────────────────────┬───────────────────────┐
│ Sidebar  │   对话流（Chat）        │  Manus's Computer      │
│ 280px    │   用户消息 / Agent 消息  │  （实时工作区面板）       │
│ 可折叠48px│   计划清单 / 活动日志    │  浏览器/编辑器/终端视图    │
│ 任务列表  │   底部悬浮输入框         │  时间轴回放控件           │
└──────────┴───────────────────────┴───────────────────────┘
```

关键细节：

- **工作区面板有两种形态**：收起时是一个悬浮在对话流底部的 dock 条（高约 80px，含实时缩略图、脉冲状态点、计时器、步骤计数 "2/5"）；展开时占据右半屏，带工具标签（Browser / Editor / Search）、任务进度列表和大预览。
- **工作区内容跟随 Agent 行为自动切换**：Agent 在写代码就显示编辑器，在跑脚本就显示终端，在看网页就显示浏览器——用户永远知道"它现在在干什么"。
- **时间轴回放**：底部有可拖拽的 scrubber，可以回看 Agent 的每一步，带"跳到实时"按钮。这是建立信任的关键功能。

### 1.2 过程透明化（Radical Transparency）

- **计划前置**：任务开始时 Agent 先展示任务计划（内部是实时更新的 todo.md，完成项打 `[x]`），用户随时看到整体进度，而非只看到瀑布式日志。
- **工作流步骤三态**：pending（灰色圆圈描边）→ active（蓝色实心圆 + 脉冲动画）→ complete（绿色对勾，SVG 描边画入动画）。
- **活动日志带动作图标**：放大镜=搜索、地球=浏览、文档=读文件、铅笔=编辑文件——一眼可扫，不用读字。
- **思考过程可折叠**：默认收起，点击 chevron 展开缩进的推理步骤。
- **复杂度隐藏**：前端只暴露一个输入框，后端拆解几十个子任务；展示"在做什么"而非"日志打了什么"。

### 1.3 视觉语言

| 维度 | Manus 的做法 |
|---|---|
| 主题 | 深色为主：`#0F0F0F / #1A1A1A / #2A2A2A / #3A3A3A` 四级背景阶梯 |
| 强调色 | 青绿 `#00D4AA`（CTA/发送），金 `#E6A82C`（积分/徽章），蓝 `#3B82F6`（执行中状态） |
| 字体 | 无衬线正文（Inter），**Hero 标题用衬线体**（约 48px），等宽字体用于代码/文件名/URL |
| 圆角 | 8 / 12 / 16 / 24(pill) 四档；输入框是大圆角 pill 形 |
| 留白 | 内容区最大宽 ~800px，大量留白，极少用边框，阴影只做层级 |
| 消息样式 | 用户消息右对齐带浅色底 `#3A3A3A` 圆角 16px；**Agent 消息左对齐、无背景**，仅 logo 前缀——降低"框感" |

### 1.4 微交互

- 动效时长三档：100–150ms（hover）、200–250ms（下拉/弹窗）、300–400ms（页面/侧栏），统一缓动曲线。
- 标志性动画：状态点脉冲（opacity+scale+光圈扩散）、loading ring 旋转、对勾描边画入、面板 slide-up、缩略图 300ms 交叉淡入。
- 发送按钮从灰到青绿的颜色过渡作为"可发送"反馈；执行中变为方块停止按钮。

### 1.5 UX 原则（对本项目最有价值的六条）

1. **渐进披露** —— 复杂度只在需要时展开；
2. **彻底透明** —— 展示真实动作而非翻译过的日志；
3. **持续可见的进度** —— 收起也有 dock 条，进度永不消失；
4. **即时反馈** —— 每个操作都有视觉确认；
5. **时间控制** —— 可回放、可中断、可介入；
6. **优雅收尾** —— 完成态清晰 + 建议后续动作（follow-up chips）。

---

## 二、DataFlow-Table 前端现状评估

技术栈：React 18 + Vite + TypeScript，无 UI 组件库，手写 CSS（`styles.css` 约 3500 行），ECharts，SSE 流式推送。结构干净、注释质量高。

### 2.1 现有布局

```
┌──────────┬───────────────────────────────┬──────────┐
│ 会话列表  │  VisualizationPanel（数据预览/图表）│ 上传区     │
│ (左侧栏) │  ───────────────────────────── │ 文件列表   │
│          │  ChatPanel（对话流 + 输入框）     │ 结果列表   │
└──────────┴───────────────────────────────┴──────────┘
```

### 2.2 已有的好底子（不要推翻）

- **结构化过程事件已经存在且相当丰富**：`AnalysisEvent` 带 `phase`（route/prepare/inspect/compute/delegate/synthesize/complete）、`status`（started/completed/failed/needs_input…）、`elapsed_ms`、`tool_name`、`agent_id`、重试 attempt 分组——这正是 Manus 式时间轴需要的数据，**后端几乎不用改**。
- **澄清交互（needs_input）**：带选项按钮的中途确认流程，Manus 也有类似"介入"机制，这是亮点。
- **证据链（AnalysisEvidence）**：每个结论可展开查看计算代码+运行结果，**可审计性甚至超过 Manus**，应保留并强化。
- 完成后的 follow-up 建议、消息重试/删除/复制、会话持久化与断线重连、性能优化（memo + ref 镜像）都已做好。

### 2.3 与 Manus 的差距（本次要解决的问题）

| # | 问题 | 现状 | Manus 对照 |
|---|---|---|---|
| 1 | **过程展示双轨割裂** | `ProgressTrace`（正则翻译原始日志行）与 `AnalysisProcess`（结构化事件）并存，两套 `parseProgress` 还在 MessageItem 里重复了一份；fast_path/extraction/processing 走日志轨，analysis 走事件轨，体验不一致 | 单一统一的活动时间轴 |
| 2 | **没有"工作区"概念** | 数据预览面板固定压在对话流上方，图表/表格/文件分散在三处；Agent 执行时用户看不到"它在操作什么对象" | 右侧 Computer 面板，内容跟随 Agent 行为 |
| 3 | **没有任务计划视图** | 用户只能看到滚动的状态行，无法知道"总共几步、现在第几步" | todo 式计划清单 + 步骤计数 |
| 4 | **进度不持久可见** | 过程卡片随消息滚走；滚上去看旧消息就丢失当前进度 | 底部 dock 永远可见 |
| 5 | **步骤无状态图标语言** | 时间轴节点只有小圆点 + 文字 phase 徽章 | 三态图标 + 动作图标（搜索/读/写/算） |
| 6 | **输入区信息架构** | 文件选择在右侧栏勾选，与输入框分离；上传区常驻占空间 | 附件/能力入口收进输入框的 `+` 按钮，输入框 pill 化悬浮 |
| 7 | **视觉张力不足** | 浅灰底+靛蓝，干净但平淡；消息两侧都有卡片感；无深色模式 | 四级背景阶梯、Agent 消息去框、衬线 Hero、深色模式 |
| 8 | **无空状态引导** | 新会话是空白对话流 | Hero 标语 + 任务类型 pills + 示例任务 |

---

## 三、设计方案

### 3.1 布局重构：引入 "TableFlow 工作台"（最核心的一步）

把现在的"上下分割的预览面板 + 右侧文件栏"合并重组为 **Manus 式右侧工作区面板**：

```
┌────────┬──────────────────────────┬────────────────────────────┐
│ 会话栏  │  对话流                    │  工作台 TableFlow Computer   │
│ 260px  │  （max-width 760px 居中）   │  （默认 45% 宽，可拖拽分割线）   │
│ 可折叠  │                           │ ┌─ Tabs ─────────────────┐ │
│        │  [用户消息─右对齐浅底]        │ │ 数据 | 图表 | 文件 | 过程  │ │
│ 新建任务 │  [任务计划卡片 2/5]         │ ├────────────────────────┤ │
│ 会话列表 │  [Agent消息─无框左对齐]      │ │  · 表格预览(列统计)       │ │
│        │  [活动时间轴(折叠)]          │ │  · ECharts 图表          │ │
│        │                           │ │  · 上传/结果文件树        │ │
│        │ ┌───────────────────────┐ │ │  · 过程回放时间轴         │ │
│        │ │ ▣ 正在执行处理脚本  1:24 ▲│ │ └────────────────────────┘ │
│        │ └─(执行中:底部 dock 条)───┘ │                            │
│        │ ╭───────────────────────╮ │                            │
│        │ │ + │ 输入框(pill)  │ ⏎ │ │                            │
│        │ ╰───────────────────────╯ │                            │
└────────┴──────────────────────────┴────────────────────────────┘
```

要点：

1. **工作台四个 Tab**：
   - **数据**：现 `VisualizationPanel` 的表格预览（列统计、sheet 切换），升级为默认视图；
   - **图表**：图表生成器 + 历史图表画廊（现在只保留最后一张 `setCharts([chart])`，改为累积画廊）；
   - **文件**：合并现右侧栏的上传区 + 输入文件 + 结果文件（保留勾选参与对话的交互）；
   - **过程**：当前/历史 run 的完整活动时间轴 + 证据链详情（放大版，含代码/结果 tab）。
2. **自动跟随（follow mode）**：SSE 事件驱动工作台自动切 tab——`processing executing script` 时切到"过程"并显示脚本动态；`visualization done` 时切到"图表"并亮出新图；产出 artifact 时文件 tab 角标 +1。用户手动切过 tab 则暂停跟随（显示"回到实时"按钮，对应 Manus 的 jump-to-live）。
3. **可收起**：工作台整体可收至右缘窄条；对话流随之变宽居中。中间加 3px 可拖拽分割线，位置存 localStorage。
4. **右侧原文件栏取消**，上传入口移至输入框左侧 `+` 按钮（已有 `onAttachFiles` 通道，改动小）+ 全局拖拽进窗口即上传的覆盖层。

### 3.2 过程可视化统一：一条时间轴 + 一张计划卡 + 一根 dock 条

**(a) 统一活动时间轴（ActivityTimeline，替代 ProgressTrace + AnalysisProcess 两套）**

- 新建 `activityModel.ts`：把 `trace: string[]`（正则解析，作为兜底）与 `analysisEvents: AnalysisEvent[]`（首选）归一为统一的 `ActivityStep` 模型：

```ts
interface ActivityStep {
  id: string;
  kind: "plan" | "search" | "read" | "code" | "execute" | "chart" | "synthesize" | "system";
  title: string;           // "正在编写数据处理逻辑…"
  detail?: string;         // result_preview / detail
  status: "pending" | "active" | "done" | "failed" | "waiting_input";
  stage: "路由" | "取数" | "处理" | "分析" | "可视化" | "系统";
  startedAt?: number; durationMs?: number;
  attempt?: number;        // 重试分组保留
}
```

- 每个 `kind` 对应一个动作图标（Manus 活动日志模式）：🔍 route/检索、📄 读取、✏️ 生成代码、⚙️ 执行、📊 图表、✨ 综合。Icons.tsx 已有部分图标，补齐即可。
- 节点三态视觉：灰描边圆圈 → 蓝色实心+脉冲光圈（`statusPulse` keyframe）→ 绿色对勾描边画入（`checkmarkDraw`）。失败红色，`recovered` 的失败显示"已恢复"徽章（现有逻辑保留）。
- 消息内默认**只显示当前活动行 + 最近 2 条已完成步骤**（渐进披露），点击展开全量；完成后整体折叠成一行摘要："分析完成 · 标准分析 · 4 项计算 · 2 个并行任务 · 1:24"（现 AnalysisProcess 头部的 meta 统计已经做了，保留）。

**(b) 任务计划卡（PlanCard，Manus todo.md 模式）**

- Run 开始后，在 assistant 消息顶部渲染计划卡：阶段级 checklist（取数 → 处理 → 分析 → 可视化），由 router 结果生成；每项带三态图标与"3/5"进度计数。
- 数据来源：后端 router 已决定要跑哪些 stage。**建议后端小增强**：run 启动时 emit 一条 `plan` 事件 `{type:"plan", steps:[{id,title}]}`；没有也可以由前端从首批日志行推断（兜底）。

**(c) 底部进度 dock（RunDock）**

- 执行中，输入框上方悬浮一条 80px dock：脉冲状态点 + 当前步骤文案 + 阶段计数 + 计时器 + 停止按钮 + 展开箭头（点击滚回对应消息或展开工作台"过程"tab）。
- 对话流滚到任何位置它都在——解决"进度随消息滚走"问题。完成时变绿 2 秒后淡出。

**(d) 过程回放（P2，可选但出彩）**

- 所有 `ActivityStep` 带时间戳后，在工作台"过程"tab 底部加时间轴 scrubber：拖动查看任一时刻的步骤状态与当时的 result_preview，"跳到实时"按钮返回。数据已在前端内存里，纯前端即可实现。

### 3.3 视觉语言升级

保持浅色为默认（数据工具场景日间使用多），新增深色主题，两套都走 token：

```css
:root {
  /* 背景阶梯(亮) */
  --bg-0:#f7f7f8; --bg-1:#ffffff; --bg-2:#f1f2f4; --bg-3:#e8eaed;
  --accent:#0a8f78;            /* 主强调: 青绿(数据/表格语义好, 向 Manus #00D4AA 靠) */
  --accent-running:#3b82f6;    /* 执行中一律用蓝 */
  --ok:#22c55e; --err:#e05050; --warn:#e6a82c;
  --radius-sm:8px; --radius:12px; --radius-lg:16px; --radius-pill:24px;
  --t-fast:150ms ease-out; --t-med:250ms ease-out; --t-slow:350ms ease-in-out;
}
[data-theme="dark"] {
  --bg-0:#0f0f0f; --bg-1:#1a1a1a; --bg-2:#2a2a2a; --bg-3:#3a3a3a;
  --text:#ffffff; --muted:#9a9a9a; --accent:#00d4aa;
}
```

具体视觉改动：

1. **消息去框**：用户消息右对齐、`--bg-3` 底、16px 圆角、最大宽 75%；**Agent 消息去掉卡片背景**，左侧仅 logo 徽标 + 无底色正文，时间戳 hover 显示。目前双方都是全宽卡片，是"框感"最大来源。
2. **输入框 pill 化**：大圆角（20px）、悬浮投影、自动长高（min 56px）；左侧 `+`（附件）与 🧠（深度思考 toggle，现有）两个圆形图标按钮；右侧发送按钮灰→青绿过渡，执行中变方块停止。
3. **空状态 Hero**：新会话显示居中衬线标题（如"你想分析什么数据？"）+ 任务类型 pills（数据清洗 / 多表合并 / 统计分析 / 生成图表）+ 拖入文件提示。点击 pill 预填输入框模板。
4. **等宽字体语义化**：文件名、列名、代码、数值统一 `--font-mono`（变量已有，使用不彻底）。
5. **主题切换**：header 加 Light/Dark/Auto 三选，存 localStorage。现 3500 行 CSS 中硬编码色值（如滚动条 `#cdd2d9`、logo 渐变）需收敛进 token——这是深色模式的前置工程。

### 3.4 微交互清单

| 元素 | 动效 |
|---|---|
| 状态点（dock/时间轴 active 节点） | `statusPulse`：opacity 1→0.8 + box-shadow 光圈 0→8px 扩散，1.5s 循环 |
| 步骤完成 | 对勾 SVG stroke-dashoffset 24→0 画入，~300ms |
| dock 出现/消失 | `panelSlideUp` + 淡入；完成后变绿停留 2s 淡出 |
| 工作台 tab 切换 / 自动跟随 | 内容交叉淡入 250ms；自动切换时 tab 下划线滑动 |
| 发送按钮 | disabled 灰 → 可发送青绿 150ms 过渡；hover 轻微上浮 |
| 消息进入 | 新消息 fade+8px 上移进入（已有滚动动画保留） |
| 侧栏/工作台折叠 | 宽度 350ms + 内容 150ms 延迟淡入 |
| 图表出现 | 画廊新卡片 scale 0.97→1 + 青绿描边闪一次提示"新产出" |

统一约束：全部走 `--t-fast/med/slow` 三档 token；尊重 `prefers-reduced-motion`（滚动动画已做，推广到全部动效）。

### 3.5 组件改造映射表

| 现有文件 | 动作 | 说明 |
|---|---|---|
| `App.tsx` | 改 | 布局从"预览在上+聊天在下+右文件栏"改为"对话流+右工作台"；新增 workbench 状态(activeTab/follow/width) |
| `ChatPanel.tsx` | 改 | 输入框 pill 化、`+` 附件菜单、空状态 Hero、容器 max-width 760 居中 |
| `MessageItem.tsx` | 改 | 消息去框样式；删除重复的 `parseProgress`（挪进 activityModel）；挂 PlanCard/ActivityTimeline |
| `ProgressTrace.tsx` | 删 | 解析逻辑迁入 `lib/activityModel.ts` 作兜底轨 |
| `AnalysisProcess.tsx` | 重构→ `ActivityTimeline.tsx` | 保留 attempt 分组/needs_input/统计摘要，换三态图标+动作图标视觉 |
| `AnalysisEvidence.tsx` | 保留微调 | 消息内保留摘要；完整证据链在工作台"过程"tab 展示放大版 |
| `VisualizationPanel.tsx` | 拆分 | → `workbench/DataTab.tsx` + `workbench/ChartsTab.tsx`（图表改画廊累积） |
| `FileUpload.tsx` | 迁移 | → `workbench/FilesTab.tsx`，上传入口移到输入框与全局拖拽 |
| `SessionPanel.tsx` | 微调 | 执行中会话显示 loading ring（Manus 任务列表模式） |
| 新增 | `Workbench.tsx`、`RunDock.tsx`、`PlanCard.tsx`、`lib/activityModel.ts`、`ThemeToggle.tsx` | |
| `styles.css` | 重构 | 色值收敛进 token；新增 dark 主题块与 keyframes；建议按组件拆成多个 css 文件 |

### 3.6 需要后端配合的小改动（均为增量，不破坏现有协议）

1. `progress` 事件附带 `ts` 时间戳（现在前端用"步骤 N"模拟时间，回放功能需要真时间）。
2. run 启动时 emit 一条 `plan` 事件（router 决定的 stage 列表），供 PlanCard 使用。
3. processing/extraction 阶段尽量补发结构化事件（复用 `analysis_event` 的 schema，加 `stage` 字段），让日志正则轨逐步退役。
4. （可选，P2）执行脚本时流式推送 stdout 片段，工作台"过程"tab 可做终端式滚动输出——Manus "Computer" 的既视感主要来自这里。

### 3.7 四阶段事件补齐方案（基于后端代码审查的落地细节）

**架构事实**：四个阶段（extraction/processing/analysis/visualization）在 `system/orchestrator.py`
中被注册为**并列的 stage 工具**（MCP server），由 Router Agent 自由编排，非固定流水线；
另有不走 Router 的 fast_path。四阶段运行中都会触发前端过程展示，但保真度两极分化：

| 阶段 | 现状事件通道 | 保真度 |
|---|---|---|
| analysis | `progress_callback` → 结构化 `analysis_event`（`stages.py:816` 唯一取用处） | 高 |
| extraction | 仅 `logger.info` 两条（start/done，`extraction_entry.py:191`） | 低 |
| processing | 仅日志行（但内部已有结构化事件体系！） | 低 |
| visualization | 仅日志行（中间节点多，都在 `stages.py:867-996`） | 低 |

**补齐路径（按成本排序）**：

1. **第一层 —— stages.py 内双发（约 1 天，不动 SDK 内部）**
   `context["progress_callback"]` 已在所有 stage runner 可及。在 `run_extraction_stage` /
   `run_processing_stage` / `run_visualization_stage` 的 start / done / fail 处，在现有
   logger.info 旁同步 emit 结构化事件（复用 analysis_event schema + `stage` 字段）。
   visualization 的全部中间节点（loading preview / planning chart / rendering）本就写在
   stages.py 里，一并双发。

2. **第二层 —— 两个现成资产的桥接**
   - `processing/runtime/execution_events.py` 已定义
     `tableflow.processing.execution-event.v2` 结构化事件 schema，桥接到
     progress_callback 即可，无需新设计；
   - `orchestrator.py` 的 `async for message in query(...)` 循环中，Router 每次调用
     stage 工具的 `tool_use` 消息实时流过但只被 `_capture` 收集。在此循环转发事件 =
     免费获得"Router 决定调用哪个阶段"的大步骤时间轴；`RouterArtifacts.plan` 也已存在，
     正是 PlanCard 的数据源。

3. **第三层 —— extraction 内部细粒度节点**
   `extraction_entry.py` 在 SQL 生成 / 执行 / 修复等关键节点补 emit（需进 SDK 内部，
   放最后）。

完成后日志正则轨（ProgressTrace 的 parseProgress）退役为纯兜底，四个板块统一走
结构化事件轨，前端 ActivityTimeline / PlanCard / 工作台自动跟随全部有真实数据支撑。

---

## 四、实施路线图

### P0 —— 立竿见影（1~2 天工作量级）
1. 设计 token 收敛 + 消息去框 + 输入框 pill 化（纯 CSS/小改 TSX）；
2. 统一 `activityModel.ts`，删除两处重复的 `parseProgress`，ActivityTimeline 换三态图标；
3. RunDock 底部进度条；
4. 空状态 Hero + 任务 pills。

### P1 —— 结构升级（3~5 天工作量级）
5. 工作台 Workbench 四 tab 重构（迁移 Visualization/FileUpload）；
6. 自动跟随 + 角标 + "回到实时"；
7. PlanCard（后端加 plan 事件）；
8. 深色模式 + 主题切换；
9. 图表画廊累积。

### P2 —— 锦上添花
10. 过程回放 scrubber；
11. 脚本 stdout 终端视图；
12. 衬线 Hero 字体、logo 光泽动效等品牌打磨；
13. 会话列表 loading ring、搜索弹窗（⌘K）。

---

## 五、取舍说明

- **不建议直接照搬 Manus 的全黑主题为默认**：表格数据工具浅色下可读性更好，故默认浅色 + 可选深色；但背景阶梯、强调色策略完全沿用其方法论。
- **不建议引入大型 UI 库**（如 antd）：现有手写 CSS 体系完整、体积小，重构成本低于引入成本；只需补一套 token 与 keyframes。
- **证据链是本项目超越 Manus 的差异化能力**：Manus 透明在"动作"，本项目透明在"结论可验证"，设计上应把两者都做足——时间轴管动作，证据链管结论。
- 现有的 needs_input 澄清、断线重连、memo 性能优化都是高质量资产，方案全部保留。

---

## 附：调研来源

- [Manus UI/UX Design System — Complete guide (gist)](https://gist.github.com/shrisukhani/8be582bd748acf79de9c814bb557d950)
- [The New Dominant UI Design for AI Agents (emerge.haus)](https://www.emerge.haus/blog/the-new-dominant-ui-design-for-ai-agents)
- [16 AI agent UI design patterns (setproduct)](https://www.setproduct.com/blog/ai-agent-ui-design-patterns)
- [解读 Manus：AI Agent 设计的 5 个核心法则 (CSDN)](https://blog.csdn.net/sinat_37574187/article/details/146147925)
- [Manus 的调研与思考](https://blog.naaln.com/2025/03/Manus/)
- [How Manus Redefines the Universal Agent (aisharenet)](https://aisharenet.com/en/manus-pingshenmezhongban/)
- [Manus 核心功能深度拆解：Browser、Code、Design View](https://jiangren.com.au/blog/manus-guide-03-core-features)
