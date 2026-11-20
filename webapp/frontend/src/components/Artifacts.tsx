import { Suspense, lazy, useState } from "react";
import type { ArtifactInfo, ArtifactPreview } from "../types";
import { downloadUrl } from "../api";

// echarts is heavy (~1MB). Lazy-load the chart preview so it stays out of the
// main bundle and is only fetched when a visualization artifact actually renders.
const ChartArtifactPreview = lazy(() =>
  import("./ChartArtifactPreview").then((m) => ({ default: m.ChartArtifactPreview }))
);
import {
  DownloadIcon,
  EyeIcon,
  EyeOffIcon,
  FileTextIcon,
  FileSpreadsheetIcon,
  FileIcon,
  ImageIcon,
  PackageIcon,
  TableIcon,
} from "./Icons";
import { useT } from "../lib/i18n";

interface Props {
  sessionId: string;
  artifacts: ArtifactInfo[];
  previews?: ArtifactPreview[];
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

function valueText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function ArtifactTypeIcon({ kind }: { kind: string }) {
  if (kind === "report") return <FileTextIcon size={18} />;
  if (kind === "csv" || kind === "excel") return <FileSpreadsheetIcon size={18} />;
  if (kind === "image") return <ImageIcon size={18} />;
  if (kind === "json") return <TableIcon size={18} />;
  return <FileIcon size={18} />;
}

export function Artifacts({ sessionId, artifacts, previews = [] }: Props) {
  const t = useT();
  const [expanded, setExpanded] = useState<Set<string>>(new Set());

  if (artifacts.length === 0) return null;

  const previewMap = new Map(previews.map((p) => [p.artifact.rel_path, p]));

  function toggle(relPath: string) {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(relPath)) next.delete(relPath);
      else next.add(relPath);
      return next;
    });
  }

  return (
    <div className="artifacts">
      <div className="artifacts-title">
        <PackageIcon size={14} />
        <span>{t("artifacts.title")}</span>
      </div>
      <div className="artifact-grid">
        {artifacts.map((a) => {
          const isImage = a.kind === "image";
          const isVisualizationSpec =
            a.kind === "json" && a.rel_path.startsWith("visualization/");
          const preview = previewMap.get(a.rel_path);
          const canPreview = !!preview;
          const isOpen = expanded.has(a.rel_path);

          return (
            <div key={a.rel_path} className="artifact-entry">
              {isVisualizationSpec && (
                <Suspense fallback={null}>
                  <ChartArtifactPreview sessionId={sessionId} artifact={a} />
                </Suspense>
              )}
              <div
                className={`artifact-card${canPreview ? " artifact-card-expandable" : ""}`}
                onClick={canPreview ? () => toggle(a.rel_path) : undefined}
                role={canPreview ? "button" : undefined}
              >
                <span className="artifact-icon">
                  <ArtifactTypeIcon kind={a.kind} />
                </span>
                <span className="artifact-meta">
                  <span className="artifact-name">
                    {a.kind === "report" ? t("artifacts.report") : fileName(a.rel_path)}
                  </span>
                  <span className="artifact-sub">
                    {a.kind} · {humanSize(a.size_bytes)}
                    {canPreview && preview
                      ? t("artifacts.dims", {
                          rows: preview.preview.rows,
                          cols: preview.preview.column_count,
                        })
                      : ""}
                  </span>
                </span>
                {canPreview ? (
                  <span
                    className="artifact-action-btn"
                    title={isOpen ? t("common.collapse") : t("common.preview")}
                  >
                    {isOpen ? <EyeOffIcon size={16} /> : <EyeIcon size={16} />}
                  </span>
                ) : (
                  <span className="artifact-action-placeholder" />
                )}
                {isVisualizationSpec ? (
                  <span className="artifact-action-placeholder" />
                ) : (
                  <a
                    className="artifact-action-btn"
                    href={downloadUrl(sessionId, a.rel_path)}
                    download={isImage ? undefined : true}
                    target={isImage ? "_blank" : undefined}
                    rel={isImage ? "noreferrer" : undefined}
                    title={isImage ? t("common.open") : t("common.download")}
                    onClick={(e) => e.stopPropagation()}
                  >
                    <DownloadIcon size={16} />
                  </a>
                )}
              </div>
              {canPreview && isOpen && preview && (
                <div className="artifact-preview-panel">
                  <div className="message-preview-table-wrap">
                    <table className="message-preview-table">
                      <thead>
                        <tr>
                          {preview.preview.head[0]
                            ? Object.keys(preview.preview.head[0]).map((col) => (
                                <th key={col}>{col}</th>
                              ))
                            : preview.preview.columns.map((col) => (
                                <th key={col.name}>{col.name}</th>
                              ))}
                        </tr>
                      </thead>
                      <tbody>
                        {preview.preview.head.length > 0 ? (
                          preview.preview.head.map((row, idx) => (
                            <tr key={idx}>
                              {preview.preview.head[0]
                                ? Object.keys(preview.preview.head[0]).map((col) => (
                                    <td key={col}>{valueText(row[col])}</td>
                                  ))
                                : preview.preview.columns.map((col) => (
                                    <td key={col.name}>{valueText(row[col.name])}</td>
                                  ))}
                            </tr>
                          ))
                        ) : (
                          <tr>
                            <td colSpan={Math.max(preview.preview.column_count, 1)}>
                              {t("artifacts.empty")}
                            </td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
