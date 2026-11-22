import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  ArtifactInfo,
  ChartRequest,
  ChartResponse,
  ChatMessage,
  ClarificationOption,
  ConversationHistoryItem,
  DataPreview,
  FileInfo,
  SessionSummary,
} from "./types";
import * as api from "./api";
import { FileUpload } from "./components/FileUpload";
import { SessionPanel } from "./components/SessionPanel";
import { ChatPanel } from "./components/ChatPanel";
import { VisualizationPanel } from "./components/VisualizationPanel";
import { Workbench } from "./components/Workbench";
import { codeStepsFromEvents } from "./components/CodePanel";
import { ToastProvider } from "./components/Toast";
import { useI18n } from "./lib/i18n";
import {
  ChevronLeftIcon,
  ChevronRightIcon,
  ChevronDownIcon,
  FileTextIcon,
  LogoIcon,
  PackageIcon,
  UploadIcon,
} from "./components/Icons";

let _counter = 0;
const nextId = () => `m${Date.now()}_${_counter++}`;

const LS_SID = "tf_session_id";
const LS_ACTIVE = "tf_active_run"; // { runId, messageId } of an in-flight run
// A settled transcript is written once the user stops changing it. Streamed
// runs are excluded entirely (see the save effect), so this only smooths out
// bursts like editing or deleting messages.
const SAVE_DEBOUNCE_MS = 1000;
const LS_FILES_COLLAPSED = "tf_files_collapsed";
const LS_RESULTS_COLLAPSED = "tf_results_collapsed";
const LS_LEFT_COLLAPSED = "tf_left_collapsed";
const LS_RIGHT_COLLAPSED = "tf_right_collapsed";

function loadCollapsed(key: string): boolean {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) === true : false;
  } catch {
    return false;
  }
}

