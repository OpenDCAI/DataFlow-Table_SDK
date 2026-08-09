import { useState } from "react";
import type { ArtifactInfo, FileInfo } from "../types";
import { deleteFile } from "../api";
import {
  ChevronDownIcon,
  ChevronRightIcon,
  EyeIcon,
  TrashIcon,
} from "./Icons";

interface Props {
  sessionId: string;
  files: FileInfo[];
  results: ArtifactInfo[];
  selected: Set<string>;
  filesCollapsed: boolean;
  resultsCollapsed: boolean;
  onDeleted: (relPath: string) => void;
  onToggle: (relPath: string) => void;
  onToggleAll: (checked: boolean) => void;
  onToggleFilesCollapse: () => void;
  onToggleResultsCollapse: () => void;
  onPreview: (relPath: string) => void;
}

function humanSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function baseName(relPath: string): string {
  const parts = relPath.split("/");
  return parts[parts.length - 1] || relPath;
}

export function FileUpload({
  sessionId,
  files,
  results,
  selected,
  filesCollapsed,
  resultsCollapsed,
  onDeleted,
  onToggle,
  onToggleAll,
  onToggleFilesCollapse,
  onToggleResultsCollapse,
  onPreview,
}: Props) {
  const [error, setError] = useState<string | null>(null);

  async function handleDelete(relPath: string) {
    try {
      await deleteFile(sessionId, relPath);
      onDeleted(relPath);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  const allChecked = files.length > 0 && files.every((f) => selected.has(f.rel_path));

  // 数据预览（可视化）生成的图表产物（charts/ 与 visualization/ 下的文件）
  // 不属于可继续处理的结果数据，从结果列表中过滤掉。
  const isVisualizationArtifact = (relPath: string) =>
    relPath.startsWith("charts/") || relPath.startsWith("visualization/");
  const visibleResults = results.filter((r) => !isVisualizationArtifact(r.rel_path));

  return (
    <div className="panel">
      {error && <div className="error">{error}</div>}

      <div className="section-header">
        <h3>上传文件</h3>
        <button
          className="icon-action-btn"
          onClick={onToggleFilesCollapse}
          title={filesCollapsed ? "展开" : "折叠"}
        >
          {filesCollapsed ? <ChevronRightIcon size={14} /> : <ChevronDownIcon size={14} />}
        </button>
      </div>

      {!filesCollapsed && (
        <>
          {files.length > 0 && (
            <label className="select-all">
              <input
                type="checkbox"
                checked={allChecked}
                onChange={(e) => onToggleAll(e.target.checked)}
              />
              全选（用于本次处理）
            </label>
          )}

          <ul className="file-list">
            {files.length === 0 && <li className="muted">暂无文件</li>}
            {files.map((f) => (
              <li key={f.rel_path}>
                <label className="file-row">
                  <input
                    type="checkbox"
                    checked={selected.has(f.rel_path)}
                    onChange={() => onToggle(f.rel_path)}
                  />
                  <span className="badge">{f.kind}</span>
                  <span className="file-name">{f.name}</span>
                  <span className="file-size"> · {humanSize(f.size_bytes)}</span>
                </label>
                <div className="file-actions">
                  <button
                    className="icon-action-btn"
                    title="预览"
                    onClick={() => onPreview(f.rel_path)}
                  >
                    <EyeIcon size={13} />
                  </button>
                  <button
                    className="delete-btn"
                    title="删除"
                    onClick={() => handleDelete(f.rel_path)}
                  >
                    <TrashIcon size={13} />
                  </button>
                </div>
              </li>
            ))}
          </ul>
        </>
      )}

      {visibleResults.length > 0 && (
        <>
          <div className="section-header">
            <h3 className="results-heading">结果文件（可继续处理）</h3>
            <button
              className="icon-action-btn"
              onClick={onToggleResultsCollapse}
              title={resultsCollapsed ? "展开" : "折叠"}
            >
              {resultsCollapsed ? <ChevronRightIcon size={14} /> : <ChevronDownIcon size={14} />}
            </button>
          </div>

          {!resultsCollapsed && (
            <ul className="file-list">
              {visibleResults.map((r) => (
                <li key={r.rel_path}>
                  <label className="file-row">
                    <input
                      type="checkbox"
                      checked={selected.has(r.rel_path)}
                      onChange={() => onToggle(r.rel_path)}
                    />
                    <span className="badge">{r.kind}</span>
                    <span className="file-name">{baseName(r.rel_path)}</span>
                    <span className="file-size"> · {humanSize(r.size_bytes)}</span>
                  </label>
                  <div className="file-actions">
                    <button
                      className="icon-action-btn"
                      title="预览"
                      onClick={() => onPreview(r.rel_path)}
                    >
                      <EyeIcon size={13} />
                    </button>
                    <span className="delete-btn-placeholder" />
                  </div>
                </li>
              ))}
            </ul>
          )}
        </>
      )}

      {files.length > 0 && !filesCollapsed && selected.size > 0 && (
        <div className="muted hint-small">
          已选 {selected.size} 个文件参与处理
        </div>
      )}
    </div>
  );
}
