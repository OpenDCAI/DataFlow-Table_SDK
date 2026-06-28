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

export interface ProgressEvent {
  type: "progress";
  logger: string;
  line: string;
}

export interface ResultEvent {
  final_text: string;
  tool_calls: { name: string; input?: unknown }[];
  artifacts: ArtifactInfo[];
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  text: string;
  trace?: string[];
  artifacts?: ArtifactInfo[];
  running?: boolean;
  cancelled?: boolean;
  error?: string;
}
