import { useEffect, useMemo, useState } from "react";
import type { AnalysisEvent, ClarificationOption } from "../types";
import {
  eventBadge,
  eventDetail,
  eventTitle,
  formatElapsed,
  routeLabel,
  stageLabel,
  traceToSteps,
} from "../lib/activityModel";
import { useT, type Translate } from "../lib/i18n";

interface Props {
  /** Structured track: analysis_event + stage_event, in arrival order. */
  events: AnalysisEvent[];
  /** Raw progress-log track, used only as a fallback when no structured
   *  events have arrived (fast_path / router-only phases). */
  trace?: string[];
  running: boolean;
  resumeDisabled?: boolean;
  onResume?: (resumeToken: string, option: ClarificationOption) => void;
}

function compactEvents(events: AnalysisEvent[]): AnalysisEvent[] {
  const completedTools = new Set(
    events
      .filter((event) => event.tool_use_id && event.status === "completed")
      .map((event) => event.tool_use_id)
  );
  return events.filter((event, index) => {
    if (event.visibility === "debug") return false;
    if (
      event.tool_use_id &&
      event.status === "started" &&
      completedTools.has(event.tool_use_id)
    ) {
      return false;
    }
    if (event.phase === "prepare" && event.status === "started") return false;
    // A stage's completion supersedes its start line: collapse the pair so a
    // finished stage shows one node, like tool_use pairs above.
    if (
      event.stage &&
      event.phase === "start" &&
      events.some(
        (other) =>
          other.analysis_id === event.analysis_id && other.phase === "complete"
      )
    ) {
      return false;
    }
    const previous = events[index - 1];
    return !(
      previous &&
      previous.phase === event.phase &&
      previous.status === event.status &&
      previous.title === event.title &&
      previous.detail === event.detail
    );
  });
}

function groupAnalyses(events: AnalysisEvent[]): AnalysisEvent[][][] {
  const analyses = new Map<string, Map<number, AnalysisEvent[]>>();
  for (const event of events) {
    const attempts = analyses.get(event.analysis_id) ?? new Map<number, AnalysisEvent[]>();
    const attemptId = event.attempt_id ?? 1;
    const group = attempts.get(attemptId) ?? [];
    group.push(event);
    attempts.set(attemptId, group);
    analyses.set(event.analysis_id, attempts);
  }
  return Array.from(analyses.values()).map((attempts) =>
    Array.from(attempts.values()).map((group) =>
      [...group].sort((a, b) => a.seq - b.seq)
    )
  );
}

/** Label for one run group: stage name for stage_event groups, else task N. */
function groupLabel(
  attempts: AnalysisEvent[][],
  analysisIndex: number,
  t: Translate
): string {
  const stage = attempts[0]?.[0]?.stage;
  if (stage) return t("timeline.stageGroup", { stage: stageLabel(stage, t) });
  return t("timeline.analysisTask", { index: analysisIndex + 1 });
}

/**
 * Unified activity timeline for a run (replaces AnalysisProcess + ProgressTrace).
 *
 * Structured events are the preferred track; when none have arrived yet, the
 * regex-translated log track renders in the same visual language so the user
 * never sees two different progress widgets for one run.
 */
