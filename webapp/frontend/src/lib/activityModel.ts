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
 *
 * Localization: nothing here returns display text. Every label resolves to an
 * i18n *key*, and callers render it with `t()` from lib/i18n, so the timeline
 * follows the user's language choice. Backend events carry their own
 * `message_key`; when it is missing or unknown we fall back to the literal
 * (Chinese) title the backend also sends.
 */
import type { AnalysisEvent } from "../types";
import { hasKey, type Translate } from "./i18n";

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
  /** i18n key for the user-facing one-liner, e.g. "log.processingExecuting". */
  titleKey: string;
  detail?: string;
  status: ActivityStatus;
  /** i18n key for the stage label, e.g. "stage.extraction". */
  stageLabelKey: string;
  elapsedMs?: number;
}

// ----------------------------------------------------------------------
// Label keys (resolved by the caller through `t`)
// ----------------------------------------------------------------------

const ROUTE_KEYS: Record<string, string> = {
  direct: "route.direct",
  focused: "route.focused",
  deep: "route.deep",
  quick: "route.quick",
  standard: "route.standard",
  expanded: "route.expanded",
};

const PHASE_KEYS: Record<string, string> = {
  route: "phase.route",
  prepare: "phase.prepare",
  inspect: "phase.inspect",
  compute: "phase.compute",
  delegate: "phase.delegate",
  recover: "phase.recover",
  synthesize: "phase.synthesize",
  needs_input: "phase.needs_input",
  start: "phase.start",
  complete: "phase.complete",
  progress: "phase.progress",
};

const STAGE_KEYS: Record<string, string> = {
  router: "stage.router",
  extraction: "stage.extraction",
  processing: "stage.processing",
  analysis: "stage.analysis",
  visualization: "stage.visualization",
};

/** Translated route label, or the raw value when it is not a known route. */
export function routeLabel(route: string | undefined, t: Translate): string {
  if (!route) return "";
  const key = ROUTE_KEYS[route];
  return key ? t(key) : route;
}

/** Translated stage label, or the raw stage id when unknown. */
export function stageLabel(stage: string | undefined, t: Translate): string {
  if (!stage) return "";
  const key = STAGE_KEYS[stage];
  return key ? t(key) : stage;
}

/** Badge text for one structured event: stage name wins over phase name. */
export function eventBadge(event: AnalysisEvent, t: Translate): string {
  if (event.stage) return stageLabel(event.stage, t);
  const key = PHASE_KEYS[event.phase];
  return key ? t(key) : event.phase;
}

/** Event title: prefer the backend's stable key, fall back to its literal. */
export function eventTitle(event: AnalysisEvent, t: Translate): string {
  if (event.message_key && hasKey(event.message_key)) return t(event.message_key);
  return event.title;
}

