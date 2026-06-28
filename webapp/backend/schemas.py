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
