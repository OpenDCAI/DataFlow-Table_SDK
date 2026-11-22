export interface SessionInfo {
  session_id: string;
  work_dir: string;
}

/** One entry in the session-history sidebar. */
export interface SessionSummary {
  session_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  message_count: number;
}

/** A past session's persisted chat transcript, used to restore it. */
export interface SessionState {
  session_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  messages: ChatMessage[];
}

export interface FileInfo {
  name: string;
  rel_path: string;
  size_bytes: number;
  kind: string;
}

export interface ArtifactInfo {
  rel_path: string;
  size_bytes: number;
  kind: string;
}

export interface PreviewColumn {
  name: string;
  dtype: string;
  non_null: number;
  nulls: number;
  unique: number;
  min?: number;
  max?: number;
  mean?: number;
  sample_values?: unknown[];
}

export interface DataPreview {
  name: string;
  rows: number;
  column_count: number;
  columns: PreviewColumn[];
  head: Record<string, unknown>[];
  truncated: boolean;
  rel_path?: string | null;
  kind?: string;
  preview_type?: "table" | "workbook" | "json" | "image" | "sqlite" | "text" | "unsupported";
  is_tabular?: boolean;
  sheets?: { name: string; active?: boolean; rows?: number | null }[];
  active_sheet?: string | null;
  database_tables?: { name: string; rows?: number | null; active?: boolean }[];
  active_table?: string | null;
  json_structure?: { path: string; type: string; size?: number; sample?: unknown }[];
  json_sample?: unknown;
  text_sample?: string | null;
  message?: string | null;
}

export interface ArtifactPreview {
  artifact: ArtifactInfo;
  preview: DataPreview;
}

export interface ChartRecommendation {
  chart_type: string;
  x?: string | null;
  y?: string | null;
  title: string;
  reason: string;
}

export interface ChartRequest {
  path: string;
  chart_type: string;
  x?: string | null;
  y?: string | null;
  sheet?: string | null;
  table?: string | null;
  title?: string | null;
  limit?: number;
}

export interface ChartResponse {
  chart_id: string;
  chart_type: string;
  title: string;
  image: ArtifactInfo;
  spec: ArtifactInfo;
}

export interface ProgressEvent {
  type: "progress";
  logger: string;
  line: string;
}

export interface AnalysisEvent {
  /** Structured lifecycle event. `analysis_event` comes from the analysis
   *  stage; `stage_event` is the same shape emitted by the other stage
   *  runners (extraction/processing/visualization) with a `stage` field. */
  type: "analysis_event" | "stage_event";
  /** Present on stage_event only: which stage runner emitted it. */
  stage?: "extraction" | "processing" | "analysis" | "visualization" | string;
  /** Present on stage_event only: epoch milliseconds of emission. */
  ts?: number;
  /** Stable i18n key for `title` (backend-emitted events). When absent or
   *  unknown to the catalog, the literal `title` is displayed as-is. */
  message_key?: string;
  /** Stable i18n key for `detail`, with its interpolation params. */
  detail_key?: string;
  detail_params?: Record<string, string | number>;
  /** Generated source this step ran (Python from the processing workspace,
   *  SQL from extraction). Truncated by the backend for live streaming. */
  code?: string;
  code_language?: "python" | "sql" | string;
  /** Path of a saved script that was re-run instead of inline source. */
  code_ref?: string;
  /** Combined stdout/stderr of the step, when it produced any. */
  output?: string;
  /** True when the execution reported failure (styles the output as an error). */
  output_failed?: boolean;
  analysis_id: string;
  attempt_id?: number;
  parent_attempt_id?: number | null;
  seq: number;
  phase: "route" | "prepare" | "inspect" | "compute" | "delegate" | "synthesize" | "complete" | string;
  status: "started" | "completed" | "failed" | "running" | "needs_input" | "degraded";
  title: string;
  detail?: string;
  elapsed_ms: number;
  duration_ms?: number;
  route?: "direct" | "focused" | "deep";
  execution_mode?: "quick" | "standard" | "expanded";
  delivery_mode?: "chat" | "report";
  response_language?: "zh-CN" | "en";
  visibility?: "user" | "debug";
  recovered?: boolean;
  reason_code?: string;
  response_type?: "direct_answer" | "brief_analysis" | "analysis_report";
  source_count?: number;
  tool_name?: string;
  tool_use_id?: string;
  tool_input?: Record<string, unknown>;
  result_preview?: string;
  agent_id?: string;
  agent_type?: string;
  report_generated?: boolean;
  resume_token?: string;
  options?: ClarificationOption[];
  needs_input?: NeedsInput;
}

