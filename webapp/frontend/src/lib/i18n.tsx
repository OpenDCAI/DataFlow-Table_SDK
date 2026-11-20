/**
 * Lightweight i18n for the TableFlow web UI.
 *
 * Design notes:
 * - No dependency: a flat key→string catalog plus `{placeholder}` interpolation
 *   covers everything this UI needs, and keeps the bundle unchanged in size.
 * - Language lives in a React context so every component re-renders on switch.
 *   First visit follows the browser language; any manual choice is remembered
 *   in localStorage and wins from then on.
 * - Backend-driven text (stage/router lifecycle events) is translated through
 *   the same catalog via the `message_key` each event carries; the Chinese
 *   `title` the backend also sends stays as the fallback for older events.
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

export type Lang = "zh" | "en";

export type TranslateParams = Record<string, string | number>;
export type Translate = (key: string, params?: TranslateParams) => string;

const STORAGE_KEY = "tableflow.lang";

const zh: Record<string, string> = {
  // ---- shared ----
  "common.collapse": "收起",
  "common.expand": "展开",
  "common.copy": "复制",
  "common.copied": "已复制",
  "common.delete": "删除",
  "common.cancel": "取消",
  "common.undo": "撤销",
  "common.preview": "预览",
  "common.open": "打开",
  "common.download": "下载",
  "common.close": "关闭",
  "common.zoomIn": "放大",
  "common.zoomOut": "缩小",
  "common.resetZoom": "重置缩放",
  "common.downloadImage": "下载图片",

  // ---- app chrome ----
  "app.backendUnreachable": "无法连接后端：{error}",
  "app.backendHint": "请确认已启动",
  "app.initializing": "正在初始化会话…",
  "app.exportChat": "导出对话",
  "app.exportChatTip": "将当前对话导出为 Markdown 文件",
  "app.exportResults": "导出结果",
  "app.exportResultsTip": "打包下载所有结果文件 (ZIP)",
  "app.collapseSessions": "折叠会话栏",
  "app.expandSessions": "展开会话栏",
  "app.expandPreview": "展开数据预览",
  "app.collapseFiles": "折叠文件栏",
  "app.expandFiles": "展开文件栏",
  "app.uploading": "上传中…",
  "app.dropHint": "拖拽文件到此处，或点击选择",
  "app.language": "语言",
  "app.switchToEnglish": "Switch to English",
  "app.switchToChinese": "切换为中文",

  // ---- markdown export ----
  "export.title": "# TableFlow 对话记录",
  "export.user": "用户",
  "export.assistant": "助手",
  "export.attachments": "附件",
  "export.error": "错误",
  "export.cancelled": "已取消",
  "export.noText": "_(无文本输出)_",
  "export.artifacts": "**产物:**",

  // ---- chat panel ----
  "chat.heroTitle": "用自然语言处理你的数据",
  "chat.heroSub":
    "上传文件后，描述你想做的事。TableFlow 会自动清洗、分析、可视化并生成报告。",
  "chat.backToBottom": "回到底部",
  "chat.dropHint": "松开以附加文件",
  "chat.placeholder": "描述你的数据处理任务…（Enter 发送，Shift+Enter 换行）",
  "chat.enterModeTipEnter": "当前：Enter 发送。点击切换为 Cmd+Enter 发送",
  "chat.enterModeTipCmd": "当前：Cmd+Enter 发送。点击切换为 Enter 发送",
  "chat.enterSend": "Enter 发送",
  "chat.cmdSend": "⌘↵ 发送",
  "chat.deepThinking": "深度思考",
  "chat.deepThinkingTip":
    "深度思考：强制使用专业处理流程（不直接用简单脚本处理），适合复杂任务",
  "chat.stop": "停止",
  "chat.stopTip": "停止当前任务",
  "chat.send": "发送",
  "chat.sendEnter": "发送（Enter）",
  "chat.sendCmd": "发送（⌘Enter）",

  // ---- sessions ----
  "session.title": "会话",
  "session.new": "新建会话",
  "session.waitBusy": "请等待当前任务完成",
  "session.empty": "暂无会话",
  "session.current": "当前会话",
  "session.switch": "切换到此会话",
  "session.deleteTip": "删除会话（含其文件与结果）",
  "session.untitled": "新会话",

  // ---- files ----
  "files.uploadTitle": "上传文件",
  "files.selectedCount": "已选 {count} 个文件参与处理",
  "files.selectAll": "全选（用于本次处理）",
  "files.empty": "暂无文件",
  "files.resultsTitle": "结果文件（可继续处理）",
  "files.deleteFailed": "删除失败，请重试",
  "files.deleted": "已删除 {name}",

  // ---- artifacts ----
  "artifacts.title": "处理结果",
  "artifacts.report": "分析报告 (report.md)",
  "artifacts.dims": " · {rows} 行 × {cols} 列",
  "artifacts.empty": "空结果",
  "chart.downloadImage": "下载为图片",

  // ---- message ----
  "message.you": "你",
  "message.retry": "重试",
  "message.retryTip": "重新生成回复",
  "message.deleteRoundTip": "删除这一轮对话",
  "message.deleteAnswer": "删除回答",
  "message.error": "出错了：{error}",
  "message.cancelled": "已中断",
  "message.doneWithFiles": "已完成，结果文件如下：",
  "message.processingTip": "状态：{status}　耗时：{elapsed}　点击下方查看详细日志",

  // ---- plan card ----
  "plan.title": "任务计划",
  "plan.revised": "已修订",
  "plan.direct": "直接处理",
  "plan.deliver": "交付",

  // ---- activity timeline ----
  "timeline.stageGroup": "{stage}阶段",
  "timeline.analysisTask": "分析任务 {index}",
  "timeline.runDone": "执行过程已完成",
  "timeline.runIncomplete": "执行暂未完成",
  "timeline.analysisDone": "分析过程已完成",
  "timeline.analysisIncomplete": "分析暂未完成",
  "timeline.needsInput": "需要你确认一个分析口径",
  "timeline.viewProcess": "查看过程",
  "timeline.stepCount": "{count} 个步骤",
  "timeline.calcCount": "{count} 项关键计算",
  "timeline.agentCount": "{count} 个并行任务",
  "timeline.attemptCount": "{count} 次内部尝试",
  "timeline.attemptLabel": "第 {index} 次处理",
  "timeline.recovered": " · 已恢复",
  "timeline.freeTextHint": "也可以直接在输入框里补充你希望采用的指标或口径。",

  // ---- evidence ----
  "evidence.currentData": "当前数据",
  "evidence.whatItDoes": "这段计算在做什么",
  "evidence.detailsAria": "证据详情",
  "evidence.result": "运行结果",
  "evidence.code": "复现代码",
  "evidence.reproHint":
    "代码使用相同字段、筛选和聚合口径；将文件放到代码所在目录即可复核。",
  "evidence.verifiable": "可核验依据",
  "evidence.verifiableSub": "默认收起 · 展开后查看分析逻辑、代码和运行结果",
  "evidence.traceCount": "{count} 条计算轨迹",
  "evidence.overallLogic": "整体分析逻辑",
  "evidence.viewFullPath": "查看完整分析路径",
  "evidence.expandEvidence": "展开依据",
  "evidence.codeAndResult": "代码与结果",
  "evidence.followUp": "继续探索",

  // ---- visualization panel ----
  "viz.previewTitle": "数据预览",
  "viz.previewHint": "点击左侧文件或结果文件旁边的预览按钮查看内容。",
  "viz.rows": "{count} 行",
  "viz.cols": "{count} 列",
  "viz.truncated": "仅显示前 {count} 行",
  "viz.jsonStructure": "JSON 结构",
  "viz.path": "路径",
  "viz.type": "类型",
  "viz.sizeSample": "大小/示例",
  "viz.sample": "样例",
  "viz.sampleRows": "样例行",
  "viz.noSample": "没有可展示的表格样例。",
  "viz.quickChart": "初步可视化",
  "viz.chartType": "图表类型",
  "viz.xAxis": "X 轴 / 分类",
  "viz.yAxis": "Y 轴 / 数值",
  "viz.auto": "自动",
  "viz.chartTitle": "标题",
  "viz.titlePlaceholder": "留空则自动生成",
  "viz.limit": "条数",
  "viz.generate": "生成图表",
  "viz.chartPreview": "图表预览",
  "chartType.bar": "柱状图",
  "chartType.line": "折线图",
  "chartType.scatter": "散点图",
  "chartType.histogram": "直方图",

  // ---- toast ----
  "toast.aria": "通知",

  // ---- workbench ----
  "workbench.data": "数据",
  "workbench.code": "代码",
  "workbench.files": "文件",
  "workbench.backToLive": "回到实时",
  "workbench.backToLiveTip": "跟随 Agent 当前正在执行的步骤",
  "code.empty": "本次任务还没有生成代码。当 Agent 编写处理脚本或 SQL 时，会实时显示在这里。",
  "code.output": "运行输出",
  "code.outputFailed": "运行出错",
  "code.savedScript": "重新运行了已保存的脚本：{path}",

  // ---- stage / phase / route labels ----
  "stage.router": "路由",
  "stage.extraction": "取数",
  "stage.processing": "处理",
  "stage.analysis": "分析",
  "stage.visualization": "可视化",
  "stage.fastPath": "快处理",
  "stage.system": "系统",
  "phase.route": "分流",
  "phase.prepare": "准备",
  "phase.inspect": "读取",
  "phase.compute": "计算",
  "phase.delegate": "并行",
  "phase.recover": "恢复",
  "phase.synthesize": "回答",
  "phase.needs_input": "确认",
  "phase.start": "启动",
  "phase.complete": "交付",
  "phase.progress": "进行",
  "route.direct": "快速分析",
  "route.focused": "标准分析",
  "route.deep": "扩展分析",
  "route.quick": "快速分析",
  "route.standard": "标准分析",
  "route.expanded": "扩展分析",

  // ---- backend lifecycle events (message_key) ----
  "event.extraction.start": "正在提取数据…",
  "event.extraction.done": "数据提取完成",
  "event.extraction.failed": "数据提取失败",
  "event.processing.start": "正在处理数据…",
  "event.processing.done": "数据处理完成",
  "event.processing.failed": "数据处理失败",
  "event.visualization.start": "正在生成图表…",
  "event.visualization.done": "图表生成完成",
  "event.visualization.failed": "图表生成失败",
  "event.visualization.recommendOnly": "已返回图表建议",
  "event.visualization.loadingPreview": "正在加载表格预览…",
  "event.visualization.planning": "正在规划图表方案…",
  "event.visualization.rendering": "正在渲染图表…",
  "event.tool.run_python": "正在运行 Python 处理数据…",
  "event.tool.shell": "正在执行命令…",
  "event.tool.view_xlsx": "正在查看工作簿…",
  "event.tool.table_native": "正在操作工作簿…",
  "event.tool.table_observe": "正在检查表格数据…",
  "event.tool.submit": "正在提交处理结果…",
  "event.router.bash": "正在执行命令…",
  "event.router.read": "正在读取文件…",
  "event.router.write": "正在写入文件…",
  "event.router.edit": "正在编辑文件…",
  "eventDetail.rows": "提取到 {rows} 行数据",
  "eventDetail.outputDir": "输出目录：{name}",
  "eventDetail.chartType": "图表类型：{type}",
  "eventDetail.ambiguous": "请求不够明确，返回推荐方案待确认",

  // ---- raw-log fallback track ----
  "log.thinking": "正在思考…",
  "log.fastPathStart": "正在快速处理…",
  "log.fastPathVizStart": "正在生成图表…",
  "log.fastPathVizDone": "图表生成完成",
  "log.fastPathGenerating": "正在生成处理脚本…",
  "log.fastPathExecuting": "正在执行处理…",
  "log.fastPathDone": "快速处理完成",
  "log.fastPathFellBack": "已转交路由处理",
  "log.routerStart": "正在分析任务…",
  "log.extractionStart": "正在提取数据…",
  "log.extractionDone": "数据提取完成",
  "log.processingStart": "正在启动处理流程…",
  "log.processingGenerating": "正在编写数据处理逻辑…",
  "log.processingReviewing": "正在验证处理安全性…",
  "log.processingExecuting": "正在处理数据…",
  "log.processingReplaying": "正在优化处理方案…",
  "log.processingResult": "处理方案准备完成",
  "log.processingDone": "数据处理完成",
  "log.analysisStart": "正在加载分析数据…",
  "log.analysisReport": "正在生成分析报告…",
  "log.analysisDone": "数据分析完成",
  "log.analysisRepair": "正在完善分析结果…",
  "log.vizStart": "正在启动可视化…",
  "log.vizLoadingPreview": "正在加载表格预览…",
  "log.vizPreviewLoaded": "表格预览加载完成",
  "log.vizPlanning": "正在规划图表方案…",
  "log.vizRendering": "正在生成图表…",
  "log.vizRecommendOnly": "图表方案已生成",
  "log.vizDone": "图表生成完成",
  "log.cancelled": "任务已中断",
  "log.proxyStart": "正在连接本地服务…",
};

const en: Record<string, string> = {
  // ---- shared ----
  "common.collapse": "Collapse",
  "common.expand": "Expand",
  "common.copy": "Copy",
  "common.copied": "Copied",
  "common.delete": "Delete",
  "common.cancel": "Cancel",
  "common.undo": "Undo",
  "common.preview": "Preview",
  "common.open": "Open",
  "common.download": "Download",
  "common.close": "Close",
  "common.zoomIn": "Zoom in",
  "common.zoomOut": "Zoom out",
  "common.resetZoom": "Reset zoom",
  "common.downloadImage": "Download image",

  // ---- app chrome ----
  "app.backendUnreachable": "Cannot reach the backend: {error}",
  "app.backendHint": "Make sure you have started",
  "app.initializing": "Starting a session…",
  "app.exportChat": "Export chat",
  "app.exportChatTip": "Export this conversation as a Markdown file",
  "app.exportResults": "Export results",
  "app.exportResultsTip": "Download all result files as a ZIP",
  "app.collapseSessions": "Collapse sessions",
  "app.expandSessions": "Expand sessions",
  "app.expandPreview": "Expand data preview",
  "app.collapseFiles": "Collapse files",
  "app.expandFiles": "Expand files",
  "app.uploading": "Uploading…",
  "app.dropHint": "Drop files here, or click to choose",
  "app.language": "Language",
  "app.switchToEnglish": "Switch to English",
  "app.switchToChinese": "切换为中文",

  // ---- markdown export ----
  "export.title": "# TableFlow conversation",
  "export.user": "User",
  "export.assistant": "Assistant",
  "export.attachments": "Attachments",
  "export.error": "Error",
  "export.cancelled": "Cancelled",
  "export.noText": "_(no text output)_",
  "export.artifacts": "**Artifacts:**",

  // ---- chat panel ----
  "chat.heroTitle": "Work with your data in plain language",
  "chat.heroSub":
    "Upload your files, then describe what you want. TableFlow cleans, analyzes, visualizes and reports on them for you.",
  "chat.backToBottom": "Back to bottom",
  "chat.dropHint": "Release to attach files",
  "chat.placeholder":
    "Describe your data task… (Enter to send, Shift+Enter for a new line)",
  "chat.enterModeTipEnter": "Now: Enter sends. Click to switch to Cmd+Enter",
  "chat.enterModeTipCmd": "Now: Cmd+Enter sends. Click to switch to Enter",
  "chat.enterSend": "Enter to send",
  "chat.cmdSend": "⌘↵ to send",
  "chat.deepThinking": "Deep thinking",
  "chat.deepThinkingTip":
    "Deep thinking: always route through the full stage pipeline instead of a quick script — best for complex tasks",
  "chat.stop": "Stop",
  "chat.stopTip": "Stop the current task",
  "chat.send": "Send",
  "chat.sendEnter": "Send (Enter)",
  "chat.sendCmd": "Send (⌘Enter)",

  // ---- sessions ----
  "session.title": "Sessions",
  "session.new": "New session",
  "session.waitBusy": "Wait for the current task to finish",
  "session.empty": "No sessions yet",
  "session.current": "Current session",
  "session.switch": "Switch to this session",
  "session.deleteTip": "Delete session (including its files and results)",
  "session.untitled": "New session",

  // ---- files ----
  "files.uploadTitle": "Files",
  "files.selectedCount": "{count} file(s) selected for this task",
  "files.selectAll": "Select all (for this task)",
  "files.empty": "No files yet",
  "files.resultsTitle": "Results (can be processed further)",
  "files.deleteFailed": "Delete failed, please try again",
  "files.deleted": "Deleted {name}",

  // ---- artifacts ----
  "artifacts.title": "Results",
  "artifacts.report": "Analysis report (report.md)",
  "artifacts.dims": " · {rows} rows × {cols} cols",
  "artifacts.empty": "Empty result",
  "chart.downloadImage": "Download as image",

  // ---- message ----
  "message.you": "You",
  "message.retry": "Retry",
  "message.retryTip": "Regenerate this reply",
  "message.deleteRoundTip": "Delete this exchange",
  "message.deleteAnswer": "Delete reply",
  "message.error": "Something went wrong: {error}",
  "message.cancelled": "Stopped",
  "message.doneWithFiles": "Done. Result files:",
  "message.processingTip":
    "Status: {status}　Elapsed: {elapsed}　Click below for the detailed log",

  // ---- plan card ----
  "plan.title": "Task plan",
  "plan.revised": "Revised",
  "plan.direct": "Direct",
  "plan.deliver": "Deliver",

  // ---- activity timeline ----
  "timeline.stageGroup": "{stage} stage",
  "timeline.analysisTask": "Analysis task {index}",
  "timeline.runDone": "Run complete",
  "timeline.runIncomplete": "Run did not finish",
  "timeline.analysisDone": "Analysis complete",
  "timeline.analysisIncomplete": "Analysis did not finish",
  "timeline.needsInput": "Needs your decision on one definition",
  "timeline.viewProcess": "View process",
  "timeline.stepCount": "{count} steps",
  "timeline.calcCount": "{count} key calculations",
  "timeline.agentCount": "{count} parallel tasks",
  "timeline.attemptCount": "{count} internal attempts",
  "timeline.attemptLabel": "Attempt {index}",
  "timeline.recovered": " · recovered",
  "timeline.freeTextHint":
    "You can also just type the metric or definition you want in the box below.",

  // ---- evidence ----
  "evidence.currentData": "current data",
  "evidence.whatItDoes": "What this calculation does",
  "evidence.detailsAria": "Evidence details",
  "evidence.result": "Output",
  "evidence.code": "Reproducible code",
  "evidence.reproHint":
    "The code uses the same fields, filters and aggregation; drop the file next to it to re-check.",
  "evidence.verifiable": "Verifiable evidence",
  "evidence.verifiableSub":
    "Collapsed by default · expand for the reasoning, code and output",
  "evidence.traceCount": "{count} calculation traces",
  "evidence.overallLogic": "Overall reasoning",
  "evidence.viewFullPath": "View the full analysis path",
  "evidence.expandEvidence": "Show evidence",
  "evidence.codeAndResult": "Code & output",
  "evidence.followUp": "Explore further",

  // ---- visualization panel ----
  "viz.previewTitle": "Data preview",
  "viz.previewHint":
    "Click the preview button next to a file or result on the left to see it here.",
  "viz.rows": "{count} rows",
  "viz.cols": "{count} cols",
  "viz.truncated": "Showing the first {count} rows",
  "viz.jsonStructure": "JSON structure",
  "viz.path": "Path",
  "viz.type": "Type",
  "viz.sizeSample": "Size / sample",
  "viz.sample": "Sample",
  "viz.sampleRows": "Sample rows",
  "viz.noSample": "No tabular sample to show.",
  "viz.quickChart": "Quick chart",
  "viz.chartType": "Chart type",
  "viz.xAxis": "X axis / category",
  "viz.yAxis": "Y axis / value",
  "viz.auto": "Auto",
  "viz.chartTitle": "Title",
  "viz.titlePlaceholder": "Leave blank to generate one",
  "viz.limit": "Limit",
  "viz.generate": "Create chart",
  "viz.chartPreview": "Chart preview",
  "chartType.bar": "Bar",
  "chartType.line": "Line",
  "chartType.scatter": "Scatter",
  "chartType.histogram": "Histogram",

  // ---- toast ----
  "toast.aria": "Notifications",

  // ---- workbench ----
  "workbench.data": "Data",
  "workbench.code": "Code",
  "workbench.files": "Files",
  "workbench.backToLive": "Back to live",
  "workbench.backToLiveTip": "Follow the step the agent is running now",
  "code.empty":
    "No code yet for this task. When the agent writes a processing script or SQL, it appears here as it runs.",
  "code.output": "Output",
  "code.outputFailed": "Failed",
  "code.savedScript": "Re-ran the saved script: {path}",

  // ---- stage / phase / route labels ----
  "stage.router": "Router",
  "stage.extraction": "Extract",
  "stage.processing": "Process",
  "stage.analysis": "Analyze",
  "stage.visualization": "Visualize",
  "stage.fastPath": "Quick",
  "stage.system": "System",
  "phase.route": "Route",
  "phase.prepare": "Prepare",
  "phase.inspect": "Inspect",
  "phase.compute": "Compute",
  "phase.delegate": "Parallel",
  "phase.recover": "Recover",
  "phase.synthesize": "Answer",
  "phase.needs_input": "Confirm",
  "phase.start": "Start",
  "phase.complete": "Deliver",
  "phase.progress": "Running",
  "route.direct": "Quick analysis",
  "route.focused": "Standard analysis",
  "route.deep": "Extended analysis",
  "route.quick": "Quick analysis",
  "route.standard": "Standard analysis",
  "route.expanded": "Extended analysis",

  // ---- backend lifecycle events (message_key) ----
  "event.extraction.start": "Extracting data…",
  "event.extraction.done": "Extraction complete",
  "event.extraction.failed": "Extraction failed",
  "event.processing.start": "Processing data…",
  "event.processing.done": "Processing complete",
  "event.processing.failed": "Processing failed",
  "event.visualization.start": "Building the chart…",
  "event.visualization.done": "Chart ready",
  "event.visualization.failed": "Chart failed",
  "event.visualization.recommendOnly": "Chart suggestions returned",
  "event.visualization.loadingPreview": "Loading the table preview…",
  "event.visualization.planning": "Planning the chart…",
  "event.visualization.rendering": "Rendering the chart…",
  "event.tool.run_python": "Running Python on the data…",
  "event.tool.shell": "Running a command…",
  "event.tool.view_xlsx": "Inspecting the workbook…",
  "event.tool.table_native": "Editing the workbook…",
  "event.tool.table_observe": "Checking the table data…",
  "event.tool.submit": "Submitting the result…",
  "event.router.bash": "Running a command…",
  "event.router.read": "Reading a file…",
  "event.router.write": "Writing a file…",
  "event.router.edit": "Editing a file…",
  "eventDetail.rows": "{rows} rows extracted",
  "eventDetail.outputDir": "Output folder: {name}",
  "eventDetail.chartType": "Chart type: {type}",
  "eventDetail.ambiguous":
    "The request was ambiguous; suggestions returned for confirmation",

  // ---- raw-log fallback track ----
  "log.thinking": "Thinking…",
  "log.fastPathStart": "Quick processing…",
  "log.fastPathVizStart": "Building the chart…",
  "log.fastPathVizDone": "Chart ready",
  "log.fastPathGenerating": "Writing the script…",
  "log.fastPathExecuting": "Running the script…",
  "log.fastPathDone": "Quick processing complete",
  "log.fastPathFellBack": "Handed over to the router",
  "log.routerStart": "Working out the task…",
  "log.extractionStart": "Extracting data…",
  "log.extractionDone": "Extraction complete",
  "log.processingStart": "Starting the processing run…",
  "log.processingGenerating": "Writing the processing logic…",
  "log.processingReviewing": "Checking the script is safe…",
  "log.processingExecuting": "Processing the data…",
  "log.processingReplaying": "Refining the approach…",
  "log.processingResult": "Approach ready",
  "log.processingDone": "Processing complete",
  "log.analysisStart": "Loading the data to analyze…",
  "log.analysisReport": "Writing the analysis report…",
  "log.analysisDone": "Analysis complete",
  "log.analysisRepair": "Polishing the analysis…",
  "log.vizStart": "Starting visualization…",
  "log.vizLoadingPreview": "Loading the table preview…",
  "log.vizPreviewLoaded": "Table preview loaded",
  "log.vizPlanning": "Planning the chart…",
  "log.vizRendering": "Building the chart…",
  "log.vizRecommendOnly": "Chart suggestions ready",
  "log.vizDone": "Chart ready",
  "log.cancelled": "Task stopped",
  "log.proxyStart": "Connecting to the local service…",
};

const CATALOG: Record<Lang, Record<string, string>> = { zh, en };

function interpolate(template: string, params?: TranslateParams): string {
  if (!params) return template;
  return template.replace(/\{(\w+)\}/g, (match, name: string) =>
    name in params ? String(params[name]) : match
  );
}

/** Translate `key` for `lang`; falls back to zh, then to the key itself. */
export function translate(
  lang: Lang,
  key: string,
  params?: TranslateParams
): string {
  const template = CATALOG[lang][key] ?? CATALOG.zh[key];
  if (template === undefined) return key;
  return interpolate(template, params);
}

