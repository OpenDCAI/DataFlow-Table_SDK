import { useEffect, useRef, useState } from "react";
import ReactECharts from "echarts-for-react";
import { downloadUrl } from "../api";
import { useT } from "../lib/i18n";
import type { ArtifactInfo } from "../types";
import { DownloadIcon } from "./Icons";

interface Props {
  sessionId: string;
  artifact: ArtifactInfo;
}

interface EChartsArtifact {
  kind?: string;
  title?: string;
  narrative?: string;
  chart_type?: string;
  echarts_option?: Record<string, unknown>;
}

export function ChartArtifactPreview({ sessionId, artifact }: Props) {
  const t = useT();
  const [spec, setSpec] = useState<EChartsArtifact | null>(null);
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const chartRef = useRef<any>(null);

  useEffect(() => {
    let cancelled = false;
    setSpec(null);
    fetch(downloadUrl(sessionId, artifact.rel_path))
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!cancelled && data?.kind === "echarts" && data.echarts_option) {
          setSpec(data);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [artifact.rel_path, sessionId]);

  function downloadAsImage() {
    const instance = chartRef.current?.getEchartsInstance();
    if (!instance) return;
    const url = instance.getDataURL({
      type: "png",
      pixelRatio: 2,
      backgroundColor: "#ffffff",
    });
    const link = document.createElement("a");
    link.href = url;
    const baseName = artifact.rel_path.split("/").pop()?.replace(".echarts.json", "") || "chart";
    link.download = `${baseName}.png`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  }

  if (!spec?.echarts_option) return null;

  return (
    <div className="artifact-chart-panel">
      <ReactECharts
        ref={chartRef}
        option={spec.echarts_option}
        style={{ height: 360, width: "100%" }}
        opts={{ renderer: "canvas" }}
        notMerge
        lazyUpdate
      />
      <div className="artifact-chart-footer">
        {spec.narrative && <div className="artifact-chart-note">{spec.narrative}</div>}
        <button
          type="button"
          className="artifact-chart-download-btn"
          onClick={downloadAsImage}
          title={t("chart.downloadImage")}
          aria-label={t("chart.downloadImage")}
        >
          <DownloadIcon size={15} />
        </button>
      </div>
    </div>
  );
}
