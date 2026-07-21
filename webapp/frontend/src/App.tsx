import { useCallback, useEffect, useRef, useState } from "react";
import type {
  ArtifactInfo,
  ChartRequest,
  ChartResponse,
  ChatMessage,
  ClarificationOption,
  ConversationHistoryItem,
  DataPreview,
  FileInfo,
} from "./types";
import * as api from "./api";
import { FileUpload } from "./components/FileUpload";
import { ChatPanel } from "./components/ChatPanel";
import { VisualizationPanel } from "./components/VisualizationPanel";
import { ChevronLeftIcon, ChevronRightIcon, ChevronDownIcon, UploadIcon, SparklesIcon } from "./components/Icons";

let _counter = 0;
const nextId = () => `m${Date.now()}_${_counter++}`;

const LS_SID = "tf_session_id";
const LS_MSGS = "tf_messages";
const LS_FILES = "tf_files";
const LS_ACTIVE = "tf_active_run"; // { runId, messageId } of an in-flight run
const LS_FILES_COLLAPSED = "tf_files_collapsed";
const LS_RESULTS_COLLAPSED = "tf_results_collapsed";
const LS_SIDEBAR_COLLAPSED = "tf_sidebar_collapsed";

function loadMessages(): ChatMessage[] {
  try {
    const raw = localStorage.getItem(LS_MSGS);
    return raw ? (JSON.parse(raw) as ChatMessage[]) : [];
  } catch {
    return [];
  }
}

function loadFiles(): FileInfo[] {
  try {
    const raw = localStorage.getItem(LS_FILES);
    return raw ? (JSON.parse(raw) as FileInfo[]) : [];
  } catch {
    return [];
  }
}

function loadCollapsed(key: string): boolean {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) === true : false;
  } catch {
    return false;
  }
}