/** Event body line: a keyed detail translates, everything else passes through. */
export function eventDetail(
  event: AnalysisEvent,
  t: Translate
): string | undefined {
  if (event.detail_key && hasKey(event.detail_key)) {
    return t(event.detail_key, event.detail_params);
  }
  return event.result_preview || event.detail;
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

/** Map a PLAN step's executor text (e.g. "run_processing", "direct(Bash/Read)")
 *  to the stage key whose events drive that step's status, or null when the
 *  step has no event-producing stage (e.g. a deliver line). */
export function stageKeyFromExecutor(executor: string | undefined): string | null {
  const text = (executor ?? "").toLowerCase();
  if (!text) return null;
  for (const key of ["extraction", "processing", "analysis", "visualization"]) {
    if (text.includes(key)) return key;
  }
  if (text.includes("direct") || text.includes("bash") || text.includes("read")) {
    return "router";
  }
  return null;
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

/** Map a raw progress log line to an i18n key for a user-friendly status.
 *
 * Matches actual SDK log patterns; lines that don't match return null and are
 * filtered out. Generic "stage X done" lines from stage_tools are skipped to
 * avoid duplicates with module-level done logs.
 */
export function parseProgressLine(line: string): string | null {
  if (!line) return null;
  const l = line.toLowerCase();

  // --- Fast path (lightweight model-generated quick operations) ---
  if (l.includes("fast_path start")) return "log.fastPathStart";
  if (l.includes("fast_path visualization start")) return "log.fastPathVizStart";
  if (l.includes("fast_path visualization done")) return "log.fastPathVizDone";
  if (l.includes("fast_path generating code")) return "log.fastPathGenerating";
  if (l.includes("fast_path executing script")) return "log.fastPathExecuting";
  if (l.includes("fast_path done")) return "log.fastPathDone";
  if (l.includes("fast_path fell back to router")) return "log.fastPathFellBack";

  // --- Router ---
  if (l.includes("router start")) return "log.routerStart";

  // --- Extraction ---
  if (l.includes("extraction start:")) return "log.extractionStart";

  // --- Processing (multi-phase) ---
  if (l.includes("processing start:")) return "log.processingStart";
  if (l.includes("processing attempt") && l.includes("generating code")) return "log.processingGenerating";
  if (l.includes("processing attempt") && l.includes("reviewing code")) return "log.processingReviewing";
  if (l.includes("processing attempt") && l.includes("executing script")) return "log.processingExecuting";
  if (l.includes("processing attempt") && l.includes("replaying")) return "log.processingReplaying";
  if (l.includes("processing attempt") && l.includes("result:")) return "log.processingResult";
  if (l.includes("processing done:")) return "log.processingDone";
  if (l.includes("first parse failed") && l.includes("repair_prompt")) return "log.analysisRepair";
  if (l.includes("first parse failed") && l.includes("repair")) return "log.processingReplaying";

  // --- Analysis (multi-phase) ---
  if (l.includes("analysis start:")) return "log.analysisStart";
  if (l.includes("analysis generating report")) return "log.analysisReport";
  if (l.includes("analysis done:")) return "log.analysisDone";

  // --- Visualization (multi-phase) ---
  if (l.includes("visualization start:")) return "log.vizStart";
  if (l.includes("visualization loading preview")) return "log.vizLoadingPreview";
  if (l.includes("visualization preview loaded")) return "log.vizPreviewLoaded";
  if (l.includes("visualization planning chart")) return "log.vizPlanning";
  if (l.includes("visualization rendering chart")) return "log.vizRendering";
  if (l.includes("visualization recommend_only")) return "log.vizRecommendOnly";
  if (l.includes("visualization done:")) return "log.vizDone";
  if (l.includes("falling back to rule visualization")) return "log.vizRendering";

  // --- Extraction done (keep after processing rules to avoid false match) ---
  if (l.includes("extraction done:")) return "log.extractionDone";

  // --- System events ---
  if (l.includes("cancelled")) return "log.cancelled";
  if (l.includes("started local") && l.includes("proxy")) return "log.proxyStart";

  // Skip generic stage_tools logs to avoid duplicates
  if (l.startsWith("stage ") && l.includes("done")) return null;

  return null;
}

/** Derive the stage label key from a raw log line. */
function stageKeyFromLine(line: string): string {
  const l = line.toLowerCase();
  if (l.includes("fast_path")) return "stage.fastPath";
  if (l.includes("router")) return "stage.router";
  if (l.includes("extraction")) return "stage.extraction";
  if (l.includes("processing")) return "stage.processing";
  if (l.includes("analysis")) return "stage.analysis";
  if (l.includes("visualization")) return "stage.visualization";
  return "stage.system";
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
    const titleKey = parseProgressLine(line);
    if (!titleKey) return;
    const previous = steps[steps.length - 1];
    if (previous && previous.titleKey === titleKey) return;
    steps.push({
      id: `trace-${index}`,
      kind: kindFromLine(line),
      titleKey,
      status: "done",
      stageLabelKey: stageKeyFromLine(line),
    });
  });
  if (running && steps.length > 0) {
    steps[steps.length - 1] = { ...steps[steps.length - 1], status: "active" };
  }
  return steps;
}

/** i18n key of the most recent meaningful status from raw trace lines. */
export function latestTraceStatusKey(trace: string[]): string {
  for (let i = trace.length - 1; i >= 0; i--) {
    const key = parseProgressLine(trace[i]);
    if (key) return key;
  }
  return "log.thinking";
}
