import { useState } from "react";

interface Props {
  trace: string[];
  running: boolean;
}

interface StageEntry {
  time: string;
  stage: string;
  status: string;
}

/** Map a raw progress log line to a user-friendly Chinese status.
 *
 * Each module emits granular INFO logs. This function translates them into
 * user-facing stage labels. Lines that don't match any pattern return null
 * (filtered out). Generic "stage X done" from stage_tools is skipped to
 * avoid duplicates with module-level done logs.
 */
function parseProgress(line: string): string | null {
  if (!line) return null;
  const l = line.toLowerCase();

  // --- Fast path (lightweight model-generated quick operations) ---
  if (l.includes("fast_path start")) return "正在快速处理…";
  if (l.includes("fast_path generating code")) return "正在生成处理脚本…";
  if (l.includes("fast_path executing script")) return "正在执行处理…";
  if (l.includes("fast_path done")) return "快速处理完成";
  if (l.includes("fast_path fell back to router")) return "已转交路由处理";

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

  // --- Extraction done (keep after processing rules to avoid false match) ---
  if (l.includes("extraction done:")) return "数据提取完成";

  // --- System events ---
  if (l.includes("cancelled")) return "任务已中断";
  if (l.includes("started local") && l.includes("proxy")) return "正在连接本地服务…";

  // Skip generic stage_tools logs to avoid duplicates
  if (l.startsWith("stage ") && l.includes("done")) return null;

  return null;
}

/** Derive the stage name from a log line. */
function stageName(line: string): string {
  const l = line.toLowerCase();
  if (l.includes("fast_path")) return "快处理";
  if (l.includes("router")) return "路由";
  if (l.includes("extraction")) return "取数";
  if (l.includes("processing")) return "处理";
  if (l.includes("analysis")) return "分析";
  if (l.includes("visualization")) return "可视化";
  if (l.includes("proxy")) return "系统";
  return "系统";
}

/** Convert raw trace lines into user-friendly stage entries, filtering noise. */
function buildStages(trace: string[]): StageEntry[] {
  const stages: StageEntry[] = [];
  for (let i = 0; i < trace.length; i++) {
    const line = trace[i];
    const status = parseProgress(line);
    if (!status) continue; // skip lines that don't map to a known stage
    const time = formatTraceTime(i, trace.length);
    stages.push({ time, stage: stageName(line), status });
  }
  return stages;
}

/** Approximate timing: use log index as a rough sequence indicator. */
function formatTraceTime(index: number, _total: number): string {
  // We don't have real timestamps in trace lines; use step number.
  return `步骤 ${index + 1}`;
}

/** Collapsible execution progress. Shows translated stage info, not raw logs. */
export function ProgressTrace({ trace, running }: Props) {
  const [expanded, setExpanded] = useState(false);

  const stages = buildStages(trace);
  const latestStatus = stages.length > 0 ? stages[stages.length - 1].status : "";

  return (
    <div className="trace">
      <div className="trace-head">
        <span className={`trace-status ${running ? "running" : "done"}`}>
          {running ? "执行中" : "已完成"}
        </span>
        {running && latestStatus && <span className="trace-latest">{latestStatus}</span>}
        {stages.length > 0 && (
          <button className="link-btn" onClick={() => setExpanded((v) => !v)}>
            {expanded ? "收起详情" : `执行详情 (${stages.length})`}
          </button>
        )}
      </div>
      {expanded && (
        <div className="trace-stages">
          {stages.map((entry, idx) => (
            <div key={idx} className="trace-stage-entry">
              <span className="trace-stage-time">{entry.time}</span>
              <span className="trace-stage-badge">{entry.stage}</span>
              <span className="trace-stage-status">{entry.status}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
