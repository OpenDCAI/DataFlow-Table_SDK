import { memo, useEffect, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { AnalysisEvent, ChatMessage, ClarificationOption } from "../types";
import { Artifacts } from "./Artifacts";
import { CopyIcon, FileIcon, RotateIcon, TrashIcon } from "./Icons";
import { ActivityTimeline } from "./ActivityTimeline";
import { PlanCard } from "./PlanCard";
import { AnalysisEvidence, FollowUpSuggestions } from "./AnalysisEvidence";
import { latestTraceStatusKey } from "../lib/activityModel";
import { useT } from "../lib/i18n";

interface Props {
  message: ChatMessage;
  sessionId: string;
  resumeDisabled?: boolean;
  onAnalysisResume?: (runId: string, resumeToken: string, option: ClarificationOption) => void;
  onRetry?: () => void;
  onDeleteRound?: () => void;
  onDeleteAssistant?: () => void;
  onCopyAssistant?: () => void;
  onSuggestedQuestion?: (question: string) => void;
}

function baseName(path: string): string {
  const parts = path.split("/");
  return parts[parts.length - 1] || path;
}

/** Format elapsed seconds as M:SS or Ss. */
function formatElapsed(ms: number): string {
  const secs = Math.floor(ms / 1000);
  if (secs < 60) return `${secs}s`;
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return `${m}:${s.toString().padStart(2, "0")}`;
}

function MessageItemImpl({
  message,
  sessionId,
  resumeDisabled,
  onAnalysisResume,
  onRetry,
  onDeleteRound,
  onDeleteAssistant,
  onCopyAssistant,
  onSuggestedQuestion,
}: Props) {
  const t = useT();
  const isUser = message.role === "user";
  const artifacts = message.artifacts ?? [];
  const artifactPreviews = message.artifactPreviews ?? [];
  const hasArtifacts = artifacts.length > 0;
  const hasReport = artifacts.some((a) => a.kind === "report");
  const hasImage = artifacts.some((a) => a.kind === "image");
  const hasVisualizationSpec = artifacts.some(
    (a) => a.kind === "json" && a.rel_path.startsWith("visualization/")
  );
  const filePaths = message.filePaths ?? [];
  const trace = message.trace ?? [];
  const analysisEvents = message.analysisEvents ?? [];
  const analysisDetails = message.analysisDetails;
  const hasNeedsInputEvent = analysisEvents.some(
    (event) => event.status === "needs_input" && event.needs_input
  );
  const fallbackNeedsInputEvent: AnalysisEvent | null =
    !hasNeedsInputEvent && analysisDetails?.needs_input
      ? {
          type: "analysis_event",
          analysis_id: `result-${message.runId ?? message.id}`,
          seq: 1,
          phase: "needs_input",
          status: "needs_input",
          title: analysisDetails.needs_input.question,
          detail: analysisDetails.needs_input.reason,
          elapsed_ms: 0,
          visibility: "user",
          needs_input: analysisDetails.needs_input,
          options: analysisDetails.needs_input.options,
          resume_token: analysisDetails.needs_input.resume_token,
        }
      : null;
  const displayAnalysisEvents = fallbackNeedsInputEvent
    ? [...analysisEvents, fallbackNeedsInputEvent]
    : analysisEvents;
  const waitingForAnalysisInput = displayAnalysisEvents.some(
    (event) => event.status === "needs_input" && event.needs_input
  );
  const showText =
    !waitingForAnalysisInput &&
    !!message.text &&
    (hasReport || hasImage || hasVisualizationSpec || !hasArtifacts);
  const status = t(latestTraceStatusKey(trace));
  const startTime = message.timestamp ?? Date.now();
  const showProcessingIndicator = message.running && analysisEvents.length === 0;
  const [now, setNow] = useState(() => Date.now());
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!showProcessingIndicator) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [showProcessingIndicator]);
  const elapsed = now - startTime;

  // Markdown parsing is the heaviest part of rendering an assistant message.
  // Cache the parsed output by text so a memoized MessageItem skips re-parsing
  // when only unrelated props (e.g. busy) change.
  const markdown = useMemo(
    () => (
      <div className="markdown">
        <ReactMarkdown remarkPlugins={[remarkGfm]}>{message.text}</ReactMarkdown>
      </div>
    ),
    [message.text]
  );

  return (
    <div className={`message ${isUser ? "user" : "assistant"}`}>
      {isUser && (onRetry || onDeleteRound) && (
        <div className="message-user-actions">
          {onRetry && (
            <button
              className="retry-icon-btn"
              onClick={onRetry}
              disabled={resumeDisabled}
              title={t("message.retryTip")}
              aria-label={t("message.retry")}
            >
              <RotateIcon size={14} />
            </button>
          )}
          {onDeleteRound && (
            <button
              className="retry-icon-btn danger"
              onClick={onDeleteRound}
              title={t("message.deleteRoundTip")}
              aria-label={t("common.delete")}
            >
              <TrashIcon size={14} />
            </button>
          )}
        </div>
      )}
      <div className="message-role">{isUser ? t("message.you") : "TableFlow"}</div>
      {isUser && filePaths.length > 0 && (
        <div className="message-files">
          {filePaths.slice(0, 2).map((p) => (
            <span key={p} className="message-file-tag">
              <FileIcon size={12} />
              {baseName(p)}
            </span>
          ))}
          {filePaths.length > 2 && (
            <span className="message-file-tag message-file-more">
              +{filePaths.length - 2}
            </span>
          )}
        </div>
      )}
      {!isUser && message.plan && (message.plan.steps?.length ?? 0) > 0 && (
        <PlanCard
          plan={message.plan}
          events={analysisEvents}
          running={Boolean(message.running)}
        />
      )}
      {!isUser &&
        (displayAnalysisEvents.length > 0 ||
          (message.running && trace.length > 0)) && (
        <ActivityTimeline
          events={displayAnalysisEvents}
          trace={trace}
          running={Boolean(message.running)}
          resumeDisabled={resumeDisabled}
          onResume={
            message.runId && onAnalysisResume
              ? (token, option) => onAnalysisResume(message.runId!, token, option)
              : undefined
          }
        />
      )}
      {message.error ? (
        <div className="error">{t("message.error", { error: message.error })}</div>
      ) : message.cancelled ? (
        <div className="cancelled-line">{t("message.cancelled")}</div>
      ) : showText ? (
        markdown
      ) : hasArtifacts ? (
        <div className="done-line">{t("message.doneWithFiles")}</div>
      ) : showProcessingIndicator ? (
        <div
          className="processing-indicator"
          title={t("message.processingTip", {
            status,
            elapsed: formatElapsed(elapsed),
          })}
        >
          <span className="processing-dot" />
          <span className="processing-text" key={status}>{status}</span>
          <span className="processing-elapsed">{formatElapsed(elapsed)}</span>
        </div>
      ) : null}
      {!isUser && analysisDetails && analysisDetails.status !== "needs_input" && (
        <>
          <AnalysisEvidence details={analysisDetails} />
          <FollowUpSuggestions
            suggestions={analysisDetails.follow_up_suggestions}
            disabled={resumeDisabled}
            onSelect={onSuggestedQuestion}
          />
        </>
      )}
      {!isUser && hasArtifacts && (
        <Artifacts
          sessionId={sessionId}
          artifacts={artifacts}
          previews={artifactPreviews}
        />
      )}
      {!isUser && !message.running && !message.error && !message.cancelled && showText && (onCopyAssistant || onDeleteAssistant) && (
        <div className="assistant-actions">
          {onCopyAssistant && (
            <button
              className="assistant-action-btn"
              onClick={() => { onCopyAssistant(); setCopied(true); setTimeout(() => setCopied(false), 1500); }}
              title={copied ? t("common.copied") : t("common.copy")}
              aria-label={t("common.copy")}
            >
              <CopyIcon size={14} />
            </button>
          )}
          {onDeleteAssistant && (
            <button
              className="assistant-action-btn danger"
              onClick={onDeleteAssistant}
              title={t("message.deleteAnswer")}
              aria-label={t("message.deleteAnswer")}
            >
              <TrashIcon size={14} />
            </button>
          )}
        </div>
      )}
    </div>
  );
}

// Only re-render when the message itself, the session, or the busy-derived
// resume flag changes. The callback props are event handlers whose behavior is
// always current (they read live state at call time), so their identity is
// intentionally excluded from the comparison — otherwise the inline closures
// passed from ChatPanel would defeat the memo on every parent render.
export const MessageItem = memo(
  MessageItemImpl,
  (prev, next) =>
    prev.message === next.message &&
    prev.sessionId === next.sessionId &&
    prev.resumeDisabled === next.resumeDisabled
);
