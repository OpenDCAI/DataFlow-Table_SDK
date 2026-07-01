import { useEffect, useState } from "react";
import ReactECharts from "echarts-for-react";
import { downloadUrl } from "../api";
import type { ArtifactInfo } from "../types";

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
  const [spec, setSpec] = useState<EChartsArtifact | null>(null);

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

  if (!spec?.echarts_option) return null;

  return (
    <div className="artifact-chart-panel">
      <ReactECharts
        option={spec.echarts_option}
        style={{ height: 360, width: "100%" }}
        opts={{ renderer: "canvas" }}
        notMerge
        lazyUpdate
      />
      {spec.narrative && <div className="artifact-chart-note">{spec.narrative}</div>}
    </div>
  );
}
