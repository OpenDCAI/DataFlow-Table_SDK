import type { ArtifactInfo } from "../types";
import { downloadUrl } from "../api";
import { ChartArtifactPreview } from "./ChartArtifactPreview";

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
        {artifacts.map((a) => {
          const isImage = a.kind === "image";
          const isVisualizationSpec =
            a.kind === "json" && a.rel_path.startsWith("visualization/");
          return (
            <div key={a.rel_path} className="artifact-entry">
              {isVisualizationSpec && (
                <ChartArtifactPreview sessionId={sessionId} artifact={a} />
              )}
              <a
                className={`artifact-card${isImage ? " artifact-card-image" : ""}`}
                href={downloadUrl(sessionId, a.rel_path)}
                download={isImage ? undefined : true}
                target={isImage ? "_blank" : undefined}
                rel={isImage ? "noreferrer" : undefined}
                title={a.rel_path}
              >
                {isImage ? (
                  <img
                    className="artifact-thumb"
                    src={downloadUrl(sessionId, a.rel_path)}
                    alt={fileName(a.rel_path)}
                  />
                ) : (
                  <span className="artifact-icon">
                    {a.kind === "report"
                      ? "📋"
                      : a.kind === "csv" || a.kind === "excel"
                      ? "📊"
                      : "📄"}
                  </span>
                )}
                <span className="artifact-meta">
                  <span className="artifact-name">
                    {a.kind === "report" ? "分析报告 (report.md)" : fileName(a.rel_path)}
                  </span>
                  <span className="artifact-sub">
                    {a.kind} · {humanSize(a.size_bytes)}
                  </span>
                </span>
                <span className="artifact-dl">{isImage ? "打开" : "下载"}</span>
              </a>
            </div>
          );
        })}
      </div>
    </div>
  );
}
