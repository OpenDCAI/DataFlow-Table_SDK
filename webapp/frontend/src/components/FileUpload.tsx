import { useRef, useState } from "react";
import type { ArtifactInfo, FileInfo } from "../types";
import { deleteFile, uploadFiles } from "../api";

interface Props {
  sessionId: string;
  files: FileInfo[];
  results: ArtifactInfo[];
  selected: Set<string>;
  onUploaded: (files: FileInfo[]) => void;
  onDeleted: (relPath: string) => void;
  onToggle: (relPath: string) => void;
  onToggleAll: (checked: boolean) => void;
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
  onUploaded,
  onDeleted,
  onToggle,
  onToggleAll,
}: Props) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleFiles(list: FileList | null) {
    if (!list || list.length === 0) return;
    setBusy(true);
    setError(null);
    try {
      const saved = await uploadFiles(sessionId, list);
      onUploaded(saved);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      if (inputRef.current) inputRef.current.value = "";
    }
  }

  async function handleDelete(relPath: string) {
    try {
      await deleteFile(sessionId, relPath);
      onDeleted(relPath);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  const allChecked = files.length > 0 && files.every((f) => selected.has(f.rel_path));

  return (
    <div className="panel">
      <h3>待处理文件</h3>
      <div
        className="dropzone"
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => {
          e.preventDefault();
          handleFiles(e.dataTransfer.files);
        }}
        onClick={() => inputRef.current?.click()}
      >
        {busy ? "上传中…" : "拖拽文件到此处，或点击选择"}
        <input
          ref={inputRef}
          type="file"
          multiple
          hidden
          onChange={(e) => handleFiles(e.target.files)}
        />
      </div>
      {error && <div className="error">{error}</div>}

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
              <span className="muted"> · {humanSize(f.size_bytes)}</span>
            </label>
            <button
              className="delete-btn"
              title="删除"
              onClick={() => handleDelete(f.rel_path)}
            >
              ×
            </button>
          </li>
        ))}
      </ul>

      {results.length > 0 && (
        <>
          <h3 className="results-heading">结果文件（可继续处理）</h3>
          <ul className="file-list">
            {results.map((r) => (
              <li key={r.rel_path}>
                <label className="file-row">
                  <input
                    type="checkbox"
                    checked={selected.has(r.rel_path)}
                    onChange={() => onToggle(r.rel_path)}
                  />
                  <span className="badge">{r.kind}</span>
                  <span className="file-name">{baseName(r.rel_path)}</span>
                  <span className="muted"> · {humanSize(r.size_bytes)}</span>
                </label>
              </li>
            ))}
          </ul>
        </>
      )}

      {(files.length > 0 || results.length > 0) && (
        <div className="muted hint-small">
          {selected.size > 0
            ? `已选 ${selected.size} 个文件参与处理`
            : "未勾选时默认使用全部上传文件"}
        </div>
      )}
    </div>
  );
}
