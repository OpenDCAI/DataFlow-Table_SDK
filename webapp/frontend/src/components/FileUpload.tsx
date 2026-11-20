import type { ArtifactInfo, FileInfo } from "../types";
import { deleteArtifact, deleteFile } from "../api";
import {
  ChevronDownIcon,
  ChevronRightIcon,
  EyeIcon,
  TrashIcon,
} from "./Icons";
import { useToast } from "./Toast";
import { useT } from "../lib/i18n";

interface Props {
  sessionId: string;
  files: FileInfo[];
  results: ArtifactInfo[];
  selected: Set<string>;
  filesCollapsed: boolean;
  resultsCollapsed: boolean;
  onDeleted: (relPath: string) => void;
  onResultDeleted: (relPath: string) => void;
  onRestoreFile: (file: FileInfo, wasSelected: boolean) => void;
  onRestoreResult: (artifact: ArtifactInfo, wasSelected: boolean) => void;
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
  onResultDeleted,
  onRestoreFile,
  onRestoreResult,
  onToggle,
  onToggleAll,
  onToggleFilesCollapse,
  onToggleResultsCollapse,
  onPreview,
}: Props) {
  const { showToast } = useToast();
  const t = useT();

  // Optimistic removal with a 5s undo window: the item disappears from the UI
  // immediately, the backend delete is deferred, and "撤销" restores it.
  function handleDelete(relPath: string) {
    const file = files.find((f) => f.rel_path === relPath);
    if (!file) return;
    const wasSelected = selected.has(relPath);
    onDeleted(relPath);
    let undone = false;
    const timer = window.setTimeout(() => {
      if (!undone) {
        deleteFile(sessionId, relPath).catch(() =>
          showToast({ message: t("files.deleteFailed"), kind: "error" })
        );
      }
    }, 5000);
    showToast({
      message: t("files.deleted", { name: file.name }),
      kind: "info",
      duration: 5500,
      action: {
        label: t("common.undo"),
        onClick: () => {
          undone = true;
          window.clearTimeout(timer);
          onRestoreFile(file, wasSelected);
        },
      },
    });
  }

  function handleDeleteResult(relPath: string) {
    const artifact = results.find((r) => r.rel_path === relPath);
    if (!artifact) return;
    const wasSelected = selected.has(relPath);
    onResultDeleted(relPath);
    let undone = false;
    const timer = window.setTimeout(() => {
      if (!undone) {
        deleteArtifact(sessionId, relPath).catch(() =>
          showToast({ message: t("files.deleteFailed"), kind: "error" })
        );
      }
    }, 5000);
    const baseName = relPath.split("/").pop() || relPath;
    showToast({
      message: t("files.deleted", { name: baseName }),
      kind: "info",
      duration: 5500,
      action: {
        label: t("common.undo"),
        onClick: () => {
          undone = true;
          window.clearTimeout(timer);
          onRestoreResult(artifact, wasSelected);
        },
      },
    });
  }

  const allChecked = files.length > 0 && files.every((f) => selected.has(f.rel_path));

  // 数据预览（可视化）生成的图表产物（charts/ 与 visualization/ 下的文件）
  // 不属于可继续处理的结果数据，从结果列表中过滤掉。
  const isVisualizationArtifact = (relPath: string) =>
    relPath.startsWith("charts/") || relPath.startsWith("visualization/");
  const visibleResults = results.filter((r) => !isVisualizationArtifact(r.rel_path));

  return (
    <div className="panel">
      <div className="section-header">
        <h3>{t("files.uploadTitle")}</h3>
        <button
          className="icon-action-btn"
          onClick={onToggleFilesCollapse}
          title={filesCollapsed ? t("common.expand") : t("common.collapse")}
        >
          {filesCollapsed ? <ChevronRightIcon size={14} /> : <ChevronDownIcon size={14} />}
        </button>
      </div>

      {files.length > 0 && selected.size > 0 && (
        <div className="muted hint-small">
          {t("files.selectedCount", { count: selected.size })}
        </div>
      )}

      {!filesCollapsed && (
        <>
          {files.length > 0 && (
            <label className="select-all">
              <input
                type="checkbox"
                checked={allChecked}
                onChange={(e) => onToggleAll(e.target.checked)}
              />
              {t("files.selectAll")}
            </label>
          )}

          <ul className="file-list">
            {files.length === 0 && <li className="muted">{t("files.empty")}</li>}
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
                    title={t("common.preview")}
                    onClick={() => onPreview(f.rel_path)}
                  >
                    <EyeIcon size={13} />
                  </button>
                  <button
                    className="delete-btn"
                    title={t("common.delete")}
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
            <h3 className="results-heading">{t("files.resultsTitle")}</h3>
            <button
              className="icon-action-btn"
              onClick={onToggleResultsCollapse}
              title={resultsCollapsed ? t("common.expand") : t("common.collapse")}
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
                      title={t("common.preview")}
                      onClick={() => onPreview(r.rel_path)}
                    >
                      <EyeIcon size={13} />
                    </button>
                    <button
                      className="delete-btn"
                      title={t("common.delete")}
                      onClick={() => handleDeleteResult(r.rel_path)}
                    >
                      <TrashIcon size={13} />
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}
