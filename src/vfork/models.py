"""Pydantic v2 data contracts for vfork."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

WorkerMode = Literal["readonly", "worktree"]
Verdict = Literal["PASS", "ISSUES", "BLOCKED"]
EffortLevel = Literal["minimal", "low", "medium", "high", "xhigh"]


class WorkerSpec(BaseModel):
    brief: str
    repo_path: str
    mode: WorkerMode = "readonly"
    model: str = "gemini-4-neon"
    effort: EffortLevel = "high"
    verify_cmd: str | None = None
    readonly_paths: list[str] = Field(default_factory=list)
    base_ref: str = "HEAD"
    max_model_calls: int = 40
    max_tool_calls: int = 80
    max_total_tokens: int = 400_000
    timeout_seconds: float = 600.0
    sandbox: bool = False
    label: str = ""


class UsageSummary(BaseModel):
    prompt_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    total_tokens: int = 0
    cache_hit_ratio: float = 0.0


class WorkerReport(BaseModel):
    job_id: str
    label: str = ""
    verdict: Verdict
    summary: str
    evidence: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    diff_stat: str = ""
    worktree_branch: str | None = None
    worktree_path: str | None = None
    verify_exit_code: int | None = None
    verify_output_tail: str = ""
    oracle_tampered: list[str] = Field(default_factory=list)
    log_path: str = ""
    usage: UsageSummary = Field(default_factory=UsageSummary)
    elapsed_seconds: float = 0.0
    error: str | None = None


class BatchResult(BaseModel):
    job_id: str
    total: int
    passed: int
    issues: int
    blocked: int
    total_tokens: int = 0
    cached_tokens: int = 0
    avg_cache_hit_ratio: float = 0.0
    reports: list[WorkerReport]


class JobRecord(BaseModel):
    job_id: str
    kind: Literal["worker", "batch"]
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    created_at: float
    updated_at: float
    repo_path: str
    summary: str = ""
    result_json: str | None = None
    worktree_branches: list[str] = Field(default_factory=list)
    error: str | None = None
