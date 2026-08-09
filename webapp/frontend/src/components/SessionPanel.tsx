import { useState } from "react";
import type { SessionSummary } from "../types";
import {
  MessageSquareIcon,
  PlusIcon,
  TrashIcon,
} from "./Icons";

interface Props {
  sessions: SessionSummary[];
  activeSessionId: string | null;
  busy: boolean;
  onNewSession: () => void;
  onSelectSession: (sid: string) => void;
  onDeleteSession: (sid: string) => void;
}

export function SessionPanel({
  sessions,
  activeSessionId,
  busy,
  onNewSession,
  onSelectSession,
  onDeleteSession,
}: Props) {
  const [confirmingId, setConfirmingId] = useState<string | null>(null);

  return (
    <div className="panel">
      <div className="section-header">
        <h3>
          <MessageSquareIcon size={13} /> 会话
        </h3>
        <div className="section-header-actions">
          <button
            className="icon-action-btn"
            onClick={onNewSession}
            disabled={busy}
            title={busy ? "请等待当前任务完成" : "新建会话"}
            aria-label="新建会话"
          >
            <PlusIcon size={14} />
          </button>
        </div>
      </div>

      <ul className="session-list">
        {sessions.length === 0 && <li className="muted">暂无会话</li>}
        {sessions.map((s) => {
          const isActive = s.session_id === activeSessionId;
          const isConfirming = confirmingId === s.session_id;
          return (
            <li
              key={s.session_id}
              className={`session-item ${isActive ? "active" : ""}`}
            >
              <button
                className="session-main"
                onClick={() => !isActive && onSelectSession(s.session_id)}
                disabled={busy || isActive}
                title={isActive ? "当前会话" : "切换到此会话"}
              >
                <span className="session-title">{s.title}</span>
              </button>
              {isConfirming ? (
                <div className="session-confirm">
                  <button
                    className="session-confirm-yes"
                    onClick={() => {
                      setConfirmingId(null);
                      onDeleteSession(s.session_id);
                    }}
                  >
                    删除
                  </button>
                  <button
                    className="session-confirm-no"
                    onClick={() => setConfirmingId(null)}
                  >
                    取消
                  </button>
                </div>
              ) : (
                <button
                  className="delete-btn"
                  title="删除会话（含其文件与结果）"
                  onClick={() => setConfirmingId(s.session_id)}
                  disabled={busy}
                >
                  <TrashIcon size={13} />
                </button>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
