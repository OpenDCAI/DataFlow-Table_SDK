export interface SessionInfo {
  session_id: string;
  work_dir: string;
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
  sheets?: string[];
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

export interface ResultEvent {
  final_text: string;
  tool_calls: { name: string; input?: unknown }[];
  artifacts: ArtifactInfo[];
  artifact_previews?: ArtifactPreview[];
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  text: string;
  trace?: string[];
  artifacts?: ArtifactInfo[];
  artifactPreviews?: ArtifactPreview[];
  running?: boolean;
  cancelled?: boolean;
  error?: string;
  // For user messages: files selected when sending
  filePaths?: string[];
  // Timestamp when the message was created (ms epoch)
  timestamp?: number;
}

export interface ConversationHistoryItem {
  role: string;
  content: string;
  file_paths: string[];
  artifact_paths: string[];
}