export function ActivityTimeline({
  events,
  trace,
  running,
  resumeDisabled,
  onResume,
}: Props) {
  const t = useT();
  const hasNeedsInput = events.some(
    (event) => event.status === "needs_input" && event.needs_input
  );
  const [expanded, setExpanded] = useState(running || hasNeedsInput);
  useEffect(() => {
    if (hasNeedsInput) setExpanded(true);
  }, [hasNeedsInput]);
  const userEvents = useMemo(
    () => events.filter((event) => event.visibility !== "debug"),
    [events]
  );
  const fallbackSteps = useMemo(
    () => (userEvents.length === 0 ? traceToSteps(trace ?? [], running) : []),
    [userEvents.length, trace, running]
  );
  const analyses = useMemo(() => groupAnalyses(userEvents), [userEvents]);
  const attemptCount = analyses.reduce((total, attempts) => total + attempts.length, 0);
  // Accumulated total time across all analyses and attempts. Each attempt's
  // duration is taken from its max elapsed_ms (cumulative within the attempt),
  // so parallel/delegate work is not double-counted, while sequential retries
  // and multiple analysis tasks are summed.
  const totalElapsedMs = analyses.reduce(
    (sum, attempts) =>
      sum +
      attempts.reduce(
        (attemptSum, attempt) =>
          attemptSum + attempt.reduce((m, e) => Math.max(m, e.elapsed_ms), 0),
        0
      ),
    0
  );

  // ---- Fallback: raw-log track rendered in the same visual language ----
  if (userEvents.length === 0) {
    if (fallbackSteps.length === 0) return null;
    const latestStep = fallbackSteps[fallbackSteps.length - 1];
    return (
      <section className={`analysis-process ${running ? "running" : "done"}`}>
        <button
          type="button"
          className="analysis-process-head"
          onClick={() => setExpanded((value) => !value)}
          aria-expanded={expanded}
        >
          <span className="analysis-process-pulse" />
          <span className="analysis-process-summary">
            <span className="analysis-process-title">
              {running ? t(latestStep.titleKey) : t("timeline.runDone")}
            </span>
            <span className="analysis-process-meta">
              <span>{t("timeline.stepCount", { count: fallbackSteps.length })}</span>
            </span>
          </span>
          <span className="analysis-process-toggle">
            {expanded ? t("common.collapse") : t("timeline.viewProcess")}
          </span>
        </button>
        {expanded && (
          <div className="analysis-process-timeline">
            {fallbackSteps.map((step) => (
              <div className={`analysis-process-event ${step.status === "active" ? "started" : "completed"}`} key={step.id}>
                <span className="analysis-process-node" />
                <div className="analysis-process-event-body">
                  <div className="analysis-process-event-line">
                    <span className="analysis-process-phase">{t(step.stageLabelKey)}</span>
                    <strong>{t(step.titleKey)}</strong>
                  </div>
                  {step.detail && <p>{step.detail}</p>}
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    );
  }

  // ---- Preferred: structured event track ----
  const latest = userEvents[userEvents.length - 1];
  const hasAnalysisEvents = userEvents.some((event) => !event.stage);
  const latestRouteEvent = [...userEvents]
    .reverse()
    .find((event) => event.execution_mode || event.route);
  const route = latestRouteEvent?.execution_mode ?? latestRouteEvent?.route;
  // Distinct pipeline stages seen so far (insertion order), e.g. Extract → Process.
  const stagePath = Array.from(
    new Set(
      userEvents
        .filter((event) => event.stage)
        .map((event) => stageLabel(event.stage, t))
    )
  );
  const calculationCount = new Set(
    userEvents
      .filter((event) => event.tool_use_id && event.status === "completed")
      .map((event) => event.tool_use_id)
  ).size;
  const agentCount = new Set(
    userEvents.filter((event) => event.agent_id).map((event) => event.agent_id)
  ).size;
  const needsInputEvent = [...userEvents]
    .reverse()
    .find((event) => event.status === "needs_input" && event.needs_input);
  const needsInput = needsInputEvent?.needs_input;
  const terminalFailure =
    latest.phase === "complete" && latest.status === "failed" && !latest.recovered;
  const cardState = needsInput ? "needs-input" : running ? "running" : "done";
  const doneTitle = t(hasAnalysisEvents ? "timeline.analysisDone" : "timeline.runDone");
  const failedTitle = t(
    hasAnalysisEvents ? "timeline.analysisIncomplete" : "timeline.runIncomplete"
  );

  return (
    <section className={`analysis-process ${cardState}`}>
      <button
        type="button"
        className="analysis-process-head"
        onClick={() => setExpanded((value) => !value)}
        aria-expanded={expanded}
      >
        <span
          className={`analysis-process-pulse ${
            terminalFailure ? "failed" : needsInput ? "waiting" : ""
          }`}
        />
        <span className="analysis-process-summary">
          <span className="analysis-process-title">
            {needsInput
              ? t("timeline.needsInput")
              : running
                ? eventTitle(latest, t)
                : terminalFailure
                  ? failedTitle
                  : doneTitle}
          </span>
          <span className="analysis-process-meta">
            {stagePath.length > 0 && <span>{stagePath.join(" → ")}</span>}
            {route && <span>{routeLabel(route, t)}</span>}
            {calculationCount > 0 && (
              <span>{t("timeline.calcCount", { count: calculationCount })}</span>
            )}
            {agentCount > 0 && (
              <span>{t("timeline.agentCount", { count: agentCount })}</span>
            )}
            {attemptCount > analyses.length && (
              <span>{t("timeline.attemptCount", { count: attemptCount })}</span>
            )}
            <span>{formatElapsed(totalElapsedMs)}</span>
          </span>
        </span>
        <span className="analysis-process-toggle">
          {expanded ? t("common.collapse") : t("timeline.viewProcess")}
        </span>
      </button>

      {expanded && (
        <div className="analysis-process-timeline">
          {analyses.map((attempts, analysisIndex) => (
            <div
              className="analysis-run-group"
              key={attempts[0]?.[0]?.analysis_id ?? analysisIndex}
            >
              {analyses.length > 1 && (
                <div className="analysis-run-label">
                  {groupLabel(attempts, analysisIndex, t)}
                </div>
              )}
              {attempts.map((attempt, attemptIndex) => {
                const attemptId = attempt[0]?.attempt_id ?? 1;
                const attemptRoute = attempt.find((event) => event.execution_mode)?.execution_mode;
                const visibleEvents = compactEvents(attempt);
                return (
                  <div
                    className="analysis-attempt"
                    key={`${attempt[0]?.analysis_id}-${attemptId}`}
                  >
                    {attempts.length > 1 && (
                      <div className="analysis-attempt-label">
                        {t("timeline.attemptLabel", { index: attemptIndex + 1 })}
                        {attemptRoute ? ` · ${routeLabel(attemptRoute, t)}` : ""}
                        {attemptIndex > 0 ? t("timeline.recovered") : ""}
                      </div>
                    )}
                    {visibleEvents.map((event) => {
                      const body = eventDetail(event, t);
                      return (
                        <div
                          className={`analysis-process-event ${event.status} ${
                            event.recovered ? "recovered" : ""
                          }`}
                          key={`${event.analysis_id}-${event.attempt_id ?? 1}-${event.seq}-${event.status}-${event.tool_use_id ?? event.phase}`}
                        >
                          <span className="analysis-process-node" />
                          <div className="analysis-process-event-body">
                            <div className="analysis-process-event-line">
                              <span className="analysis-process-phase">
                                {eventBadge(event, t)}
                              </span>
                              <strong>{eventTitle(event, t)}</strong>
                              <time>{formatElapsed(event.elapsed_ms)}</time>
                            </div>
                            {body && <p>{body}</p>}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                );
              })}
            </div>
          ))}
        </div>
      )}

      {needsInput && (
        <div className="analysis-needs-input">
          {needsInput.preliminary_result && (
            <div className="analysis-preliminary-result">
              <strong>{needsInput.preliminary_result.title}</strong>
              <ul>
                {needsInput.preliminary_result.observations.map((observation) => (
                  <li key={observation}>{observation}</li>
                ))}
              </ul>
            </div>
          )}
          <strong>{needsInput.question}</strong>
          <p>{needsInput.reason}</p>
          <div className="analysis-option-list">
            {needsInput.options.map((option) => (
              <button
                type="button"
                key={option.id}
                disabled={resumeDisabled || !onResume}
                onClick={() => onResume?.(needsInput.resume_token, option)}
              >
                <span>{option.label}</span>
                {option.description && <small>{option.description}</small>}
              </button>
            ))}
          </div>
          {needsInput.allow_free_text && (
            <small className="analysis-free-text-hint">
              {t("timeline.freeTextHint")}
            </small>
          )}
        </div>
      )}
    </section>
  );
}
