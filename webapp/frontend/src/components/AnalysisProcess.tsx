import { useEffect, useMemo, useState } from "react";
import type { AnalysisEvent, ClarificationOption } from "../types";

interface Props {
  events: AnalysisEvent[];
  running: boolean;
  resumeDisabled?: boolean;
  onResume?: (resumeToken: string, option: ClarificationOption) => void;
}

const routeLabels: Record<string, string> = {
  direct: "快速分析",
  focused: "标准分析",
  deep: "扩展分析",
  quick: "快速分析",
  standard: "标准分析",
  expanded: "扩展分析",
};

const phaseLabels: Record<string, string> = {
  route: "分流",
  prepare: "准备",
  inspect: "读取",
  compute: "计算",
  delegate: "并行",
  recover: "恢复",
  synthesize: "回答",
  needs_input: "确认",
  complete: "交付",
};

function formatElapsed(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, "0")}`;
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

export function AnalysisProcess({
  events,
  running,
  resumeDisabled,
  onResume,
}: Props) {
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
  if (userEvents.length === 0) return null;

  const latest = userEvents[userEvents.length - 1];
  const latestRouteEvent = [...userEvents]
    .reverse()
    .find((event) => event.execution_mode || event.route);
  const route = latestRouteEvent?.execution_mode ?? latestRouteEvent?.route;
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
              ? "需要你确认一个分析口径"
              : running
                ? latest.title
                : terminalFailure
                  ? "分析暂未完成"
                  : "分析过程已完成"}
          </span>
          <span className="analysis-process-meta">
            {route && <span>{routeLabels[route] ?? route}</span>}
            {calculationCount > 0 && <span>{calculationCount} 项关键计算</span>}
            {agentCount > 0 && <span>{agentCount} 个并行任务</span>}
            {attemptCount > analyses.length && <span>{attemptCount} 次内部尝试</span>}
            <span>{formatElapsed(totalElapsedMs)}</span>
          </span>
        </span>
        <span className="analysis-process-toggle">{expanded ? "收起" : "查看过程"}</span>
      </button>

      {expanded && (
        <div className="analysis-process-timeline">
          {analyses.map((attempts, analysisIndex) => (
            <div
              className="analysis-run-group"
              key={attempts[0]?.[0]?.analysis_id ?? analysisIndex}
            >
              {analyses.length > 1 && (
                <div className="analysis-run-label">分析任务 {analysisIndex + 1}</div>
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
                        第 {attemptIndex + 1} 次处理
                        {attemptRoute ? ` · ${routeLabels[attemptRoute] ?? attemptRoute}` : ""}
                        {attemptIndex > 0 ? " · 已恢复" : ""}
                      </div>
                    )}
                    {visibleEvents.map((event) => (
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
                              {phaseLabels[event.phase] ?? event.phase}
                            </span>
                            <strong>{event.title}</strong>
                            <time>{formatElapsed(event.elapsed_ms)}</time>
                          </div>
                          {(event.result_preview || event.detail) && (
                            <p>{event.result_preview || event.detail}</p>
                          )}
                        </div>
                      </div>
                    ))}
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
              也可以直接在输入框里补充你希望采用的指标或口径。
            </small>
          )}
        </div>
      )}
    </section>
  );
}
