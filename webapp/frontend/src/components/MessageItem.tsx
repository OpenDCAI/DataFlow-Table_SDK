import { useEffect, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { AnalysisEvent, ChatMessage, ClarificationOption } from "../types";
import { Artifacts } from "./Artifacts";
import { FileIcon } from "./Icons";
import { ProgressTrace } from "./ProgressTrace";
import { AnalysisProcess } from "./AnalysisProcess";
import { AnalysisEvidence, FollowUpSuggestions } from "./AnalysisEvidence";

interface Props {
  message: ChatMessage;
  sessionId: string;
  resumeDisabled?: boolean;
  onAnalysisResume?: (runId: string, resumeToken: string, option: ClarificationOption) => void;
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

export function MessageItem({
  message,
  sessionId,
  resumeDisabled,
  onAnalysisResume,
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
  useEffect(() => {
    if (!showProcessingIndicator) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [showProcessingIndicator]);
  const elapsed = now - startTime;

  return (
    <div className={`message ${isUser ? "user" : "assistant"}`}>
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
        <div className="markdown">
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{message.text}</ReactMarkdown>
        </div>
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
    </div>
  );
}
