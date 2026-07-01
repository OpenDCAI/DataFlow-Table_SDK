"""Pydantic request/response models for the web UI API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SessionInfo(BaseModel):
    session_id: str
    work_dir: str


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


class ChatResponse(BaseModel):
    run_id: str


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
    title: str | None = None
    limit: int = Field(default=20, ge=1, le=100)


class ChartResponse(BaseModel):
    chart_id: str
    chart_type: str
    title: str
    image: ArtifactInfo
    spec: ArtifactInfo
