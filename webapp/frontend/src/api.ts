import type {
  ArtifactInfo,
  AnalysisEvent,
  ChartRecommendation,
  ChartRequest,
  ChartResponse,
  ChatMessage,
  ConversationHistoryItem,
  ClarificationOption,
  DataPreview,
  FileInfo,
  PlanEvent,
  ProgressEvent,
  ResultEvent,
  SessionInfo,
  SessionState,
  SessionSummary,
} from "./types";

const BASE = "/api";

async function asJson<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const detail = await res.text().catch(() => res.statusText);
    throw new Error(`${res.status}: ${detail}`);
  }
  return res.json() as Promise<T>;
}

export async function probeSession(sid: string): Promise<boolean> {
  try {
    const res = await fetch(`${BASE}/sessions/${sid}`);
    return res.ok;
  } catch {
    return false;
  }
}

export async function runStatus(
  sid: string,
  rid: string
): Promise<{ done: boolean; error: string | null } | null> {
  try {
    const res = await fetch(`${BASE}/sessions/${sid}/runs/${rid}/status`);
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

export async function createSession(): Promise<SessionInfo> {
  return asJson(await fetch(`${BASE}/sessions`, { method: "POST" }));
}

export async function listSessions(): Promise<SessionSummary[]> {
  const data = await asJson<{ sessions: SessionSummary[] }>(
    await fetch(`${BASE}/sessions`)
  );
  return data.sessions;
}

export async function getSessionState(sid: string): Promise<SessionState> {
  return asJson(await fetch(`${BASE}/sessions/${sid}/state`));
}

/** Persist the chat transcript so a backend restart can restore this session. */
export async function saveSessionState(
  sid: string,
  messages: ChatMessage[]
): Promise<void> {
  await asJson(
    await fetch(`${BASE}/sessions/${sid}/state`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ messages }),
    })
  );
}

export async function deleteSession(sid: string): Promise<void> {
  await asJson(await fetch(`${BASE}/sessions/${sid}`, { method: "DELETE" }));
}

export async function uploadFiles(sid: string, files: FileList): Promise<FileInfo[]> {
  const form = new FormData();
  Array.from(files).forEach((f) => form.append("files", f));
  const res = await fetch(`${BASE}/sessions/${sid}/files`, {
    method: "POST",
    body: form,
  });
  const data = await asJson<{ files: FileInfo[] }>(res);
  return data.files;
}

export async function deleteFile(sid: string, relPath: string): Promise<void> {
  await asJson(
    await fetch(
      `${BASE}/sessions/${sid}/files?path=${encodeURIComponent(relPath)}`,
      { method: "DELETE" }
    )
  );
}

export async function listFiles(sid: string): Promise<FileInfo[]> {
  const data = await asJson<{ files: FileInfo[] }>(
    await fetch(`${BASE}/sessions/${sid}/files`)
  );
  return data.files;
}

export async function listArtifacts(sid: string): Promise<ArtifactInfo[]> {
  const data = await asJson<{ artifacts: ArtifactInfo[] }>(
    await fetch(`${BASE}/sessions/${sid}/artifacts`)
  );
  return data.artifacts;
}

export async function deleteArtifact(sid: string, relPath: string): Promise<void> {
  await asJson(
    await fetch(
      `${BASE}/sessions/${sid}/artifacts?path=${encodeURIComponent(relPath)}`,
      { method: "DELETE" }
    )
  );
}

export async function previewFile(
  sid: string,
  relPath: string,
  options: { sheet?: string; table?: string } = {}
): Promise<DataPreview> {
  const params = new URLSearchParams({ path: relPath });
  if (options.sheet) params.set("sheet", options.sheet);
  if (options.table) params.set("table", options.table);
  return asJson(
    await fetch(`${BASE}/sessions/${sid}/preview?${params.toString()}`)
  );
}