export interface ClarificationOption {
  id: string;
  label: string;
  description?: string;
}

export interface NeedsInput {
  status: "needs_input";
  question: string;
  reason: string;
  options: ClarificationOption[];
  allow_free_text: boolean;
  resume_token: string;
  preliminary_result?: {
    title: string;
    summary: string;
    observations: string[];
  };
}

export interface ResultEvent {
  final_text: string;
  tool_calls: { name: string; input?: unknown }[];
  artifacts: ArtifactInfo[];
  artifact_previews?: ArtifactPreview[];
  analysis_details?: AnalysisDetails | null;
}

export interface EvidenceTrace {
  evidence_id: string;
  attempt_id?: number;
  title: string;
  tool: string;
  tool_input?: Record<string, unknown>;
  summary: string;
  explanation?: string;
  source?: string | null;
  duration_ms?: number;
  code: string;
  result: unknown;
}

export interface AnalysisFinding {
  title: string;
  finding: string;
  evidence: string[];
  sources: string[];
  confidence: "high" | "medium" | "low";
  evidence_refs?: string[];
}

export interface QuestionAnswer {
  question: string;
  answer: string;
  evidence: string[];
  limitation?: string;
  evidence_refs?: string[];
}

export interface FollowUpSuggestion {
  label: string;
  question: string;
  rationale?: string;
}

export interface AnalysisDetails {
  status: "completed" | "needs_input" | string;
  needs_input?: NeedsInput;
  response_type?: "direct_answer" | "brief_analysis" | "analysis_report";
  question_answers: QuestionAnswer[];
  key_findings: AnalysisFinding[];
  limitations: string[];
  evidence_traces: EvidenceTrace[];
  follow_up_suggestions: FollowUpSuggestion[];
  analysis_logic?: AnalysisLogic;
}

export interface AnalysisLogic {
  summary: string;
  planned_steps: string[];
  actual_steps: {
    title: string;
    description: string;
    evidence_refs: string[];
  }[];
}

export interface PlanStep {
  id: string;
  title: string;
  /** Raw executor text from the PLAN line, e.g. "run_processing" or "direct(Bash/Read)". */
  executor?: string;
  kind?: "subtask" | "deliver" | string;
}

/** The router's decomposition plan (PLAN protocol), parsed by the backend. */
export interface PlanEvent {
  type: "plan";
  plan_text: string;
  steps: PlanStep[];
  revised?: boolean;
  ts?: number;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  text: string;
  trace?: string[];
  analysisEvents?: AnalysisEvent[];
  plan?: PlanEvent | null;
  artifacts?: ArtifactInfo[];
  artifactPreviews?: ArtifactPreview[];
  analysisDetails?: AnalysisDetails | null;
  running?: boolean;
  cancelled?: boolean;
  error?: string;
  deleted?: boolean;
  // For user messages: files selected when sending
  filePaths?: string[];
  // For user messages: whether deep thinking was enabled when sending
  deepThinking?: boolean;
  // Timestamp when the message was created (ms epoch)
  timestamp?: number;
  runId?: string;
}

export interface ConversationHistoryItem {
  role: string;
  content: string;
  file_paths: string[];
  artifact_paths: string[];
}