export default function App() {
  const { lang, setLang, t } = useI18n();
  const [sessionId, setSessionId] = useState<string | null>(null);  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [files, setFiles] = useState<FileInfo[]>([]);
  const [results, setResults] = useState<ArtifactInfo[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [messages, setMessages] = useState<ChatMessage[]>([]);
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
  const [leftCollapsed, setLeftCollapsed] = useState<boolean>(() =>
    loadCollapsed(LS_LEFT_COLLAPSED)
  );
  const [rightCollapsed, setRightCollapsed] = useState<boolean>(() =>
    loadCollapsed(LS_RIGHT_COLLAPSED)
  );
  const [vizCollapsed, setVizCollapsed] = useState(false);
  // Code the agent generated during the most recent exchange. The workbench's
  // code tab shows the current task, so this deliberately tracks the latest
  // assistant message rather than accumulating across the whole session.
  const codeSteps = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      const m = messages[i];
      if (m.role === "assistant" && !m.deleted) {
        return codeStepsFromEvents(m.analysisEvents ?? []);
      }
    }
    return [];
  }, [messages]);
  const cleanupRef = useRef<(() => void) | null>(null);
  // Guards the mount-time init against React StrictMode's double-invoke in dev,
  // which would otherwise race two concurrent init() calls and mint duplicate
  // sessions before either sees the other's creation.
  const didInitRef = useRef(false);
  const activeRunRef = useRef<{ runId: string; sid: string } | null>(null);
  const uploadInputRef = useRef<HTMLInputElement>(null);
  const [uploadBusy, setUploadBusy] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  // Which session the `messages` state currently belongs to. Switching sessions
  // updates `sessionId` and `messages` in separate renders, so a save effect
  // keyed only on "skip the next run" would fire mid-switch and persist one
  // session's id with another's transcript. Saving only when this matches
  // `sessionId` makes the pairing explicit instead of order-dependent.
  const loadedSessionRef = useRef<string | null>(null);
  // Mirrors of `messages`/`busy` so the chat callbacks can read current state
  // without listing it as a dependency. Keeping those callbacks referentially
  // stable is what lets the memoized MessageItem skip re-rendering the whole
  // transcript on every streamed event.
  const messagesStateRef = useRef<ChatMessage[]>(messages);
  const busyRef = useRef(busy);
  const saveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const saveImmediatelyRef = useRef(false);

  useEffect(() => {
    messagesStateRef.current = messages;
  }, [messages]);

  useEffect(() => {
    busyRef.current = busy;
  }, [busy]);

  function patchMessage(id: string, patch: Partial<ChatMessage>) {
    setMessages((prev) => prev.map((m) => (m.id === id ? { ...m, ...patch } : m)));
  }

  const cancelPendingSave = useCallback(() => {
    if (saveTimerRef.current !== null) {
      clearTimeout(saveTimerRef.current);
      saveTimerRef.current = null;
    }
  }, []);

  /** Write the transcript now, dropping any pending debounced save. */
  const flushSave = useCallback(
    (sid: string | null, transcript: ChatMessage[]) => {
      cancelPendingSave();
      if (!sid) return;
      // Only the PUT — the session list is refreshed separately at meaningful
      // events (run done, new/delete session) so saves don't each chase a GET.
      api.saveSessionState(sid, transcript).catch(() => undefined);
    },
    [cancelPendingSave]
  );

  function makeToggle(key: string, setter: (fn: (prev: boolean) => boolean) => void) {
    return () =>
      setter((prev) => {
        const next = !prev;
        localStorage.setItem(key, JSON.stringify(next));
        return next;
      });
  }

  const toggleFilesCollapsed = makeToggle(LS_FILES_COLLAPSED, setFilesCollapsed);
  const toggleResultsCollapsed = makeToggle(LS_RESULTS_COLLAPSED, setResultsCollapsed);
  const toggleLeftCollapsed = makeToggle(LS_LEFT_COLLAPSED, setLeftCollapsed);
  const toggleRightCollapsed = makeToggle(LS_RIGHT_COLLAPSED, setRightCollapsed);

  const refreshSessions = useCallback(() => {
    api.listSessions().then(setSessions).catch(() => undefined);
  }, []);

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
  const refreshResults = useCallback((sid: string) => {
    api.listArtifacts(sid).then(setResults).catch(() => undefined);
  }, []);

  // Subscribe to a run's SSE stream, wiring events to the assistant message.
  const subscribe = useCallback((sid: string, runId: string, assistantId: string) => {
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
      // The router's PLAN (or REVISED PLAN) replaces the message's plan card.
      onPlan: (plan) => patchMessage(assistantId, { plan }),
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
        // The save effect skips writes while a run streams, so ask it to write
        // the completed transcript straight away instead of after the debounce.
        saveImmediatelyRef.current = true;
        setBusy(false);
        activeRunRef.current = null;
        localStorage.removeItem(LS_ACTIVE);
        refreshResults(sid);
        refreshSessions();
      },
    });
  }, [refreshResults, refreshSessions]);

  function handleCancel() {
    const active = activeRunRef.current;
    if (active) api.cancelRun(active.sid, active.runId);
  }

  /** Load a session's files, results, and transcript into the UI. */
  const loadSession = useCallback(async (sid: string) => {
    // Block the save effect until this session's transcript is in place.
    loadedSessionRef.current = null;
    setPreview(null);
    setPreviewPath(null);
    setCharts([]);
    setVizError(null);
    setSelected(new Set());
    const [state, fileList] = await Promise.all([
      api.getSessionState(sid).catch(() => null),
      api.listFiles(sid).catch(() => [] as FileInfo[]),
    ]);
    // A restored transcript never has an in-flight run: any message still
    // marked running died with the previous process, so clear the flag rather
    // than leaving a spinner that never resolves.
    setMessages(
      (state?.messages ?? []).map((m) => (m.running ? { ...m, running: false } : m))
    );
    setFiles(fileList);
    refreshResults(sid);
    loadedSessionRef.current = sid;
  }, []);

  // Restore or create session on mount; reconnect an in-flight run if present.
  useEffect(() => {
    if (didInitRef.current) return;
    didInitRef.current = true;
    async function init() {
      const stored = localStorage.getItem(LS_SID);
      // The session list and the stored-id probe are independent — run them
      // concurrently instead of as a serial waterfall so cold start is faster.
      const [known, probeOk] = await Promise.all([
        api.listSessions().catch(() => [] as SessionSummary[]),
        stored ? api.probeSession(stored) : Promise.resolve(false),
      ]);
      setSessions(known);
      let activeId: string | null = null;
      if (stored && probeOk) {
        activeId = stored;
        setSessionId(stored);
        await loadSession(stored);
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
      } else {
        // No usable stored session. Reuse the newest empty session if one is
        // lying around instead of minting another — otherwise every reload with
        // a stale/cleared session id would leave behind a "新会话" entry.
        const reusable = known.find((s) => s.message_count === 0);
        if (reusable) {
          activeId = reusable.session_id;
          localStorage.setItem(LS_SID, activeId);
          localStorage.removeItem(LS_ACTIVE);
          setSessionId(activeId);
          await loadSession(activeId);
        } else {
          try {
            const s = await api.createSession();
            activeId = s.session_id;
            localStorage.setItem(LS_SID, activeId);
            localStorage.removeItem(LS_ACTIVE);
            setMessages([]);
            setFiles([]);
            setSessionId(activeId);
            loadedSessionRef.current = activeId;
            refreshSessions();
          } catch (e) {
            setInitError(e instanceof Error ? e.message : String(e));
          }
        }
      }

      // Clean up leftover empty sessions (not the active one) so the sidebar
      // doesn't accumulate multiple "新会话" entries across reloads.
      if (activeId) {
        for (const s of known) {
          if (s.session_id !== activeId && s.message_count === 0) {
            void api.deleteSession(s.session_id).catch(() => {});
          }
        }
      }
    }
    init();
    // Stream cleanup is handled by a separate unmount effect below so React
    // StrictMode's setup-cleanup-setup cycle can't fire it before the async
    // init has set cleanupRef.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Close the SSE stream on real unmount. Kept separate from the guarded init
  // above: StrictMode runs the init effect's cleanup before the async init
  // finishes (cleanupRef is still null then), so folding cleanup into the init
  // effect would miss the stream. This effect's cleanup always reads the latest
  // cleanupRef value at unmount time.
  useEffect(() => () => cleanupRef.current?.(), []);

  // Persist the transcript to the backend so a restart can restore it. Only
  // saves once `messages` is known to belong to `sessionId` (see the ref's
  // comment), so switching sessions can't cross-write transcripts.
  //
  // A streaming run mutates `messages` on every progress line, and each save is
  // a full-transcript PUT that the backend fsyncs. Writing per event made the
  // request volume grow with the square of the run length and starved the UI of
  // connections, so streamed runs are skipped and the completed transcript is
  // written once from `onDone`. Everything else is debounced.
  useEffect(() => {
    if (!sessionId || loadedSessionRef.current !== sessionId) return;
    if (busy) return;

    if (saveImmediatelyRef.current) {
      saveImmediatelyRef.current = false;
      flushSave(sessionId, messages);
      return;
    }

    cancelPendingSave();
    saveTimerRef.current = setTimeout(() => {
      saveTimerRef.current = null;
      flushSave(sessionId, messages);
    }, SAVE_DEBOUNCE_MS);
    return cancelPendingSave;
  }, [messages, sessionId, busy, flushSave, cancelPendingSave]);

  // Don't lose a debounced transcript when the tab goes away.
  useEffect(() => {
    const onHide = () => {
      if (saveTimerRef.current === null) return;
      const sid = loadedSessionRef.current;
      if (sid) flushSave(sid, messagesStateRef.current);
    };
    window.addEventListener("pagehide", onHide);
    document.addEventListener("visibilitychange", onHide);
    return () => {
      window.removeEventListener("pagehide", onHide);
      document.removeEventListener("visibilitychange", onHide);
    };
  }, [flushSave]);

  async function handleNewSession() {
    if (busy) return;
    // Already sitting in an untouched session — nothing to create.
    if (messages.length === 0 && loadedSessionRef.current === sessionId) return;
    try {
      cleanupRef.current?.();
      // Land any debounced transcript against the session it belongs to before
      // `loadedSessionRef` moves on.
      flushSave(loadedSessionRef.current, messagesStateRef.current);
      loadedSessionRef.current = null;
      const s = await api.createSession();
      localStorage.setItem(LS_SID, s.session_id);
      localStorage.removeItem(LS_ACTIVE);
      setSessionId(s.session_id);
      setMessages([]);
      setFiles([]);
      setResults([]);
      setSelected(new Set());
      setPreview(null);
      setPreviewPath(null);
      setCharts([]);
      setVizError(null);
      loadedSessionRef.current = s.session_id;
      refreshSessions();
    } catch (e) {
      setInitError(e instanceof Error ? e.message : String(e));
    }
  }

  async function handleSelectSession(sid: string) {
    if (busy || sid === sessionId) return;
    cleanupRef.current?.();
    localStorage.setItem(LS_SID, sid);
    localStorage.removeItem(LS_ACTIVE);
    setSessionId(sid);
    await loadSession(sid);
  }

  async function handleDeleteSession(sid: string) {
    try {
      await api.deleteSession(sid);
    } catch {
      // fall through: refresh will show whether it actually went away
    }
    if (sid === sessionId) {
      // Deleted the open session: fall back to the newest remaining one, or
      // create a fresh session if none is left.
      const remaining = (await api.listSessions().catch(() => [])).filter(
        (s) => s.session_id !== sid
      );
      setSessions(remaining);
      if (remaining.length > 0) {
        localStorage.setItem(LS_SID, remaining[0].session_id);
        setSessionId(remaining[0].session_id);
        await loadSession(remaining[0].session_id);
      } else {
        await handleNewSession();
      }
      return;
    }
    refreshSessions();
  }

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

  // Build conversation history from messages (last 10 rounds = 20 messages).
  // Accepts an optional source array so retry can build history from only the
  // messages preceding the retried turn.
  function buildConversationHistory(source?: ChatMessage[]): ConversationHistoryItem[] {
    const msgs = source ?? messages;
    const MAX_HISTORY_ROUNDS = 10;
    const history: ConversationHistoryItem[] = [];

    // Keep only completed user/assistant pairs. Previously, a failed assistant
    // message was removed while its user request remained, making that old
    // request look like an unfinished instruction on the next turn.
    const completedTurns: ChatMessage[] = [];
    for (let i = 0; i + 1 < msgs.length; i += 1) {
      const user = msgs[i];
      const assistant = msgs[i + 1];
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
        // Assistant message: if deleted, use empty content (keeps the user
        // turn in history but signals no assistant response for this round).
        const artifactPaths = msg.deleted ? [] : (msg.artifacts || []).map((a) => a.rel_path);
        history.push({
          role: "assistant",
          content: msg.deleted ? "" : msg.text,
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
      deepThinking,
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

  async function handleRetry(userMessageId: string) {
    if (!sessionId || busy) return;
    const idx = messages.findIndex((m) => m.id === userMessageId);
    if (idx < 0) return;
    const userMsg = messages[idx];
    if (userMsg.role !== "user") return;
    const assistantMsg = messages[idx + 1];
    if (!assistantMsg || assistantMsg.role !== "assistant") return;
    const assistantId = assistantMsg.id;

    // Discard any messages after the retried turn — the regenerated answer
    // may take the conversation in a different direction.
    if (idx + 2 < messages.length) {
      setMessages((prev) => prev.slice(0, idx + 2));
    }

    // Reset the assistant message to a fresh running state.
    // Update timestamp so the elapsed-time indicator restarts from zero.
    patchMessage(assistantId, {
      text: "",
      trace: [],
      analysisEvents: [],
      artifacts: undefined,
      artifactPreviews: undefined,
      analysisDetails: null,
      running: true,
      error: undefined,
      cancelled: undefined,
      runId: undefined,
      timestamp: Date.now(),
    });
    setBusy(true);

    // Build history from only the messages before the retried user message
    const conversationHistory = buildConversationHistory(messages.slice(0, idx));

    try {
      const runId = await api.startChat(
        sessionId,
        userMsg.text,
        userMsg.filePaths ?? [],
        conversationHistory,
        userMsg.deepThinking ?? false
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
      localStorage.removeItem(LS_ACTIVE);
    }
  }

  function handleDeleteRound(userMessageId: string) {
    setMessages((prev) => {
      const idx = prev.findIndex((m) => m.id === userMessageId);
      if (idx < 0) return prev;
      // Remove the user message and every assistant message that belongs to this
      // round (clarification exchanges can produce several), stopping at the next
      // user message. Using idx+2 assumed exactly one assistant reply and would
      // wrongly swallow a following user message when no reply existed.
      let endIdx = idx + 1;
      while (endIdx < prev.length && prev[endIdx].role !== "user") {
        endIdx++;
      }
      return prev.slice(0, idx).concat(prev.slice(endIdx));
    });
  }

  function handleDeleteAssistant(assistantMessageId: string) {
    patchMessage(assistantMessageId, { deleted: true });
  }

  async function handleCopyAssistant(assistantMessageId: string) {
    const msg = messages.find((m) => m.id === assistantMessageId);
    if (!msg) return;
    try {
      await navigator.clipboard.writeText(msg.text);
    } catch {
      // clipboard may be unavailable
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
        {t("app.backendUnreachable", { error: initError })}
        <br />
        {t("app.backendHint")} <code>uvicorn webapp.backend.main:app</code>
      </div>
    );
  }

  if (!sessionId) {
    // Render the app shell immediately so cold start shows structure instead of
    // a bare text line; session data fills in once init resolves.
    return (
      <div className="app">
        <header className="header">
          <h1><span className="logo-icon"><LogoIcon size={16} /></span> TableFlow Chat</h1>
        </header>
        <div className="layout">
          <aside className="sidebar sidebar-left" />
          <main className="main">
            <div className="loading">{t("app.initializing")}</div>
          </main>
          <aside className="sidebar sidebar-right" />
        </div>
      </div>
    );
  }

  function handleExportMarkdown() {
    const lines: string[] = [t("export.title"), ""];
    for (const m of messages.filter((x) => !x.deleted)) {
      const ts = m.timestamp
        ? new Date(m.timestamp).toLocaleString(lang === "zh" ? "zh-CN" : "en-US")
        : "";
      if (m.role === "user") {
        lines.push(`## ${t("export.user")}${ts ? ` · ${ts}` : ""}`, "");
        if (m.filePaths?.length) {
          lines.push(
            `> ${t("export.attachments")}: ${m.filePaths.map((p) => p.split("/").pop()).join(", ")}`,
            ""
          );
        }
        lines.push(m.text, "");
      } else {
        lines.push(`## ${t("export.assistant")}${ts ? ` · ${ts}` : ""}`, "");
        if (m.error) lines.push(`> ${t("export.error")}: ${m.error}`, "");
        else if (m.cancelled) lines.push(`> ${t("export.cancelled")}`, "");
        lines.push(m.text || t("export.noText"), "");
        if (m.artifacts?.length) {
          lines.push(t("export.artifacts"), "");
          for (const a of m.artifacts) lines.push(`- ${a.rel_path} (${a.kind})`);
          lines.push("");
        }
      }
    }
    const blob = new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `tableflow-conversation-${sessionId}.md`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  }

  return (
    <ToastProvider>
    <div className="app">
      <header className="header">
        <h1><span className="logo-icon"><LogoIcon size={16} /></span> TableFlow Chat</h1>
        <div className="header-actions">
          <button
            type="button"
            className="header-btn lang-toggle"
            onClick={() => setLang(lang === "zh" ? "en" : "zh")}
            data-tip={lang === "zh" ? t("app.switchToEnglish") : t("app.switchToChinese")}
            aria-label={t("app.language")}
          >
            <span className={lang === "zh" ? "lang-opt active" : "lang-opt"}>中</span>
            <span className="lang-sep">/</span>
            <span className={lang === "en" ? "lang-opt active" : "lang-opt"}>EN</span>
          </button>
          {messages.length > 0 && (
            <button
              type="button"
              className="header-btn"
              onClick={handleExportMarkdown}
              data-tip={t("app.exportChatTip")}
            >
              <FileTextIcon size={15} />
              <span>{t("app.exportChat")}</span>
            </button>
          )}
          {results.length > 0 && (
            <a
              className="header-btn"
              href={api.exportZipUrl(sessionId)}
              download
              data-tip={t("app.exportResultsTip")}
            >
              <PackageIcon size={15} />
              <span>{t("app.exportResults")}</span>
            </a>
          )}
        </div>
      </header>
      <div className="layout">
        <aside className={`sidebar sidebar-left ${leftCollapsed ? "collapsed" : ""}`}>
          {!leftCollapsed && (
            <>
              <div className="sidebar-scroll">
                <SessionPanel
                  sessions={sessions}
                  activeSessionId={sessionId}
                  busy={busy}
                  onNewSession={handleNewSession}
                  onSelectSession={handleSelectSession}
                  onDeleteSession={handleDeleteSession}
                />
              </div>
              <button
                className="sidebar-collapse-btn"
                onClick={toggleLeftCollapsed}
                title={t("app.collapseSessions")}
              >
                <ChevronLeftIcon size={14} />
              </button>
            </>
          )}
        </aside>
        {leftCollapsed && (
          <button
            className="sidebar-expand-btn"
            onClick={toggleLeftCollapsed}
            title={t("app.expandSessions")}
          >
            <ChevronRightIcon size={14} />
          </button>
        )}
        <main className="main">
          <ChatPanel
            sessionId={sessionId}
            messages={messages}
            busy={busy}
            files={files}
            onSend={handleSend}
            onCancel={handleCancel}
            onRetry={handleRetry}
            onDeleteRound={handleDeleteRound}
            onDeleteAssistant={handleDeleteAssistant}
            onCopyAssistant={handleCopyAssistant}
            onAnalysisResume={handleAnalysisResume}
            onAttachFiles={handleUploadFiles}
          />
        </main>
        <aside className={`sidebar sidebar-right ${rightCollapsed ? "collapsed" : ""}`}>
          {!rightCollapsed && (
            <>
              <Workbench
                codeSteps={codeSteps}
                running={busy}
                fileCount={files.length + results.length}
                dataPanel={
                  vizCollapsed ? (
                    <button
                      className="viz-expand-btn"
                      onClick={() => setVizCollapsed(false)}
                      title={t("app.expandPreview")}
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
                  )
                }
                filesPanel={
                  <div className="sidebar-scroll">
                    <div
                      className="dropzone"
                      onDragOver={(e) => e.preventDefault()}
                      onDrop={(e) => {
                        e.preventDefault();
                        handleUploadFiles(e.dataTransfer.files);
                      }}
                      onClick={() => uploadInputRef?.current?.click()}
                    >
                      {uploadBusy ? t("app.uploading") : (<><UploadIcon size={15} /> {t("app.dropHint")}</>)}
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
                      onResultDeleted={(relPath) => {
                        setResults((prev) => prev.filter((r) => r.rel_path !== relPath));
                        setSelected((prev) => { const n = new Set(prev); n.delete(relPath); return n; });
                        if (previewPath === relPath) {
                          setPreview(null);
                          setPreviewPath(null);
                        }
                      }}
                      onRestoreFile={(file, wasSelected) => {
                        setFiles((prev) => [...prev, file]);
                        if (wasSelected) setSelected((prev) => new Set(prev).add(file.rel_path));
                      }}
                      onRestoreResult={(artifact, wasSelected) => {
                        setResults((prev) => [...prev, artifact]);
                        if (wasSelected) setSelected((prev) => new Set(prev).add(artifact.rel_path));
                      }}
                    />
                  </div>
                }
              />
              <button
                className="sidebar-collapse-btn sidebar-collapse-btn-right"
                onClick={toggleRightCollapsed}
                title={t("app.collapseFiles")}
              >
                <ChevronRightIcon size={14} />
              </button>
            </>
          )}
        </aside>
        {rightCollapsed && (
          <button
            className="sidebar-expand-btn sidebar-expand-btn-right"
            onClick={toggleRightCollapsed}
            title={t("app.expandFiles")}
          >
            <ChevronLeftIcon size={14} />
          </button>
        )}
      </div>
    </div>
    </ToastProvider>
  );
}