export async function recommendCharts(
  sid: string,
  relPath: string
): Promise<ChartRecommendation[]> {
  return asJson(
    await fetch(
      `${BASE}/sessions/${sid}/visualizations/recommendations?path=${encodeURIComponent(
        relPath
      )}`
    )
  );
}

export async function createChart(
  sid: string,
  request: ChartRequest
): Promise<ChartResponse> {
  return asJson(
    await fetch(`${BASE}/sessions/${sid}/visualizations/charts`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    })
  );
}

export function downloadUrl(sid: string, relPath: string): string {
  return `${BASE}/sessions/${sid}/download?path=${encodeURIComponent(relPath)}`;
}

export function exportZipUrl(sid: string): string {
  return `${BASE}/sessions/${sid}/export`;
}

export async function cancelRun(sid: string, runId: string): Promise<void> {
  try {
    await fetch(`${BASE}/sessions/${sid}/runs/${runId}/cancel`, { method: "POST" });
  } catch {
    // best-effort; the SSE stream will surface the cancellation outcome
  }
}

export async function startChat(
  sid: string,
  task: string,
  filePaths: string[] = [],
  conversationHistory: ConversationHistoryItem[] = [],
  deepThinking: boolean = false
): Promise<string> {
  const data = await asJson<{ run_id: string }>(
    await fetch(`${BASE}/sessions/${sid}/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        task,
        file_paths: filePaths,
        conversation_history: conversationHistory,
        deep_thinking: deepThinking,
      }),
    })
  );
  return data.run_id;
}

export async function resumeAnalysis(
  sid: string,
  runId: string,
  resumeToken: string,
  option: ClarificationOption
): Promise<string> {
  const data = await asJson<{ run_id: string }>(
    await fetch(`${BASE}/sessions/${sid}/runs/${runId}/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        resume_token: resumeToken,
        option_id: option.id,
        option_label: option.label,
      }),
    })
  );
  return data.run_id;
}

export interface StreamHandlers {
  onProgress?: (e: ProgressEvent) => void;
  onAnalysisEvent?: (e: AnalysisEvent) => void;
  onPlan?: (e: PlanEvent) => void;
  onResult?: (e: ResultEvent) => void;
  onError?: (message: string) => void;
  onCancelled?: () => void;
  onDone?: () => void;
}

/**
 * Subscribe to a run's SSE stream. Returns a cleanup function that closes the
 * EventSource. Distinct event types map to typed handlers.
 */
export function streamRun(
  sid: string,
  runId: string,
  handlers: StreamHandlers
): () => void {
  const es = new EventSource(`${BASE}/sessions/${sid}/runs/${runId}/stream`);

  es.addEventListener("progress", (ev) =>
    handlers.onProgress?.(JSON.parse((ev as MessageEvent).data))
  );
  es.addEventListener("analysis_event", (ev) =>
    handlers.onAnalysisEvent?.(JSON.parse((ev as MessageEvent).data))
  );
  // Structured lifecycle events from the non-analysis stages (extraction/
  // processing/visualization) share the analysis_event shape plus a `stage`
  // field, and feed the same unified activity timeline.
  es.addEventListener("stage_event", (ev) =>
    handlers.onAnalysisEvent?.(JSON.parse((ev as MessageEvent).data))
  );
  // Router decomposition plan (PLAN protocol) → PlanCard.
  es.addEventListener("plan", (ev) =>
    handlers.onPlan?.(JSON.parse((ev as MessageEvent).data))
  );
  es.addEventListener("cancelled", () => handlers.onCancelled?.());
  es.addEventListener("result", (ev) =>
    handlers.onResult?.(JSON.parse((ev as MessageEvent).data))
  );
  es.addEventListener("error", (ev) => {
    const data = (ev as MessageEvent).data;
    if (data) {
      try {
        handlers.onError?.(JSON.parse(data).error ?? "stream error");
      } catch {
        handlers.onError?.("stream error");
      }
    }
  });
  es.addEventListener("done", () => {
    handlers.onDone?.();
    es.close();
  });

  return () => es.close();
}
