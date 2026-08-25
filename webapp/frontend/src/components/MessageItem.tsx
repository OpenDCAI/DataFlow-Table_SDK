import { memo, useEffect, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { AnalysisEvent, ChatMessage, ClarificationOption } from "../types";
import { Artifacts } from "./Artifacts";
import { CopyIcon, FileIcon, RotateIcon, TrashIcon } from "./Icons";
import { ProgressTrace } from "./ProgressTrace";
import { AnalysisProcess } from "./AnalysisProcess";
import { AnalysisEvidence, FollowUpSuggestions } from "./AnalysisEvidence";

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

/** Map a raw progress log line to a user-friendly Chinese status.
 *  Matches actual SDK log patterns; filters generic stage_tools duplicates. */
function parseProgress(line: string): string | null {
  if (!line) return null;
  const l = line.toLowerCase();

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
  if (l.includes("first parse failed") && l.includes("repair")) return "正在优化处理方案…";

  // --- Analysis (multi-phase) ---
  if (l.includes("analysis start:")) return "正在加载分析数据…";
  if (l.includes("analysis generating report")) return "正在生成分析报告…";
  if (l.includes("analysis done:")) return "数据分析完成";
  if (l.includes("first parse failed") && l.includes("repair_prompt")) return "正在完善分析结果…";

  // --- Visualization (multi-phase) ---
  if (l.includes("visualization start:")) return "正在启动可视化…";
  if (l.includes("visualization loading preview")) return "正在加载表格预览…";
  if (l.includes("visualization preview loaded")) return "表格预览加载完成";
  if (l.includes("visualization planning chart")) return "正在规划图表方案…";
  if (l.includes("visualization rendering chart")) return "正在生成图表…";
  if (l.includes("visualization recommend_only")) return "图表方案已生成";
  if (l.includes("visualization done:")) return "图表生成完成";
  if (l.includes("falling back to rule visualization")) return "正在生成图表…";

  // --- Extraction done (after processing to avoid false match) ---
  if (l.includes("extraction done:")) return "数据提取完成";

  // --- Fast path visualization ---
  if (l.includes("fast_path visualization start")) return "正在生成图表…";
  if (l.includes("fast_path visualization done")) return "图表生成完成";
  if (l.includes("fast_path generating code")) return "正在编写处理逻辑…";

  // --- System ---
  if (l.includes("cancelled")) return "任务已中断";
  if (l.includes("started local") && l.includes("proxy")) return "正在连接本地服务…";

  // Skip generic "stage X done" from stage_tools to avoid duplicates
  if (l.startsWith("stage ") && l.includes("done")) return null;

  return null;
}

/** Pick the most recent meaningful status from trace lines. */
function latestStatus(trace: string[]): string {
  for (let i = trace.length - 1; i >= 0; i--) {
    const status = parseProgress(trace[i]);
    if (status) return status;
  }
  return "正在思考…";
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
  const status = latestStatus(trace);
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
              title="重新生成回复"
              aria-label="重试"
            >
              <RotateIcon size={14} />
            </button>
          )}
          {onDeleteRound && (
            <button
              className="retry-icon-btn danger"
              onClick={onDeleteRound}
              title="删除这一轮对话"
              aria-label="删除"
            >
              <TrashIcon size={14} />
            </button>
          )}
        </div>
      )}
      <div className="message-role">{isUser ? "你" : "TableFlow"}</div>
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
      {!isUser && displayAnalysisEvents.length > 0 && (
        <AnalysisProcess
          events={displayAnalysisEvents}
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
        <div className="error">出错了：{message.error}</div>
      ) : message.cancelled ? (
        <div className="cancelled-line">已中断</div>
      ) : showText ? (
        markdown
      ) : hasArtifacts ? (
        <div className="done-line">已完成，结果文件如下：</div>
      ) : showProcessingIndicator ? (
        <div className="processing-indicator" title={`状态：${status}　耗时：${formatElapsed(elapsed)}　点击下方查看详细日志`}>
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
      {!isUser && message.running && trace.length > 0 && analysisEvents.length === 0 && (
        <ProgressTrace trace={trace} running={true} />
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
              title={copied ? "已复制" : "复制"}
              aria-label="复制"
            >
              <CopyIcon size={14} />
            </button>
          )}
          {onDeleteAssistant && (
            <button
              className="assistant-action-btn danger"
              onClick={onDeleteAssistant}
              title="删除回答"
              aria-label="删除回答"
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
