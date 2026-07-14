import { useEffect, useMemo, useState } from "react";
import { downloadUrl } from "../api";
import type {
  ArtifactInfo,
  ChartRecommendation,
  ChartRequest,
  ChartResponse,
  DataPreview,
  FileInfo,
} from "../types";
import {
  BarChartIcon,
  ChevronDownIcon,
  ChevronRightIcon,
  ChevronUpIcon,
  EyeIcon,
  EyeOffIcon,
} from "./Icons";

interface Props {
  sessionId: string;
  files: FileInfo[];
  results: ArtifactInfo[];
  preview: DataPreview | null;
  previewPath: string | null;
  recommendations: ChartRecommendation[];
  charts: ChartResponse[];
  loading: boolean;
  error: string | null;
  onPreview: (relPath: string, sheet?: string) => void;
  onRecommend: (relPath: string) => void;
  onCreateChart: (request: ChartRequest) => void;
  onCollapse: () => void;
}

const CHART_TYPES = [
  { value: "bar", label: "柱状图" },
  { value: "line", label: "折线图" },
  { value: "scatter", label: "散点图" },
  { value: "histogram", label: "直方图" },
];

function valueText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function fileLabel(file: FileInfo | ArtifactInfo): string {
  const name = "name" in file ? file.name : (file.rel_path.split("/").pop() || file.rel_path);
  return `${name} · ${file.kind}`;
}

