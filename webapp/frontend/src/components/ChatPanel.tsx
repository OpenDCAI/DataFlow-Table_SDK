import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import type { ChatMessage, ClarificationOption, FileInfo } from "../types";
import { MessageItem } from "./MessageItem";
import {
  BrainIcon,
  ChevronDownIcon,
  CornerDownLeftIcon,
  FileIcon,
  LogoIcon,
  SendIcon,
  SquareIcon,
} from "./Icons";
import { useT } from "../lib/i18n";

interface Props {
  sessionId: string;
  messages: ChatMessage[];
  busy: boolean;
  files: FileInfo[];
  onSend: (task: string, deepThinking: boolean) => void;
  onCancel: () => void;
  onRetry: (messageId: string) => void;
  onDeleteRound: (messageId: string) => void;
  onDeleteAssistant: (messageId: string) => void;
  onCopyAssistant: (messageId: string) => void;
  onAnalysisResume: (runId: string, resumeToken: string, option: ClarificationOption) => void;
  onAttachFiles: (files: FileList | null) => void;
}

const LS_ENTER_MODE = "tf-enter-mode";
type EnterMode = "enter-send" | "cmd-enter";

export function ChatPanel({
  sessionId,
  messages,
  busy,
  files,
  onSend,
  onCancel,
  onRetry,
  onDeleteRound,
  onDeleteAssistant,
  onCopyAssistant,
  onAnalysisResume,
  onAttachFiles,
}: Props) {
  const t = useT();
  const [draft, setDraft] = useState("");
  const [cancelling, setCancelling] = useState(false);
  const [deepThinking, setDeepThinking] = useState(false);
  const [fileWarning, setFileWarning] = useState<string | null>(null);
  const [enterMode, setEnterMode] = useState<EnterMode>(
    () => (localStorage.getItem(LS_ENTER_MODE) as EnterMode) || "enter-send"
  );
  const [showJump, setShowJump] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [mentionIndex, setMentionIndex] = useState(0);

  const messagesRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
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
    let lastScroll = 0;
    const observer = new ResizeObserver(() => {
      if (!busy || !stickToBottomRef.current) return;
      const now = performance.now();
      if (now - lastScroll < 100) return;
      lastScroll = now;
      const container = messagesRef.current;
      if (container)
        container.scrollTop = container.scrollHeight - container.clientHeight;
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, [busy]);

  useEffect(() => cancelScrollAnimation, [cancelScrollAnimation]);

  // Auto-resize the textarea to fit content, clamped to a max height.
  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    const next = Math.min(el.scrollHeight, 220);
    el.style.height = `${next}px`;
  }, [draft]);

  // ----- @mention detection -----
  const mentionMatches = useMemo(() => {
    const el = textareaRef.current;
    if (!el) return null;
    const pos = el.selectionStart;
    const before = draft.slice(0, pos);
    const at = before.lastIndexOf("@");
    if (at < 0) return null;
    const fragment = before.slice(at + 1);
    // Only treat as a mention trigger if @ starts a token (preceded by space or start)
    if (at > 0 && !/\s/.test(before[at - 1])) return null;
    if (fragment.length > 40 || /[\s\n]/.test(fragment)) return null;
    return { at, fragment };
  }, [draft]);

  const mentionItems = useMemo(() => {
    if (!mentionMatches) return [];
    const q = mentionMatches.fragment.toLowerCase();
    return files
      .filter((f) => f.name.toLowerCase().includes(q))
      .slice(0, 6);
  }, [mentionMatches, files]);

  useEffect(() => {
    setMentionIndex(0);
  }, [mentionItems]);

  function insertMention(file: FileInfo) {
    const el = textareaRef.current;
    if (!el || !mentionMatches) return;
    const at = mentionMatches.at;
    const after = draft.slice(el.selectionStart);
    const next = `${draft.slice(0, at)}@${file.name} ${after}`;
    setDraft(next);
    requestAnimationFrame(() => {
      const caret = at + file.name.length + 2;
      el.focus();
      el.setSelectionRange(caret, caret);
    });
  }

  function submit() {
    const text = draft.trim();
    if (!text || busy) return;
    setFileWarning(null);
    onSend(text, deepThinking);
    setDraft("");
  }

  function handleStop() {
    if (cancelling) return;
    setCancelling(true);
    onCancel();
  }

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    // @mention navigation
    if (mentionItems.length > 0) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setMentionIndex((i) => (i + 1) % mentionItems.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setMentionIndex((i) => (i - 1 + mentionItems.length) % mentionItems.length);
        return;
      }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
        if (mentionIndex >= 0 && mentionItems[mentionIndex]) {
          e.preventDefault();
          insertMention(mentionItems[mentionIndex]);
          return;
        }
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setMentionIndex(-1);
        return;
      }
    }

    const cmdEnter = (e.metaKey || e.ctrlKey) && e.key === "Enter";
    if (cmdEnter) {
      e.preventDefault();
      submit();
      return;
    }
    if (enterMode === "cmd-enter") {
      // Enter = newline (default textarea behavior); only Cmd/Ctrl+Enter sends
      return;
    }
    // enter-send mode
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  }

  function toggleEnterMode() {
    setEnterMode((prev) => {
      const next = prev === "enter-send" ? "cmd-enter" : "enter-send";
      localStorage.setItem(LS_ENTER_MODE, next);
      return next;
    });
  }

  function onScrollMessages(e: React.UIEvent<HTMLDivElement>) {
    const el = e.currentTarget;
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    stickToBottomRef.current = distance < 140;
    setShowJump(distance > 240);
  }

  return (
    <div className="chat">
      <div
        className="messages"
        ref={messagesRef}
        onScroll={onScrollMessages}
        onWheel={cancelScrollAnimation}
        onTouchStart={cancelScrollAnimation}
      >
        <div className="messages-content" ref={contentRef}>
          {messages.length === 0 && (
            <div className="empty-hero">
              <div className="empty-hero-icon">
                <LogoIcon size={32} />
              </div>
              <h2 className="empty-hero-title">{t("chat.heroTitle")}</h2>
              <p className="empty-hero-sub">{t("chat.heroSub")}</p>
            </div>
          )}
          {messages.filter((m) => !m.deleted).map((m, _idx, visible) => {
            const mIdx = visible.indexOf(m);
            const isLastUser =
              m.role === "user" &&
              !visible.slice(mIdx + 1).some((x) => x.role === "user");
            return (
            <MessageItem
              key={m.id}
              message={m}
              sessionId={sessionId}
              resumeDisabled={busy}
              onAnalysisResume={onAnalysisResume}
              onRetry={isLastUser ? () => onRetry(m.id) : undefined}
              onDeleteRound={m.role === "user" && !(isLastUser && busy) ? () => onDeleteRound(m.id) : undefined}
              onDeleteAssistant={m.role === "assistant" ? () => onDeleteAssistant(m.id) : undefined}
              onCopyAssistant={m.role === "assistant" ? () => onCopyAssistant(m.id) : undefined}
              onSuggestedQuestion={(question) => onSend(question, deepThinking)}
            />
            );
          })}
          <div className="messages-scroll-anchor" aria-hidden="true" />
        </div>

        {showJump && (
          <button
            type="button"
            className="jump-to-bottom"
            onClick={() => {
              setShowJump(false);
              scrollToLatest(true, 360);
            }}
            title={t("chat.backToBottom")}
            aria-label={t("chat.backToBottom")}
          >
            <ChevronDownIcon size={18} />
          </button>
        )}
      </div>
      <div className="composer">
        {fileWarning && <div className="error composer-warning">{fileWarning}</div>}
        <div
          className={`composer-field${dragging ? " dragging" : ""}`}
          onDragOver={(e) => {
            if (e.dataTransfer.types.includes("Files")) {
              e.preventDefault();
              setDragging(true);
            }
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            if (!e.dataTransfer.files || e.dataTransfer.files.length === 0) return;
            e.preventDefault();
            setDragging(false);
            onAttachFiles(e.dataTransfer.files);
          }}
        >
          {dragging && <div className="composer-drop-hint">{t("chat.dropHint")}</div>}
          <textarea
            ref={textareaRef}
            value={draft}
            placeholder={t("chat.placeholder")}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKeyDown}
            rows={1}
          />
          {mentionItems.length > 0 && mentionIndex >= 0 && (
            <div className="mention-popover">
              {mentionItems.map((f, i) => (
                <button
                  key={f.rel_path}
                  type="button"
                  className={`mention-item${i === mentionIndex ? " active" : ""}`}
                  onMouseDown={(e) => {
                    e.preventDefault();
                    insertMention(f);
                  }}
                  onMouseEnter={() => setMentionIndex(i)}
                >
                  <FileIcon size={13} />
                  <span className="mention-name">{f.name}</span>
                  <span className="mention-kind">{f.kind}</span>
                </button>
              ))}
            </div>
          )}
          <div className="composer-hint">
            <button
              type="button"
              className="enter-mode-btn"
              onClick={toggleEnterMode}
              title={
                enterMode === "enter-send"
                  ? t("chat.enterModeTipEnter")
                  : t("chat.enterModeTipCmd")
              }
            >
              <CornerDownLeftIcon size={12} />
              {enterMode === "enter-send" ? t("chat.enterSend") : t("chat.cmdSend")}
            </button>
          </div>
          <button
            className={`composer-deep-btn${deepThinking ? " active" : ""}`}
            onClick={() => setDeepThinking(!deepThinking)}
            title={t("chat.deepThinkingTip")}
            aria-label={t("chat.deepThinking")}
          >
            <BrainIcon size={16} />
          </button>
          {busy ? (
            <button
              className="icon-btn stop-btn composer-btn"
              onClick={handleStop}
              disabled={cancelling}
              title={t("chat.stopTip")}
              aria-label={t("chat.stop")}
            >
              <SquareIcon size={13} />
            </button>
          ) : (
            <button
              className="icon-btn send-btn composer-btn"
              onClick={submit}
              disabled={!draft.trim()}
              title={enterMode === "enter-send" ? t("chat.sendEnter") : t("chat.sendCmd")}
              aria-label={t("chat.send")}
            >
              <SendIcon size={15} />
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
