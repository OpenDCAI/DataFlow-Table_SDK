import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { ChatMessage } from "../types";
import { Artifacts } from "./Artifacts";
import { FileIcon } from "./Icons";
import { ProgressTrace } from "./ProgressTrace";

interface Props {
  message: ChatMessage;
  sessionId: string;
}

function baseName(path: string): string {
  const parts = path.split("/");
  return parts[parts.length - 1] || path;
}

/** Map a raw progress log line to a user-friendly Chinese status. */
function parseProgress(line: string): string | null {
  if (!line) return null;
  const l = line.toLowerCase();

  if (l.includes("router start")) return "正在分析任务…";
  if (l.includes("router done")) return "任务路由完成";

  if (l.includes("extraction") && l.includes("start")) return "正在提取数据…";
  if (l.includes("extraction") && l.includes("done")) return "数据提取完成";

  if (l.includes("processing") && l.includes("start")) return "正在处理数据…";
  if (l.includes("processing") && l.includes("done")) return "数据处理完成";
  if (l.includes("processing") && l.includes("attempt")) return "正在生成处理代码…";

  if (l.includes("analysis") && l.includes("start")) return "正在分析数据…";
  if (l.includes("analysis") && l.includes("done")) return "数据分析完成";

  if (l.includes("visualization") && l.includes("start")) return "正在生成图表…";
  if (l.includes("visualization") && l.includes("done")) return "图表生成完成";
  if (l.includes("recommend")) return "正在推荐图表方案…";

  if (l.includes("cancelled")) return "任务已中断";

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

export function MessageItem({ message, sessionId }: Props) {
  const isUser = message.role === "user";
  const artifacts = message.artifacts ?? [];
  const artifactPreviews = message.artifactPreviews ?? [];
  const hasArtifacts = artifacts.length > 0;
  const hasReport = artifacts.some((a) => a.kind === "report");
  const hasImage = artifacts.some((a) => a.kind === "image");
  const hasVisualizationSpec = artifacts.some(
    (a) => a.kind === "json" && a.rel_path.startsWith("visualization/")
  );
  const showText =
    !!message.text && (hasReport || hasImage || hasVisualizationSpec || !hasArtifacts);
  const filePaths = message.filePaths ?? [];
  const trace = message.trace ?? [];
  const status = latestStatus(trace);
  const startTime = message.timestamp ?? Date.now();
  const elapsed = Date.now() - startTime;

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
      ) : message.running ? (
        <div className="processing-indicator" title={`状态：${status}　耗时：${formatElapsed(elapsed)}　点击下方查看详细日志`}>
          <span className="processing-dot" />
          <span className="processing-text" key={status}>{status}</span>
          <span className="processing-elapsed">{formatElapsed(elapsed)}</span>
        </div>
      ) : null}
      {!isUser && message.running && trace.length > 0 && (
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
