import { useState } from "react";

interface Props {
  trace: string[];
  running: boolean;
}

/** Collapsible execution log. No per-stage labels — just the live log lines. */
export function ProgressTrace({ trace, running }: Props) {
  const [expanded, setExpanded] = useState(false);

  const latest = trace.length > 0 ? trace[trace.length - 1] : "";

  return (
    <div className="trace">
      <div className="trace-head">
        <span className={`trace-status ${running ? "running" : "done"}`}>
          {running ? "执行中" : "已完成"}
        </span>
        {running && latest && <span className="trace-latest">{latest}</span>}
        {trace.length > 0 && (
          <button className="link-btn" onClick={() => setExpanded((v) => !v)}>
            {expanded ? "隐藏日志" : `执行日志 (${trace.length})`}
          </button>
        )}
      </div>
      {expanded && <pre className="trace-log">{trace.join("\n")}</pre>}
    </div>
  );
}
