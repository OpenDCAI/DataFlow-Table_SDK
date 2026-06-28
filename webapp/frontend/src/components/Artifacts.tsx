import type { ArtifactInfo } from "../types";
import { downloadUrl } from "../api";

interface Props {
  sessionId: string;
  artifacts: ArtifactInfo[];
}

function humanSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function fileName(relPath: string): string {
  const parts = relPath.split("/");
  return parts[parts.length - 1] || relPath;
}

export function Artifacts({ sessionId, artifacts }: Props) {
  if (artifacts.length === 0) return null;

  return (
    <div className="artifacts">
      <div className="artifacts-title">处理结果</div>
      <div className="artifact-grid">
        {artifacts.map((a) => (
          <a
            key={a.rel_path}
            className="artifact-card"
            href={downloadUrl(sessionId, a.rel_path)}
            download
            title={a.rel_path}
          >
            <span className="artifact-icon">
              {a.kind === "report"
                ? "📋"
                : a.kind === "csv" || a.kind === "excel"
                ? "📊"
                : "📄"}
            </span>
            <span className="artifact-meta">
              <span className="artifact-name">
                {a.kind === "report" ? "分析报告 (report.md)" : fileName(a.rel_path)}
              </span>
              <span className="artifact-sub">
                {a.kind} · {humanSize(a.size_bytes)}
              </span>
            </span>
            <span className="artifact-dl">下载</span>
          </a>
        ))}
      </div>
    </div>
  );
}
