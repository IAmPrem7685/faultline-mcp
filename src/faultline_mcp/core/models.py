"""Standardized Pydantic models shared across all providers and MCP surfaces."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ServiceStatus(BaseModel):
    """Normalized container or service runtime health snapshot."""

    name: str
    status: str
    exit_code: int
    oom_killed: bool
    restart_count: int
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    service: str | None = None


class ReducedLogs(BaseModel):
    """Deduplicated, signal-dense summary of container logs capped for LLM context."""

    service: str
    total_raw_lines: int
    unique_errors: int
    extracted_files: list[str] = Field(default_factory=list)
    summary_text: str
    dropped_lines: int = 0


class ErrorSpike(BaseModel):
    """Detected anomaly spike in error rates or resource saturation."""

    service: str
    source: Literal["prometheus", "log_fallback"]
    spike_start: str
    peak_rate: float
    baseline_rate: float
    summary: str


class CommitMatch(BaseModel):
    """Ranked Git commit candidate correlated against stack traces and spike timing."""

    commit_hash: str
    author: str
    timestamp: str
    message: str
    matched_files: list[str] = Field(default_factory=list)
    relevance_score: float
    diff_snippet: str


class EnvDiffEntry(BaseModel):
    """Single redacted environment variable difference between two targets."""

    key: str
    status: Literal["missing", "added", "changed"]
    service_a_value: str
    service_b_value: str
    redacted: bool
