import { useState } from "react";
import type { SessionSummary } from "../types";
import {
  MessageSquareIcon,
  PlusIcon,
  TrashIcon,
} from "./Icons";
import { useT, type Translate } from "../lib/i18n";

interface Props {
  sessions: SessionSummary[];
  activeSessionId: string | null;
  busy: boolean;
  onNewSession: () => void;
  onSelectSession: (sid: string) => void;
  onDeleteSession: (sid: string) => void;
}

/** A session with no user message yet has no derived title: show a localized
 *  placeholder. Older backends (and session.json files written by them) sent
 *  the Chinese literal, so that is treated as "untitled" too rather than
 *  leaving a stray Chinese row in the English UI. */
function sessionTitle(title: string | undefined, t: Translate): string {
  const text = (title ?? "").trim();
  if (!text || text === "新会话") return t("session.untitled");
  return text;
}

export function SessionPanel({
  sessions,
  activeSessionId,
  busy,
  onNewSession,
  onSelectSession,
  onDeleteSession,
}: Props) {
  const t = useT();
  const [confirmingId, setConfirmingId] = useState<string | null>(null);

  return (
    <div className="panel">
      <div className="section-header">
        <h3>
          <MessageSquareIcon size={13} /> {t("session.title")}
        </h3>
        <div className="section-header-actions">
          <button
            className="icon-action-btn"
            onClick={onNewSession}
            disabled={busy}
            title={busy ? t("session.waitBusy") : t("session.new")}
            aria-label={t("session.new")}
          >
            <PlusIcon size={14} />
          </button>
        </div>
      </div>

      <ul className="session-list">
        {sessions.length === 0 && <li className="muted">{t("session.empty")}</li>}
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
                title={isActive ? t("session.current") : t("session.switch")}
              >
                <span className="session-title">
                  {sessionTitle(s.title, t)}
                </span>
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
                    {t("common.delete")}
                  </button>
                  <button
                    className="session-confirm-no"
                    onClick={() => setConfirmingId(null)}
                  >
                    {t("common.cancel")}
                  </button>
                </div>
              ) : (
                <button
                  className="delete-btn"
                  title={t("session.deleteTip")}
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
