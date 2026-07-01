import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { ChatMessage } from "../types";
import { ArtifactDataPreview } from "./ArtifactDataPreview";
import { Artifacts } from "./Artifacts";

interface Props {
  message: ChatMessage;
  sessionId: string;
}

export function MessageItem({ message, sessionId }: Props) {
  const isUser = message.role === "user";
  const artifacts = message.artifacts ?? [];
  const artifactPreviews = message.artifactPreviews ?? [];
  const hasArtifacts = artifacts.length > 0;
  // Analysis runs yield a Markdown report plus a textual summary; processing/
  // extraction runs yield data files where the cards alone are the result.
  const hasReport = artifacts.some((a) => a.kind === "report");
  const hasImage = artifacts.some((a) => a.kind === "image");
  const hasVisualizationSpec = artifacts.some(
    (a) => a.kind === "json" && a.rel_path.startsWith("visualization/")
  );
  const showText =
    !!message.text && (hasReport || hasImage || hasVisualizationSpec || !hasArtifacts);

  return (
    <div className={`message ${isUser ? "user" : "assistant"}`}>
      <div className="message-role">{isUser ? "你" : "TableFlow"}</div>
      {message.error ? (
        <div className="error">出错了：{message.error}</div>
      ) : message.cancelled ? (
        <div className="cancelled-line">已中断</div>
      ) : showText ? (
        <div className="markdown">
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{message.text}</ReactMarkdown>
        </div>
      ) : hasArtifacts ? (
        // Data files where the cards themselves are the result.
        <div className="done-line">已完成，结果文件如下：</div>
      ) : message.running ? (
        <div className="processing-indicator">
          <span className="processing-dot" />
          处理中…
        </div>
      ) : null}
      {!isUser && artifactPreviews.length > 0 && (
        <ArtifactDataPreview sessionId={sessionId} previews={artifactPreviews} />
      )}
      {!isUser && hasArtifacts && (
        <Artifacts sessionId={sessionId} artifacts={artifacts} />
      )}
    </div>
  );
}
