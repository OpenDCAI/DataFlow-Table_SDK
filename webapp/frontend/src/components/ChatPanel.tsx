import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import type { ChatMessage, ClarificationOption } from "../types";
import { MessageItem } from "./MessageItem";
import { SendIcon, SquareIcon, BrainIcon } from "./Icons";

interface Props {
  sessionId: string;
  messages: ChatMessage[];
  busy: boolean;
  onSend: (task: string, deepThinking: boolean) => void;
  onCancel: () => void;
  onAnalysisResume: (runId: string, resumeToken: string, option: ClarificationOption) => void;
}

export function ChatPanel({ sessionId, messages, busy, onSend, onCancel, onAnalysisResume }: Props) {
  const [draft, setDraft] = useState("");
  const [cancelling, setCancelling] = useState(false);
  const [deepThinking, setDeepThinking] = useState(false);
  const [fileWarning, setFileWarning] = useState<string | null>(null);
  const messagesRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const animationRef = useRef<number | null>(null);
  const stickToBottomRef = useRef(true);
  const previousMessageCountRef = useRef(0);

  const cancelScrollAnimation = useCallback(() => {
    if (animationRef.current !== null) {
      cancelAnimationFrame(animationRef.current);
      animationRef.current = null;
    }
  }, []);

  const scrollToLatest = useCallback(
    (animated: boolean, duration = 420) => {
      const container = messagesRef.current;
      if (!container) return;
      cancelScrollAnimation();
      const target = Math.max(0, container.scrollHeight - container.clientHeight);
      const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (!animated || reduceMotion || Math.abs(target - container.scrollTop) < 2) {
        container.scrollTop = target;
        return;
      }
      const start = container.scrollTop;
      const distance = target - start;
      const startedAt = performance.now();
      const tick = (now: number) => {
        const progress = Math.min(1, (now - startedAt) / duration);
        const eased = 1 - Math.pow(1 - progress, 4);
        container.scrollTop = start + distance * eased;
        if (progress < 1) {
          animationRef.current = requestAnimationFrame(tick);
        } else {
          animationRef.current = null;
        }
      };
      animationRef.current = requestAnimationFrame(tick);
    },
    [cancelScrollAnimation]
  );

  // Reset the local "cancelling" flag whenever a run finishes (busy → false).
  useEffect(() => {
    if (!busy) setCancelling(false);
  }, [busy]);

  // A newly submitted turn always moves into view. Streaming updates keep the
  // viewport pinned only while the user remains near the bottom, so reading an
  // older answer is never interrupted.
  useEffect(() => {
    const previous = previousMessageCountRef.current;
    const current = messages.length;
    if (current > previous) {
      stickToBottomRef.current = true;
      requestAnimationFrame(() => scrollToLatest(previous > 0));
    }
    previousMessageCountRef.current = current;
  }, [messages.length, scrollToLatest]);

  useEffect(() => {
    const content = contentRef.current;
    if (!content || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (busy && stickToBottomRef.current) scrollToLatest(true, 220);
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, [busy, scrollToLatest]);

  useEffect(() => cancelScrollAnimation, [cancelScrollAnimation]);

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
      <div
        className="messages"
        ref={messagesRef}
        onScroll={(event) => {
          const element = event.currentTarget;
          const distance = element.scrollHeight - element.scrollTop - element.clientHeight;
          stickToBottomRef.current = distance < 140;
        }}
        onWheel={cancelScrollAnimation}
        onTouchStart={cancelScrollAnimation}
      >
        <div className="messages-content" ref={contentRef}>
          {messages.length === 0 && (
            <div className="muted empty-hint">
              上传文件后，用自然语言描述你想做的事，例如：<br />
              "清洗这个 CSV，保留 score ≥ 5 的行并按分数降序，然后分析趋势。"
            </div>
          )}
          {messages.map((m) => (
            <MessageItem
              key={m.id}
              message={m}
              sessionId={sessionId}
              resumeDisabled={busy}
              onAnalysisResume={onAnalysisResume}
              onSuggestedQuestion={(question) => onSend(question, deepThinking)}
            />
          ))}
          <div className="messages-scroll-anchor" aria-hidden="true" />
        </div>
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
