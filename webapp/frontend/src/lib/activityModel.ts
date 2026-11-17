/**
 * Unified activity model for the run timeline.
 *
 * Two event tracks used to coexist with duplicated parsing logic:
 *  - the structured track (`analysis_event` from the analysis stage, and the
 *    newer `stage_event` emitted by extraction/processing/visualization),
 *  - the raw-log track (`progress` lines regex-translated by ProgressTrace
 *    AND a second copy of the same parser inside MessageItem).
 *
 * This module is now the single home for both: structured events are the
 * preferred source, and the log translation lives here only as a fallback for
 * runs/phases that predate structured emission (e.g. fast_path, router).
 */
import type { AnalysisEvent } from "../types";

// ----------------------------------------------------------------------
// Unified step model
// ----------------------------------------------------------------------

export type ActivityKind =
  | "plan"
  | "search"
  | "read"
  | "code"
  | "execute"
  | "chart"
  | "synthesize"
  | "system";

export type ActivityStatus = "pending" | "active" | "done" | "failed" | "waiting_input";

export interface ActivityStep {
  id: string;
  kind: ActivityKind;
  /** User-facing one-liner, e.g. "正在编写数据处理逻辑…" */
  title: string;
  detail?: string;
  status: ActivityStatus;
  /** User-facing stage label, e.g. "取数" / "处理" / "分析". */
  stageLabel: string;
  elapsedMs?: number;
}

// ----------------------------------------------------------------------
// Shared label maps (used by the timeline component)
// ----------------------------------------------------------------------

export const routeLabels: Record<string, string> = {
  direct: "快速分析",
  focused: "标准分析",
  deep: "扩展分析",
  quick: "快速分析",
  standard: "标准分析",
  expanded: "扩展分析",
};

export const phaseLabels: Record<string, string> = {
  route: "分流",
  prepare: "准备",
  inspect: "读取",
  compute: "计算",
  delegate: "并行",
  recover: "恢复",
  synthesize: "回答",
  needs_input: "确认",
  start: "启动",
  complete: "交付",
};

/** Stage identifiers carried by `stage_event` → user-facing labels. */
export const stageLabels: Record<string, string> = {
  extraction: "取数",
  processing: "处理",
  analysis: "分析",
  visualization: "可视化",
};

/** Badge text for one structured event: stage name wins over phase name. */
export function eventBadge(event: AnalysisEvent): string {
  if (event.stage) return stageLabels[event.stage] ?? event.stage;
  return phaseLabels[event.phase] ?? event.phase;
}

/** Icon-kind classification for a structured event. */
export function eventKind(event: AnalysisEvent): ActivityKind {
  if (event.stage === "extraction") return "search";
  if (event.stage === "processing") return "execute";
  if (event.stage === "visualization") return "chart";
  switch (event.phase) {
    case "route":
      return "plan";
    case "prepare":
    case "inspect":
      return "read";
    case "compute":
    case "delegate":
      return "execute";
    case "synthesize":
    case "complete":
      return "synthesize";
    default:
      return "system";
  }
}

