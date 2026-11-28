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
    max_model_calls: int = 400
    max_tool_calls: int = 250
    max_total_tokens: int = 3_000_000
    compaction_threshold: int = 160_000
    timeout_seconds: float | None = None  # None: effort ceiling (high 45 min, xhigh 60 min)
    offline: bool = False
    continue_from: str | None = None
    checkpoint_every_seconds: float = 300.0
    checkpoint_every_calls: int = 15
    size: Literal["S", "M", "L"] | None = None  # soft tool-call budget 40 / 80 / 150; None = M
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
    stop_reason: str = ""
    elapsed_seconds: float = 0.0
    error: str | None = None
    salvaged: bool = False
    readonly_changes: list[str] = Field(default_factory=list)
    resumable: bool = False
    stuck: bool = False
    extensions: int = 0
    checkpoint: str = ""
    attempt: int = 1
    continues: str | None = None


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
    parent_id: str | None = None
    label: str = ""
    model: str = ""
    effort: str = ""
    mode: str = ""
    branch: str | None = None
    phase: str = ""
    last_event: str = ""
    cancel_requested: bool = False
    tokens_total: int = 0
    cache_hit_ratio: float = 0.0
    cost_usd: float = 0.0
    session_id: str = ""
    attempt: int = 1
    continues: str | None = None
    seen_at: float | None = None
    resolved_at: float | None = None
    resolution: str | None = None


class DecisionRecord(BaseModel):
    id: int
    ts: float
    job_id: str
    repo_path: str
    task: str
    why: str
    outcome: str
    kind: Literal["success", "warning", "error", "info"] = "info"


def estimate_cost_usd(model: str, usage: UsageSummary) -> float:
    """Estimate 1P Vertex AI Gemini 4 global pricing (95% implicit cache read discount)."""
    is_hydrogen = "hydrogen" in (model or "").lower()
    in_rate = 1.50 if is_hydrogen else 3.00
    cache_rate = 0.075 if is_hydrogen else 0.15
    out_rate = 7.50 if is_hydrogen else 15.00
    uncached = max(0, usage.prompt_tokens - usage.cached_tokens)
    out_tokens = usage.output_tokens + usage.thought_tokens
    usd = (uncached * in_rate + usage.cached_tokens * cache_rate + out_tokens * out_rate) / 1_000_000
    return round(usd, 4)
