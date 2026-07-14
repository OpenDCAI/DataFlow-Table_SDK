import { useEffect, useState, type KeyboardEvent } from "react";
import type { ChatMessage } from "../types";
import { MessageItem } from "./MessageItem";
import { SendIcon, SquareIcon, BrainIcon } from "./Icons";

interface Props {
  sessionId: string;
  messages: ChatMessage[];
  busy: boolean;
  onSend: (task: string, deepThinking: boolean) => void;
  onCancel: () => void;
}

export function ChatPanel({ sessionId, messages, busy, onSend, onCancel }: Props) {
  const [draft, setDraft] = useState("");
  const [cancelling, setCancelling] = useState(false);
  const [deepThinking, setDeepThinking] = useState(false);
  const [fileWarning, setFileWarning] = useState<string | null>(null);

  // Reset the local "cancelling" flag whenever a run finishes (busy → false).
  useEffect(() => {
    if (!busy) setCancelling(false);
  }, [busy]);

  function submit() {
    const text = draft.trim();
    if (!text || busy) return;
    setFileWarning(null);
    onSend(text, deepThinking);
    setDraft("");
  }

  function handleStop() {
    if (cancelling) return;
    setCancelling(true); // immediate feedback; backend cancel may take a few seconds
    onCancel();
  }

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  }

  return (
    <div className="chat">
      <div className="messages">
        {messages.length === 0 && (
          <div className="muted empty-hint">
            上传文件后，用自然语言描述你想做的事，例如：<br />
            "清洗这个 CSV，保留 score ≥ 5 的行并按分数降序，然后分析趋势。"
          </div>
        )}
        {messages.map((m) => (
          <MessageItem key={m.id} message={m} sessionId={sessionId} />
        ))}
      </div>
      <div className="composer">
        {fileWarning && <div className="error composer-warning">{fileWarning}</div>}
        <div className="composer-field">
          <textarea
            value={draft}
            placeholder="描述你的数据处理任务…（Enter 发送，Shift+Enter 换行）"
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKeyDown}
            rows={3}
          />
          <button
            className={`composer-deep-btn${deepThinking ? " active" : ""}`}
            onClick={() => setDeepThinking(!deepThinking)}
            title="深度思考：强制使用专业处理流程（不直接用简单脚本处理），适合复杂任务"
            aria-label="深度思考"
          >
            <BrainIcon size={16} />
          </button>
          {busy ? (
            <button
              className="icon-btn stop-btn composer-btn"
              onClick={handleStop}
              disabled={cancelling}
              title="停止当前任务"
              aria-label="停止"
            >
              <SquareIcon size={13} />
            </button>
          ) : (
            <button
              className="icon-btn send-btn composer-btn"
              onClick={submit}
              disabled={!draft.trim()}
              title="发送（Enter）"
              aria-label="发送"
            >
              <SendIcon size={15} />
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