/** Whether the catalog knows this key at all (used for backend message_keys). */
export function hasKey(key: string): boolean {
  return key in CATALOG.zh || key in CATALOG.en;
}

function detectLang(): Lang {
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    if (saved === "zh" || saved === "en") return saved;
  } catch {
    // localStorage can be unavailable (private mode); fall through to browser.
  }
  const nav =
    typeof navigator !== "undefined"
      ? navigator.language || (navigator.languages && navigator.languages[0])
      : "";
  return (nav ?? "").toLowerCase().startsWith("zh") ? "zh" : "en";
}

interface I18nValue {
  lang: Lang;
  setLang: (lang: Lang) => void;
  t: Translate;
}

// The default keeps `useI18n()` usable (and SSR-safe) outside a provider.
const I18nContext = createContext<I18nValue>({
  lang: "zh",
  setLang: () => undefined,
  t: (key, params) => translate("zh", key, params),
});

export function LanguageProvider({
  children,
  initialLang,
}: {
  children: ReactNode;
  /** Forces a language (used by tests and static rendering). */
  initialLang?: Lang;
}) {
  const [lang, setLangState] = useState<Lang>(() => initialLang ?? detectLang());

  const setLang = useCallback((next: Lang) => {
    setLangState(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // Persisting is best-effort; the session still switches.
    }
  }, []);

  useEffect(() => {
    if (typeof document !== "undefined") {
      document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    }
  }, [lang]);

  const value = useMemo<I18nValue>(
    () => ({
      lang,
      setLang,
      t: (key, params) => translate(lang, key, params),
    }),
    [lang, setLang]
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nValue {
  return useContext(I18nContext);
}

/** Convenience hook for components that only need `t`. */
export function useT(): Translate {
  return useContext(I18nContext).t;
}
