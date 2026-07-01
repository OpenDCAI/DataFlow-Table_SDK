import { downloadUrl } from "../api";
import type { ArtifactPreview } from "../types";

interface Props {
  sessionId: string;
  previews: ArtifactPreview[];
}

function valueText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function ArtifactDataPreview({ sessionId, previews }: Props) {
  if (previews.length === 0) return null;

  return (
    <div className="message-data-previews">
      {previews.map(({ artifact, preview }) => {
        const columns = preview.head[0]
          ? Object.keys(preview.head[0])
          : preview.columns.map((col) => col.name);
        return (
          <div className="message-data-preview" key={artifact.rel_path}>
            <div className="message-data-preview-header">
              <div className="message-data-preview-title">
                <strong>{preview.name}</strong>
                <span>
                  {preview.rows} 行 · {preview.column_count} 列
                  {preview.truncated ? ` · 仅显示前 ${preview.head.length} 行` : ""}
                </span>
              </div>
              <a href={downloadUrl(sessionId, artifact.rel_path)} download>
                下载完整文件
              </a>
            </div>
            <div className="message-preview-table-wrap">
              <table className="message-preview-table">
                <thead>
                  <tr>
                    {columns.map((col) => (
                      <th key={col}>{col}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {preview.head.length > 0 ? (
                    preview.head.map((row, idx) => (
                      <tr key={idx}>
                        {columns.map((col) => (
                          <td key={col}>{valueText(row[col])}</td>
                        ))}
                      </tr>
                    ))
                  ) : (
                    <tr>
                      <td colSpan={Math.max(columns.length, 1)}>空结果</td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        );
      })}
    </div>
  );
}