export default function App() {
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [files, setFiles] = useState<FileInfo[]>(loadFiles);
  const [results, setResults] = useState<ArtifactInfo[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [messages, setMessages] = useState<ChatMessage[]>(loadMessages);
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<DataPreview | null>(null);
  const [previewPath, setPreviewPath] = useState<string | null>(null);
  const [charts, setCharts] = useState<ChartResponse[]>([]);
  const [vizLoading, setVizLoading] = useState(false);
  const [vizError, setVizError] = useState<string | null>(null);
  const [initError, setInitError] = useState<string | null>(null);
  const [filesCollapsed, setFilesCollapsed] = useState<boolean>(() =>
    loadCollapsed(LS_FILES_COLLAPSED)
  );
  const [resultsCollapsed, setResultsCollapsed] = useState<boolean>(() =>
    loadCollapsed(LS_RESULTS_COLLAPSED)
  );
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() =>
    loadCollapsed(LS_SIDEBAR_COLLAPSED)
  );
  const [vizCollapsed, setVizCollapsed] = useState(false);
  const cleanupRef = useRef<(() => void) | null>(null);
  const activeRunRef = useRef<{ runId: string; sid: string } | null>(null);
  const uploadInputRef = useRef<HTMLInputElement>(null);
  const [uploadBusy, setUploadBusy] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);

  function patchMessage(id: string, patch: Partial<ChatMessage>) {
    setMessages((prev) => prev.map((m) => (m.id === id ? { ...m, ...patch } : m)));
  }

  function toggleFilesCollapsed() {
    setFilesCollapsed((prev) => {
      const next = !prev;
      localStorage.setItem(LS_FILES_COLLAPSED, JSON.stringify(next));
      return next;
    });
  }

  function toggleResultsCollapsed() {
    setResultsCollapsed((prev) => {
      const next = !prev;
      localStorage.setItem(LS_RESULTS_COLLAPSED, JSON.stringify(next));
      return next;
    });
  }

  function toggleSidebarCollapsed() {
    setSidebarCollapsed((prev) => {
      const next = !prev;
      localStorage.setItem(LS_SIDEBAR_COLLAPSED, JSON.stringify(next));
      return next;
    });
  }

  async function handleUploadFiles(list: FileList | null) {
    if (!list || list.length === 0 || !sessionId) return;
    setUploadBusy(true);
    setUploadError(null);
    try {
      const saved = await api.uploadFiles(sessionId, list);
      handleUploaded(saved);
    } catch (e) {
      setUploadError(e instanceof Error ? e.message : String(e));
    } finally {
      setUploadBusy(false);
      if (uploadInputRef.current) uploadInputRef.current.value = "";
    }
  }

  function handleUploaded(saved: FileInfo[]) {
    setFiles((prev) => {
      const byPath = new Map(prev.map((f) => [f.rel_path, f]));
      saved.forEach((f) => byPath.set(f.rel_path, f));
      return Array.from(byPath.values());
    });
    const firstTabular = saved.find((f) => ["csv", "excel", "json"].includes(f.kind));
    if (firstTabular) loadPreview(firstTabular.rel_path);
  }

  // Refresh the session-wide list of produced result files.
  function refreshResults(sid: string) {
    api.listArtifacts(sid).then(setResults).catch(() => undefined);
  }

  // Subscribe to a run's SSE stream, wiring events to the assistant message.
  function subscribe(sid: string, runId: string, assistantId: string) {
    setBusy(true);
    activeRunRef.current = { runId, sid };
    cleanupRef.current = api.streamRun(sid, runId, {
      onProgress: (e) =>
        setMessages((prev) =>
          prev.map((m) =>
            m.id === assistantId ? { ...m, trace: [...(m.trace ?? []), e.line] } : m
          )
        ),
      onAnalysisEvent: (event) =>
        setMessages((prev) =>
          prev.map((message) =>
            message.id !== assistantId
                  ? message
              : (message.analysisEvents ?? []).some(
                    (existing) =>
                      existing.analysis_id === event.analysis_id &&
                      (existing.attempt_id ?? 1) === (event.attempt_id ?? 1) &&
                      existing.seq === event.seq
                  )
                ? message
                : {
                    ...message,
                    analysisEvents: [...(message.analysisEvents ?? []), event],
                  }
          )
        ),
      onResult: (e) =>
        patchMessage(assistantId, {
          text: e.final_text,
          artifacts: e.artifacts,
          artifactPreviews: e.artifact_previews ?? [],
          analysisDetails: e.analysis_details ?? null,
        }),
      onError: (msg) => patchMessage(assistantId, { error: msg }),
      onCancelled: () => patchMessage(assistantId, { cancelled: true }),
      onDone: () => {
        patchMessage(assistantId, { running: false });
        setBusy(false);
        activeRunRef.current = null;
        localStorage.removeItem(LS_ACTIVE);
        refreshResults(sid);
      },
    });
  }

  function handleCancel() {
    const active = activeRunRef.current;
    if (active) api.cancelRun(active.sid, active.runId);
  }

  // Restore or create session on mount; reconnect an in-flight run if present.
  useEffect(() => {
    async function init() {
      const stored = localStorage.getItem(LS_SID);
      if (stored && (await api.probeSession(stored))) {
        setSessionId(stored);
        refreshResults(stored);
        // If a run was in flight before the refresh, reconnect to it.
        const activeRaw = localStorage.getItem(LS_ACTIVE);
        if (activeRaw) {
          try {
            const { runId, messageId } = JSON.parse(activeRaw);
            const status = await api.runStatus(stored, runId);
            if (status) {
              // Mark the message running again and re-subscribe (the backend
              // replays progress so far, then streams to completion).
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === messageId ? { ...m, runId, running: !status.done } : m
                )
              );
              subscribe(stored, runId, messageId);
            } else {
              localStorage.removeItem(LS_ACTIVE);
            }
          } catch {
            localStorage.removeItem(LS_ACTIVE);
          }
        }
        return;
      }
      try {
        const s = await api.createSession();
        localStorage.setItem(LS_SID, s.session_id);
        localStorage.removeItem(LS_MSGS);
        localStorage.removeItem(LS_FILES);
        localStorage.removeItem(LS_ACTIVE);
        setMessages([]);
        setFiles([]);
        setSessionId(s.session_id);
      } catch (e) {
        setInitError(e instanceof Error ? e.message : String(e));
      }
    }
    init();
    return () => cleanupRef.current?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Persist messages and files to localStorage whenever they change.
  useEffect(() => {
    localStorage.setItem(LS_MSGS, JSON.stringify(messages));
  }, [messages]);

  useEffect(() => {
    localStorage.setItem(LS_FILES, JSON.stringify(files));
  }, [files]);

  function toggleFile(relPath: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(relPath)) next.delete(relPath);
      else next.add(relPath);
      return next;
    });
  }

  function toggleAll(checked: boolean) {
    setSelected(checked ? new Set(files.map((f) => f.rel_path)) : new Set());
  }

  const loadPreview = useCallback(async (
    relPath: string,
    options: { sheet?: string; table?: string } = {}
  ) => {
    if (!sessionId) return;
    setVizLoading(true);
    setVizError(null);
    setVizCollapsed(false);
    try {
      const data = await api.previewFile(sessionId, relPath, options);
      setPreview(data);
      setPreviewPath(relPath);
      setCharts([]);
    } catch (e) {
      setVizError(e instanceof Error ? e.message : String(e));
    } finally {
      setVizLoading(false);
    }
  }, [sessionId]);

  const createChart = useCallback(async (request: ChartRequest) => {
    if (!sessionId) return;
    setVizLoading(true);
    setVizError(null);
    try {
      const chart = await api.createChart(sessionId, request);
      setCharts([chart]);
    } catch (e) {
      setVizError(e instanceof Error ? e.message : String(e));
    } finally {
      setVizLoading(false);
    }
  }, [sessionId]);

  // Build conversation history from messages (last 10 rounds = 20 messages)
  function buildConversationHistory(): ConversationHistoryItem[] {
    const MAX_HISTORY_ROUNDS = 10;
    const history: ConversationHistoryItem[] = [];

    // Keep only completed user/assistant pairs. Previously, a failed assistant
    // message was removed while its user request remained, making that old
    // request look like an unfinished instruction on the next turn.
    const completedTurns: ChatMessage[] = [];
    for (let i = 0; i + 1 < messages.length; i += 1) {
      const user = messages[i];
      const assistant = messages[i + 1];
      const isCompletePair =
        user.role === "user" &&
        assistant.role === "assistant" &&
        !user.running &&
        !user.error &&
        !user.cancelled &&
        Boolean(user.text.trim()) &&
        !assistant.running &&
        !assistant.error &&
        !assistant.cancelled &&
        Boolean(assistant.text.trim());
      if (isCompletePair) completedTurns.push(user, assistant);
      if (assistant.role === "assistant") i += 1;
    }

    const recentMessages = completedTurns.slice(-MAX_HISTORY_ROUNDS * 2);

    for (const msg of recentMessages) {
      if (msg.role === "user") {
        history.push({
          role: "user",
          content: msg.text,
          file_paths: msg.filePaths || [],
          artifact_paths: [],
        });
      } else {
        // Assistant message: include artifact paths
        const artifactPaths = (msg.artifacts || []).map((a) => a.rel_path);
        history.push({
          role: "assistant",
          content: msg.text,
          file_paths: [],
          artifact_paths: artifactPaths,
        });
      }
    }

    return history;
  }

  async function handleSend(task: string, deepThinking: boolean) {
    if (!sessionId) return;
    const filePaths = Array.from(selected);
    const now = Date.now();
    const userMsg: ChatMessage = {
      id: nextId(),
      role: "user",
      text: task,
      filePaths: filePaths,
      timestamp: now,
    };
    const assistantId = nextId();
    const assistantMsg: ChatMessage = {
      id: assistantId,
      role: "assistant",
      text: "",
      trace: [],
      running: true,
      timestamp: now,
    };
    setMessages((prev) => [...prev, userMsg, assistantMsg]);
    setBusy(true);

    // Build conversation history from previous messages
    const conversationHistory = buildConversationHistory();

    try {
      const runId = await api.startChat(
        sessionId,
        task,
        filePaths,
        conversationHistory,
        deepThinking
      );
      patchMessage(assistantId, { runId });
      // Remember the in-flight run so a refresh can reconnect.
      localStorage.setItem(
        LS_ACTIVE,
        JSON.stringify({ runId, messageId: assistantId })
      );
      subscribe(sessionId, runId, assistantId);
    } catch (e) {
      patchMessage(assistantId, {
        running: false,
        error: e instanceof Error ? e.message : String(e),
      });
      setBusy(false);
      localStorage.removeItem(LS_ACTIVE);
    }
  }

  async function handleAnalysisResume(
    sourceRunId: string,
    resumeToken: string,
    option: ClarificationOption
  ) {
    if (!sessionId || busy) return;
    const now = Date.now();
    const userMsg: ChatMessage = {
      id: nextId(),
      role: "user",
      text: option.label,
      timestamp: now,
    };
    const assistantId = nextId();
    const assistantMsg: ChatMessage = {
      id: assistantId,
      role: "assistant",
      text: "",
      trace: [],
      running: true,
      timestamp: now,
    };
    setMessages((prev) => [...prev, userMsg, assistantMsg]);
    setBusy(true);
    try {
      const runId = await api.resumeAnalysis(
        sessionId,
        sourceRunId,
        resumeToken,
        option
      );
      patchMessage(assistantId, { runId });
      localStorage.setItem(
        LS_ACTIVE,
        JSON.stringify({ runId, messageId: assistantId })
      );
      subscribe(sessionId, runId, assistantId);
    } catch (e) {
      patchMessage(assistantId, {
        running: false,
        error: e instanceof Error ? e.message : String(e),
      });
      setBusy(false);
    }
  }

  if (initError) {
    return (
      <div className="init-error">
        无法连接后端：{initError}
        <br />
        请确认已启动 <code>uvicorn webapp.backend.main:app</code>。
      </div>
    );
  }

  if (!sessionId) {
    return <div className="loading">正在初始化会话…</div>;
  }

  return (
    <div className="app">
      <header className="header">
        <h1><SparklesIcon size={18} /> TableFlow Chat</h1>
      </header>
      <div className="layout">
        <aside className={`sidebar ${sidebarCollapsed ? "collapsed" : ""}`}>
          {!sidebarCollapsed && (
            <>
              <div
                className="dropzone"
                onDragOver={(e) => e.preventDefault()}
                onDrop={(e) => {
                  e.preventDefault();
                  handleUploadFiles(e.dataTransfer.files);
                }}
                onClick={() => uploadInputRef?.current?.click()}
              >
                {uploadBusy ? "上传中…" : (<><UploadIcon size={15} /> 拖拽文件到此处，或点击选择</>)}
                <input
                  ref={uploadInputRef}
                  type="file"
                  multiple
                  hidden
                  onChange={(e) => handleUploadFiles(e.target.files)}
                />
              </div>
              {uploadError && <div className="error">{uploadError}</div>}
              <FileUpload
                sessionId={sessionId}
                files={files}
                results={results}
                selected={selected}
                filesCollapsed={filesCollapsed}
                resultsCollapsed={resultsCollapsed}
                onToggle={toggleFile}
                onToggleAll={toggleAll}
                onToggleFilesCollapse={toggleFilesCollapsed}
                onToggleResultsCollapse={toggleResultsCollapsed}
                onPreview={loadPreview}
                onDeleted={(relPath) => {
                  setFiles((prev) => prev.filter((f) => f.rel_path !== relPath));
                  setSelected((prev) => { const n = new Set(prev); n.delete(relPath); return n; });
                  if (previewPath === relPath) {
                    setPreview(null);
                    setPreviewPath(null);
                  }
                }}
              />
              <button
                className="sidebar-collapse-btn"
                onClick={toggleSidebarCollapsed}
                title="折叠侧栏"
              >
                <ChevronLeftIcon size={14} />
              </button>
            </>
          )}
        </aside>
        {sidebarCollapsed && (
          <button
            className="sidebar-expand-btn"
            onClick={toggleSidebarCollapsed}
            title="展开侧栏"
          >
            <ChevronRightIcon size={14} />
          </button>
        )}
        <main className="main">
          {vizCollapsed ? (
            <button
              className="viz-expand-btn"
              onClick={() => setVizCollapsed(false)}
              title="展开数据预览"
            >
              <ChevronDownIcon size={16} />
            </button>
          ) : (
            <VisualizationPanel
              sessionId={sessionId}
              preview={preview}
              previewPath={previewPath}
              charts={charts}
              loading={vizLoading}
              error={vizError}
              onPreview={loadPreview}
              onCreateChart={createChart}
              onCollapse={() => setVizCollapsed(true)}
            />
          )}
          <ChatPanel
            sessionId={sessionId}
            messages={messages}
            busy={busy}
            onSend={handleSend}
            onCancel={handleCancel}
            onAnalysisResume={handleAnalysisResume}
          />
        </main>
      </div>
    </div>
  );
}
