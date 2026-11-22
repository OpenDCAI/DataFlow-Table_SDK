import { useEffect, useMemo, useState } from "react";
import { downloadUrl } from "../api";
import { useT } from "../lib/i18n";
import type {
  ChartRequest,
  ChartResponse,
  DataPreview,
} from "../types";
import {
  BarChartIcon,
  ChevronUpIcon,
  DownloadIcon,
  EyeIcon,
  EyeOffIcon,
  TableIcon,
  XIcon,
  ZoomInIcon,
} from "./Icons";

interface Props {
  sessionId: string;
  preview: DataPreview | null;
  previewPath: string | null;
  charts: ChartResponse[];
  loading: boolean;
  error: string | null;
  onPreview: (relPath: string, options?: { sheet?: string; table?: string }) => void;
  onCreateChart: (request: ChartRequest) => void;
  onCollapse: () => void;
}

const CHART_TYPES = [
  { value: "bar", labelKey: "chartType.bar" },
  { value: "line", labelKey: "chartType.line" },
  { value: "scatter", labelKey: "chartType.scatter" },
  { value: "histogram", labelKey: "chartType.histogram" },
];

function valueText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function VisualizationPanel({
  sessionId,
  preview,
  previewPath,
  charts,
  loading,
  error,
  onPreview,
  onCreateChart,
  onCollapse,
}: Props) {
  const t = useT();
  const [chartType, setChartType] = useState("bar");
  const [x, setX] = useState("");
  const [y, setY] = useState("");
  const [title, setTitle] = useState("");
  const [limit, setLimit] = useState(20);
  const [collapsed, setCollapsed] = useState(true);
  const [chartCollapsed, setChartCollapsed] = useState(false);
  const [lightbox, setLightbox] = useState<ChartResponse | null>(null);
  const [zoom, setZoom] = useState(1);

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
  const categoricalColumns = useMemo(
    () => columns.filter((col) => !numericColumns.includes(col)),
    [columns, numericColumns]
  );
  const xOptions = chartType === "scatter" ? numericColumns : columns;
  const yOptions = numericColumns.filter(
    (col) => chartType === "histogram" || col !== x
  );
  const tableColumns = preview?.head[0] ? Object.keys(preview.head[0]) : columns;
  const previewType = preview?.preview_type ?? "table";
  const canQuickChart = Boolean(
    preview &&
      previewPath &&
      preview.is_tabular &&
      tableColumns.length > 0 &&
      !["image", "json", "text", "unsupported"].includes(previewType)
  );

  useEffect(() => {
    if (!preview) return;
    setCollapsed(false);
  }, [preview?.rel_path, preview?.active_sheet, preview?.active_table]);

  useEffect(() => {
    if (!preview || columns.length === 0) return;
    // Only update x/y when preview changes, don't force collapse state
    const defaultX = categoricalColumns[0] ?? columns[0];
    const nextX = x && columns.includes(x) ? x : defaultX;
    setX(nextX);
    setY((prev) =>
      prev && numericColumns.includes(prev) && prev !== nextX
        ? prev
        : numericColumns.find((col) => col !== nextX) ?? ""
    );
  }, [columns, numericColumns, categoricalColumns, preview]);

  useEffect(() => {
    if (chartType === "scatter" && x && !numericColumns.includes(x)) {
      setX(numericColumns[0] ?? "");
    }
    if (chartType !== "histogram" && x && y === x) {
      setY(numericColumns.find((col) => col !== x) ?? "");
    }
  }, [chartType, numericColumns, x, y]);

  useEffect(() => {
    if (!lightbox) return;
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") setLightbox(null);
      if (e.key === "+" || e.key === "=") setZoom((z) => Math.min(4, z + 0.25));
      if (e.key === "-") setZoom((z) => Math.max(0.5, z - 0.25));
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [lightbox]);

  function generateChart() {
    if (!previewPath) return;
    onCreateChart({
      path: previewPath,
      chart_type: chartType,
      x: x || null,
      y: y || null,
      sheet: preview?.active_sheet ?? null,
      table: preview?.active_table ?? null,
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
          title={t("common.collapse")}
        >
          <ChevronUpIcon size={16} />
        </button>
        <div className="visual-header-text">
          <h2><TableIcon size={15} /> {t("viz.previewTitle")}</h2>
        </div>
      </div>

      {error && <div className="error">{error}</div>}

      {!preview && !error && (
        <div className="preview-empty">
          {t("viz.previewHint")}
        </div>
      )}

      {collapsed && preview && (
        <div className="preview-collapsed preview-toolbar">
          <div className="preview-meta">
            <strong>{preview.name}</strong>
            <span>{preview.kind ?? preview.preview_type ?? "file"}</span>
            {preview.is_tabular && <span>{t("viz.rows", { count: preview.rows })}</span>}
            {preview.is_tabular && <span>{t("viz.cols", { count: preview.column_count })}</span>}
          </div>
          <button
            type="button"
            className="icon-action-btn"
            onClick={() => setCollapsed(false)}
            title={t("common.expand")}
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
              <span>{preview.kind ?? preview.preview_type ?? "file"}</span>
              {preview.is_tabular && <span>{t("viz.rows", { count: preview.rows })}</span>}
              {preview.is_tabular && <span>{t("viz.cols", { count: preview.column_count })}</span>}
              {preview.truncated && <span>{t("viz.truncated", { count: preview.head.length })}</span>}
            </div>
            <button
              type="button"
              className="icon-action-btn"
              onClick={() => setCollapsed(true)}
              title={t("common.collapse")}
            >
              <EyeOffIcon size={16} />
            </button>
          </div>
          {preview.sheets && preview.sheets.length > 1 && previewPath && (
            <div className="preview-tabs">
              {preview.sheets.map((sheet) => (
                <button
                  type="button"
                  key={sheet.name}
                  className={sheet.active ? "active" : ""}
                  onClick={() => onPreview(previewPath, { sheet: sheet.name })}
                >
                  {sheet.name}
                </button>
              ))}
            </div>
          )}
          {preview.database_tables && preview.database_tables.length > 0 && previewPath && (
            <div className="preview-tabs">
              {preview.database_tables.map((table) => (
                <button
                  type="button"
                  key={table.name}
                  className={table.active ? "active" : ""}
                  onClick={() => onPreview(previewPath, { table: table.name })}
                >
                  {table.name}
                  {typeof table.rows === "number" ? ` · ${table.rows}` : ""}
                </button>
              ))}
            </div>
          )}
          {preview.message && <div className="preview-empty">{preview.message}</div>}
          {previewType === "image" && previewPath && (
            <div className="preview-image-wrap">
              <img
                src={downloadUrl(sessionId, preview.rel_path ?? previewPath)}
                alt={preview.name}
              />
            </div>
          )}
          {previewType === "json" && (
            <div className="json-preview-grid">
              <div className="json-structure">
                <h3>{t("viz.jsonStructure")}</h3>
                <div className="preview-table-wrap">
                  <table className="preview-table">
                    <thead>
                      <tr>
                        <th>{t("viz.path")}</th>
                        <th>{t("viz.type")}</th>
                        <th>{t("viz.sizeSample")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(preview.json_structure ?? []).map((row) => (
                        <tr key={`${row.path}-${row.type}`}>
                          <td>{row.path}</td>
                          <td>{row.type}</td>
                          <td>{row.size ?? valueText(row.sample)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
              <div className="json-sample">
                <h3>{t("viz.sample")}</h3>
                <pre>{JSON.stringify(preview.json_sample, null, 2)}</pre>
              </div>
              {preview.head.length > 0 && tableColumns.length > 0 && (
                <div className="json-sample-rows">
                  <h3>{t("viz.sampleRows")}</h3>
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
                        {preview.head.slice(0, 2).map((row, idx) => (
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
            </div>
          )}
          {previewType === "text" && (
            <pre className="preview-text-sample">{preview.text_sample}</pre>
          )}
          {previewType !== "image" && previewType !== "json" && previewType !== "text" && (
            <div className="preview-table-wrap">
              {tableColumns.length > 0 ? (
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
              ) : (
                <div className="preview-empty">{t("viz.noSample")}</div>
              )}
            </div>
          )}
        </div>
      )}

      {!collapsed && preview && canQuickChart && (
        <div className="viz-controls">
          <div className="viz-section-title">
            <BarChartIcon size={14} />
            <span>{t("viz.quickChart")}</span>
          </div>
          <div className="viz-control-row">
            <label>
              {t("viz.chartType")}
              <select value={chartType} onChange={(e) => setChartType(e.target.value)}>
                {CHART_TYPES.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {t(opt.labelKey)}
                  </option>
                ))}
              </select>
            </label>
            <label>
              {t("viz.xAxis")}
              <select value={x} onChange={(e) => setX(e.target.value)}>
                <option value="">{t("viz.auto")}</option>
                {xOptions.map((col) => (
                  <option key={col} value={col}>
                    {col}
                  </option>
                ))}
              </select>
            </label>
            <label>
              {t("viz.yAxis")}
              <select value={y} onChange={(e) => setY(e.target.value)}>
                <option value="">{t("viz.auto")}</option>
                {yOptions.map((col) => (
                  <option key={col} value={col}>
                    {col}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <div className="viz-control-row">
            <label className="viz-title-field">
              {t("viz.chartTitle")}
              <input
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder={t("viz.titlePlaceholder")}
              />
            </label>
            <label className="viz-limit-field">
              {t("viz.limit")}
              <input
                type="number"
                min={1}
                max={100}
                value={limit}
                onChange={(e) => setLimit(Number(e.target.value))}
              />
            </label>
            <button
              type="button"
              className="viz-generate-btn"
              onClick={generateChart}
              disabled={loading}
              title={t("viz.generate")}
            >
              <BarChartIcon size={15} />
              {t("viz.generate")}
            </button>
          </div>
        </div>
      )}

      {!collapsed && charts.length > 0 && (
        <div className="chart-section">
          <div className="chart-header">
            <h3>{t("viz.chartPreview")}</h3>
            <button
              type="button"
              className="icon-action-btn"
              onClick={() => setChartCollapsed(!chartCollapsed)}
              title={chartCollapsed ? t("common.expand") : t("common.collapse")}
            >
              {chartCollapsed ? <EyeIcon size={14} /> : <EyeOffIcon size={14} />}
            </button>
          </div>
          {!chartCollapsed && (
            <div className="chart-strip">
              {charts.map((chart) => (
                <button
                  key={chart.chart_id}
                  type="button"
                  className="chart-preview"
                  title={chart.title}
                  onClick={() => {
                    setLightbox(chart);
                    setZoom(1);
                  }}
                >
                  <img src={downloadUrl(sessionId, chart.image.rel_path)} alt={chart.title} />
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      {lightbox && (
        <div
          className="lightbox"
          role="dialog"
          aria-modal="true"
          aria-label={lightbox.title}
          onClick={() => setLightbox(null)}
          onKeyDown={(e) => {
            if (e.key === "Escape") setLightbox(null);
          }}
          tabIndex={-1}
        >
          <div className="lightbox-toolbar" onClick={(e) => e.stopPropagation()}>
            <span className="lightbox-title">{lightbox.title}</span>
            <div className="lightbox-actions">
              <button
                type="button"
                className="lightbox-btn"
                onClick={() => setZoom((z) => Math.max(0.5, z - 0.25))}
                title={t("common.zoomOut")}
                aria-label={t("common.zoomOut")}
              >
                <ZoomInIcon size={16} style={{ transform: "scaleX(-1)" }} />
              </button>
              <span className="lightbox-zoom">{Math.round(zoom * 100)}%</span>
              <button
                type="button"
                className="lightbox-btn"
                onClick={() => setZoom((z) => Math.min(4, z + 0.25))}
                title={t("common.zoomIn")}
                aria-label={t("common.zoomIn")}
              >
                <ZoomInIcon size={16} />
              </button>
              <button
                type="button"
                className="lightbox-btn"
                onClick={() => setZoom(1)}
                title={t("common.resetZoom")}
                aria-label={t("common.resetZoom")}
              >
                1:1
              </button>
              <a
                className="lightbox-btn"
                href={downloadUrl(sessionId, lightbox.image.rel_path)}
                download
                title={t("common.downloadImage")}
                aria-label={t("common.downloadImage")}
              >
                <DownloadIcon size={16} />
              </a>
              <button
                type="button"
                className="lightbox-btn"
                onClick={() => setLightbox(null)}
                title={t("common.close")}
                aria-label={t("common.close")}
              >
                <XIcon size={16} />
              </button>
            </div>
          </div>
          <div
            className="lightbox-stage"
            onClick={(e) => e.stopPropagation()}
            onWheel={(e) => {
              e.preventDefault();
              setZoom((z) => Math.min(4, Math.max(0.5, z - e.deltaY * 0.0015)));
            }}
          >
            <img
              src={downloadUrl(sessionId, lightbox.image.rel_path)}
              alt={lightbox.title}
              style={{ transform: `scale(${zoom})` }}
            />
          </div>
        </div>
      )}
    </section>
  );
}
