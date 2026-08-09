"""Pydantic request/response models for the web UI API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SessionInfo(BaseModel):
    session_id: str
    work_dir: str


class SessionSummary(BaseModel):
    """One entry in the session list shown in the sidebar."""

    session_id: str
    title: str
    created_at: str
    updated_at: str
    message_count: int


class SessionListResponse(BaseModel):
    sessions: list[SessionSummary]


class SessionStateResponse(BaseModel):
    """Everything the frontend needs to restore a past session verbatim."""

    session_id: str
    title: str
    created_at: str
    updated_at: str
    messages: list[dict[str, Any]] = Field(default_factory=list)


class SessionStateRequest(BaseModel):
    """Frontend-pushed chat transcript, persisted so a restart can restore it."""

    messages: list[dict[str, Any]] = Field(default_factory=list)


class FileInfo(BaseModel):
    name: str
    rel_path: str
    size_bytes: int
    kind: str  # "csv" | "excel" | "image" | "sqlite" | "json" | "text" | "other"


class UploadResponse(BaseModel):
    files: list[FileInfo]


class FileListResponse(BaseModel):
    files: list[FileInfo]


class ChatRequest(BaseModel):
    task: str = Field(..., description="Natural-language task for the router agent.")
    # Optional explicit references; if omitted the backend passes all uploaded
    # files to the router and lets it decide which stages to run.
    file_paths: list[str] = Field(default_factory=list)
    extra_inputs: dict[str, Any] = Field(default_factory=dict)
    # Conversation history from the frontend (for context continuity)
    # Each message has: role, content, file_paths, artifact_paths
    conversation_history: list[dict[str, Any]] = Field(default_factory=list)
    # When True, the router is forced to route to stages instead of handling
    # simple tasks directly with Bash.
    deep_thinking: bool = Field(default=False)


class ChatResponse(BaseModel):
    run_id: str


class AnalysisResumeRequest(BaseModel):
    resume_token: str
    option_id: str | None = None
    option_label: str | None = None
    free_text: str | None = None


class ConversationMessageResponse(BaseModel):
    role: str
    content: str
    file_paths: list[str] = Field(default_factory=list)
    artifact_paths: list[str] = Field(default_factory=list)


class ConversationHistoryResponse(BaseModel):
    messages: list[ConversationMessageResponse]


class ArtifactInfo(BaseModel):
    rel_path: str
    size_bytes: int
    kind: str


class ArtifactListResponse(BaseModel):
    artifacts: list[ArtifactInfo]


class DataPreview(BaseModel):
    name: str
    rows: int
    column_count: int
    columns: list[dict[str, Any]]
    head: list[dict[str, Any]]
    truncated: bool = False
    rel_path: str | None = None
    kind: str = "table"
    preview_type: str = "table"  # table | workbook | json | image | sqlite | text | unsupported
    is_tabular: bool = True
    sheets: list[dict[str, Any]] = Field(default_factory=list)
    active_sheet: str | None = None
    database_tables: list[dict[str, Any]] = Field(default_factory=list)
    active_table: str | None = None
    json_structure: list[dict[str, Any]] = Field(default_factory=list)
    json_sample: Any = None
    text_sample: str | None = None
    message: str | None = None


class ArtifactPreview(BaseModel):
    artifact: ArtifactInfo
    preview: DataPreview


class ChartRecommendation(BaseModel):
    chart_type: str
    x: str | None = None
    y: str | None = None
    title: str
    reason: str


class ChartRequest(BaseModel):
    path: str
    chart_type: str
    x: str | None = None
    y: str | None = None
    sheet: str | None = None
    table: str | None = None
    title: str | None = None
    limit: int = Field(default=20, ge=1, le=100)


class ChartResponse(BaseModel):
    chart_id: str
    chart_type: str
    title: str
    image: ArtifactInfo
    spec: ArtifactInfo