export function VisualizationPanel({
  sessionId,
  files,
  results,
  preview,
  previewPath,
  recommendations,
  charts,
  loading,
  error,
  onPreview,
  onRecommend,
  onCreateChart,
  onCollapse,
}: Props) {
  const [activePath, setActivePath] = useState<string>("");
  const [activeSheet, setActiveSheet] = useState<string>("");
  const [chartType, setChartType] = useState("bar");
  const [x, setX] = useState("");
  const [y, setY] = useState("");
  const [title, setTitle] = useState("");
  const [limit, setLimit] = useState(20);
  const [collapsed, setCollapsed] = useState(true);
  const [chartCollapsed, setChartCollapsed] = useState(false);

  // Merge uploaded files and result artifacts into a single tabular file list
  const tabularFiles = useMemo(() => {
    const allFiles: (FileInfo | ArtifactInfo)[] = [...files, ...results];
    return allFiles.filter((f) => ["csv", "excel", "json"].includes(f.kind));
  }, [files, results]);
  const columns = useMemo(
    () => preview?.columns.map((c) => c.name) ?? [],
    [preview]
  );
  const numericColumns = useMemo(
    () =>
      preview?.columns
        .filter((c) => /int|float|double|number|decimal/i.test(c.dtype))
        .map((c) => c.name) ?? [],
    [preview]
  );
  const tableColumns = preview?.head[0] ? Object.keys(preview.head[0]) : columns;
  const sheets = preview?.sheets ?? [];

  useEffect(() => {
    if (!activePath && tabularFiles[0]) {
      setActivePath(tabularFiles[0].rel_path);
    }
  }, [activePath, tabularFiles]);

  useEffect(() => {
    if (activePath) {
      onPreview(activePath, activeSheet || undefined);
    }
  }, [activePath, activeSheet, onPreview]);

  useEffect(() => {
    if (!preview || columns.length === 0) return;
    // Only update x/y when preview changes, don't force collapse state
    setX((prev) => (prev && columns.includes(prev) ? prev : columns[0]));
    setY((prev) =>
      prev && columns.includes(prev) ? prev : numericColumns[0] ?? ""
    );
  }, [columns, numericColumns, preview]);

  if (tabularFiles.length === 0) return null;

  function applyRecommendation(rec: ChartRecommendation) {
    setChartType(rec.chart_type);
    setX(rec.x ?? "");
    setY(rec.y ?? "");
    setTitle(rec.title);
  }

  function generateChart() {
    if (!activePath) return;
    onCreateChart({
      path: activePath,
      chart_type: chartType,
      x: x || null,
      y: y || null,
      title: title || null,
      limit,
    });
  }

  return (
    <section className="visual-panel">
      <div className="visual-header">
        <button
          type="button"
          className="icon-action-btn viz-collapse-btn"
          onClick={onCollapse}
          title="收起"
        >
          <ChevronUpIcon size={16} />
        </button>
        <div className="visual-header-text">
          <h2>数据预览</h2>
        </div>
        <div className="visual-file-picker">
          <select
            value={activePath}
            onChange={(e) => {
              setActivePath(e.target.value);
              setActiveSheet("");
            }}
          >
            {tabularFiles.map((f) => (
              <option key={f.rel_path} value={f.rel_path}>
                {fileLabel(f)}
              </option>
            ))}
          </select>
          {sheets.length > 1 && (
            <select
              value={activeSheet}
              onChange={(e) => setActiveSheet(e.target.value)}
              title="选择工作表"
            >
              <option value="">默认工作表</option>
              {sheets.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          )}
        </div>
      </div>

      {error && <div className="error">{error}</div>}

      {collapsed && preview && (
        <div className="preview-collapsed preview-toolbar">
          <div className="preview-meta">
            <strong>{preview.name}</strong>
            <span>{preview.rows} 行</span>
            <span>{preview.column_count} 列</span>
          </div>
          <button
            type="button"
            className="icon-action-btn"
            onClick={() => setCollapsed(false)}
            title="展开"
          >
            <EyeIcon size={16} />
          </button>
        </div>
      )}

      {!collapsed && preview && (
        <div className="preview-block">
          <div className="preview-toolbar">
            <div className="preview-meta">
              <strong>{preview.name}</strong>
              <span>{preview.rows} 行</span>
              <span>{preview.column_count} 列</span>
              {preview.truncated && <span>仅显示前 {preview.head.length} 行</span>}
            </div>
            <button
              type="button"
              className="icon-action-btn"
              onClick={() => setCollapsed(true)}
              title="收起"
            >
              <EyeOffIcon size={16} />
            </button>
          </div>
          <div className="preview-table-wrap">
            <table className="preview-table">
              <thead>
                <tr>
                  {tableColumns.map((col) => (
                    <th key={col}>{col}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {preview.head.map((row, idx) => (
                  <tr key={idx}>
                    {tableColumns.map((col) => (
                      <td key={col}>{valueText(row[col])}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {!collapsed && preview && (
        <div className="viz-controls">
          <div className="viz-control-row">
            <label>
              图表类型
              <select value={chartType} onChange={(e) => setChartType(e.target.value)}>
                {CHART_TYPES.map((t) => (
                  <option key={t.value} value={t.value}>
                    {t.label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              X 轴 / 分类
              <select value={x} onChange={(e) => setX(e.target.value)}>
                <option value="">自动</option>
                {columns.map((col) => (
                  <option key={col} value={col}>
                    {col}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Y 轴 / 数值
              <select value={y} onChange={(e) => setY(e.target.value)}>
                <option value="">自动</option>
                {columns.map((col) => (
                  <option key={col} value={col}>
                    {col}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <div className="viz-control-row">
            <label className="viz-title-field">
              标题
              <input
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="留空则自动生成"
              />
            </label>
            <label className="viz-limit-field">
              条数
              <input
                type="number"
                min={1}
                max={100}
                value={limit}
                onChange={(e) => setLimit(Number(e.target.value))}
              />
            </label>
            <button type="button" onClick={generateChart} disabled={loading} title="生成图表">
              <BarChartIcon size={15} />
              生成图表
            </button>
          </div>
        </div>
      )}

      {!collapsed && charts.length > 0 && (
        <div className="chart-section">
          <div className="chart-header">
            <h3>图表预览</h3>
            <button
              type="button"
              className="icon-action-btn"
              onClick={() => setChartCollapsed(!chartCollapsed)}
              title={chartCollapsed ? "展开" : "收起"}
            >
              {chartCollapsed ? <EyeIcon size={14} /> : <EyeOffIcon size={14} />}
            </button>
          </div>
          {!chartCollapsed && (
            <div className="chart-strip">
              {charts.map((chart) => (
                <a
                  key={chart.chart_id}
                  className="chart-preview"
                  href={downloadUrl(sessionId, chart.image.rel_path)}
                  target="_blank"
                  rel="noreferrer"
                  title={chart.title}
                >
                  <img src={downloadUrl(sessionId, chart.image.rel_path)} alt={chart.title} />
                  <span>{chart.title}</span>
                </a>
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
