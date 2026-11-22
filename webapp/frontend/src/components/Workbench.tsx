import { useEffect, useRef, useState, type ReactNode } from "react";
import type { CodeStep } from "./CodePanel";
import { CodePanel } from "./CodePanel";
import { useT } from "../lib/i18n";
import { BarChartIcon, FileIcon, TerminalIcon } from "./Icons";

export type WorkbenchTab = "data" | "code" | "files";

interface Props {
  codeSteps: CodeStep[];
  running: boolean;
  /** Rendered inside the data tab (preview + quick chart). */
  dataPanel: ReactNode;
  /** Rendered inside the files tab (uploads + results). */
  filesPanel: ReactNode;
  /** Count shown as a badge on the files tab. */
  fileCount?: number;
  /** Starting tab. Only affects the first render (tests / static rendering). */
  initialTab?: WorkbenchTab;
}

/**
 * Right-hand workbench ("TableFlow Computer", plan §3.1).
 *
 * Tabs follow the agent rather than the mouse: when a new code block arrives
 * mid-run the panel switches to the code tab by itself, so the user sees what
 * is being written without hunting for it. Switching tabs manually pins the
 * choice and surfaces a "back to live" affordance — the same jump-to-live
 * contract Manus uses, so auto-follow never fights the user.
 */
export function Workbench({
  codeSteps,
  running,
  dataPanel,
  filesPanel,
  fileCount = 0,
  initialTab = "data",
}: Props) {
  const t = useT();
  const [tab, setTab] = useState<WorkbenchTab>(initialTab);
  const [pinned, setPinned] = useState(false);
  const [unseenCode, setUnseenCode] = useState(0);
  const lastCodeId = useRef<string | null>(null);

  const latestCodeId = codeSteps.length > 0 ? codeSteps[codeSteps.length - 1].id : null;

  useEffect(() => {
    if (!latestCodeId || latestCodeId === lastCodeId.current) return;
    lastCodeId.current = latestCodeId;
    // Only chase live activity: restoring a finished transcript must not yank
    // the panel away from whatever the user opened.
    if (!running) return;
    if (pinned) {
      setUnseenCode((n) => n + 1);
      return;
    }
    setTab("code");
  }, [latestCodeId, running, pinned]);

  useEffect(() => {
    if (tab === "code") setUnseenCode(0);
  }, [tab, codeSteps.length]);

  function selectTab(next: WorkbenchTab) {
    setTab(next);
    // Manual navigation wins until the user asks to follow again.
    setPinned(next !== "code");
    if (next === "code") setUnseenCode(0);
  }

  const tabs: { id: WorkbenchTab; label: string; icon: ReactNode; badge?: number }[] = [
    { id: "data", label: t("workbench.data"), icon: <BarChartIcon size={13} /> },
    {
      id: "code",
      label: t("workbench.code"),
      icon: <TerminalIcon size={13} />,
      badge: unseenCode || undefined,
    },
    {
      id: "files",
      label: t("workbench.files"),
      icon: <FileIcon size={13} />,
      badge: fileCount || undefined,
    },
  ];

  return (
    <div className="workbench">
      <div className="workbench-tabs" role="tablist">
        {tabs.map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            aria-selected={tab === item.id}
            className={`workbench-tab ${tab === item.id ? "active" : ""}`}
            onClick={() => selectTab(item.id)}
          >
            {item.icon}
            <span>{item.label}</span>
            {item.badge ? <span className="workbench-badge">{item.badge}</span> : null}
          </button>
        ))}
        {pinned && running && (
          <button
            type="button"
            className="workbench-live"
            onClick={() => {
              setPinned(false);
              setTab("code");
              setUnseenCode(0);
            }}
            title={t("workbench.backToLiveTip")}
          >
            <span className="workbench-live-dot" />
            {t("workbench.backToLive")}
          </button>
        )}
      </div>

      <div className="workbench-body">
        {/* Panels stay mounted: the data tab holds chart/scroll state that is
            expensive to rebuild, and auto-follow switches tabs frequently. */}
        <div className="workbench-pane" hidden={tab !== "data"}>
          {dataPanel}
        </div>
        <div className="workbench-pane" hidden={tab !== "code"}>
          <CodePanel steps={codeSteps} running={running} />
        </div>
        <div className="workbench-pane" hidden={tab !== "files"}>
          {filesPanel}
        </div>
      </div>
    </div>
  );
}