export function formatElapsed(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, "0")}`;
}

// ----------------------------------------------------------------------
// Fallback track: translate raw progress-log lines
// ----------------------------------------------------------------------

/** Map a raw progress log line to a user-friendly Chinese status.
 *
 * Matches actual SDK log patterns; lines that don't match return null and are
 * filtered out. Generic "stage X done" lines from stage_tools are skipped to
 * avoid duplicates with module-level done logs.
 */
export function parseProgressLine(line: string): string | null {
  if (!line) return null;
  const l = line.toLowerCase();

  // --- Fast path (lightweight model-generated quick operations) ---
  if (l.includes("fast_path start")) return "正在快速处理…";
  if (l.includes("fast_path visualization start")) return "正在生成图表…";
  if (l.includes("fast_path visualization done")) return "图表生成完成";
  if (l.includes("fast_path generating code")) return "正在生成处理脚本…";
  if (l.includes("fast_path executing script")) return "正在执行处理…";
  if (l.includes("fast_path done")) return "快速处理完成";
  if (l.includes("fast_path fell back to router")) return "已转交路由处理";

  // --- Router ---
  if (l.includes("router start")) return "正在分析任务…";

  // --- Extraction ---
  if (l.includes("extraction start:")) return "正在提取数据…";

  // --- Processing (multi-phase) ---
  if (l.includes("processing start:")) return "正在启动处理流程…";
  if (l.includes("processing attempt") && l.includes("generating code")) return "正在编写数据处理逻辑…";
  if (l.includes("processing attempt") && l.includes("reviewing code")) return "正在验证处理安全性…";
  if (l.includes("processing attempt") && l.includes("executing script")) return "正在处理数据…";
  if (l.includes("processing attempt") && l.includes("replaying")) return "正在优化处理方案…";
  if (l.includes("processing attempt") && l.includes("result:")) return "处理方案准备完成";
  if (l.includes("processing done:")) return "数据处理完成";
  if (l.includes("first parse failed") && l.includes("repair_prompt")) return "正在完善分析结果…";
  if (l.includes("first parse failed") && l.includes("repair")) return "正在优化处理方案…";

  // --- Analysis (multi-phase) ---
  if (l.includes("analysis start:")) return "正在加载分析数据…";
  if (l.includes("analysis generating report")) return "正在生成分析报告…";
  if (l.includes("analysis done:")) return "数据分析完成";

  // --- Visualization (multi-phase) ---
  if (l.includes("visualization start:")) return "正在启动可视化…";
  if (l.includes("visualization loading preview")) return "正在加载表格预览…";
  if (l.includes("visualization preview loaded")) return "表格预览加载完成";
  if (l.includes("visualization planning chart")) return "正在规划图表方案…";
  if (l.includes("visualization rendering chart")) return "正在生成图表…";
  if (l.includes("visualization recommend_only")) return "图表方案已生成";
  if (l.includes("visualization done:")) return "图表生成完成";
  if (l.includes("falling back to rule visualization")) return "正在生成图表…";

  // --- Extraction done (keep after processing rules to avoid false match) ---
  if (l.includes("extraction done:")) return "数据提取完成";

  // --- System events ---
  if (l.includes("cancelled")) return "任务已中断";
  if (l.includes("started local") && l.includes("proxy")) return "正在连接本地服务…";

  // Skip generic stage_tools logs to avoid duplicates
  if (l.startsWith("stage ") && l.includes("done")) return null;

  return null;
}

/** Derive the user-facing stage label from a raw log line. */
function stageLabelFromLine(line: string): string {
  const l = line.toLowerCase();
  if (l.includes("fast_path")) return "快处理";
  if (l.includes("router")) return "路由";
  if (l.includes("extraction")) return "取数";
  if (l.includes("processing")) return "处理";
  if (l.includes("analysis")) return "分析";
  if (l.includes("visualization")) return "可视化";
  return "系统";
}

function kindFromLine(line: string): ActivityKind {
  const l = line.toLowerCase();
  if (l.includes("generating code") || l.includes("reviewing code")) return "code";
  if (l.includes("visualization") || l.includes("chart")) return "chart";
  if (l.includes("extraction")) return "search";
  if (l.includes("executing") || l.includes("processing")) return "execute";
  if (l.includes("router")) return "plan";
  if (l.includes("analysis")) return "synthesize";
  return "system";
}

/**
 * Convert raw trace lines into unified fallback steps.
 *
 * Only lines that translate to a known status survive. The last step is
 * "active" while the run is still going; everything before it is "done".
 * Consecutive duplicate titles collapse into one step.
 */
export function traceToSteps(trace: string[], running: boolean): ActivityStep[] {
  const steps: ActivityStep[] = [];
  trace.forEach((line, index) => {
    const title = parseProgressLine(line);
    if (!title) return;
    const previous = steps[steps.length - 1];
    if (previous && previous.title === title) return;
    steps.push({
      id: `trace-${index}`,
      kind: kindFromLine(line),
      title,
      status: "done",
      stageLabel: stageLabelFromLine(line),
    });
  });
  if (running && steps.length > 0) {
    steps[steps.length - 1] = { ...steps[steps.length - 1], status: "active" };
  }
  return steps;
}

/** Pick the most recent meaningful status text from raw trace lines. */
export function latestTraceStatus(trace: string[]): string {
  for (let i = trace.length - 1; i >= 0; i--) {
    const status = parseProgressLine(trace[i]);
    if (status) return status;
  }
  return "正在思考…";
}
