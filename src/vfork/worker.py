"""Gemini 4 Neon/Hydrogen worker execution with Oracle Isolation and prefix-cache discipline."""

from __future__ import annotations

import asyncio
import functools
import importlib.resources
import os
import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from google.antigravity import (
    Agent,
    BuiltinTools,
    CapabilitiesConfig,
    GeminiModelOptions,
    LocalAgentConfig,
    ModelTarget,
    ModelType,
    ThinkingLevel,
    UsageMetadata,
    VertexEndpoint,
)
from google.antigravity.hooks import policy, pre_tool_call_decide
from google.antigravity.types import (
    BudgetConfig,
    HookResult,
    ModelAPIRetryConfig,
    RetryConfig,
    RunCommandConfig,
    ToolCall,
    ToolOutputTruncationConfig,
)
from pydantic import BaseModel, Field

from vfork.models import EffortLevel, UsageSummary, Verdict, WorkerReport, WorkerSpec
from vfork.store import JobStore
from vfork.worktree import (
    commit_all,
    create_worktree,
    detect_oracle_tampering,
    get_diff_stat,
    snapshot_readonly_hashes,
)

EFFORT_TO_THINKING: dict[EffortLevel, ThinkingLevel] = {
    "minimal": ThinkingLevel.MINIMAL,
    "low": ThinkingLevel.LOW,
    "medium": ThinkingLevel.MEDIUM,
    "high": ThinkingLevel.HIGH,
    "xhigh": ThinkingLevel.EXTRA_HIGH,
}

_ALWAYS_DISABLED_TOOLS = [
    BuiltinTools.ASK_QUESTION,
    BuiltinTools.INVOKE_SUBAGENT,
    BuiltinTools.RUN_WORKFLOW,
    BuiltinTools.SCHEDULE,
    BuiltinTools.GENERATE_IMAGE,
]

_WRITE_TOOLS = {"create_file", "edit_file", "write_file", "delete_file"}
_PATH_ARG_KEYS = {
    "path",
    "file_path",
    "target_file",
    "target_path",
    "filename",
    "file",
    "absolute_path",
    "destination",
}

_SECTION_RE = re.compile(
    r"(?im)^(?:#{1,3}\s*|\*\*)?(VERDICT|SUMMARY|EVIDENCE|DECISIONS\s*&\s*TRADEOFFS|DIFF\s*/\s*ARTIFACTS)(?:\*\*)?\s*:?\s*(.*)$"
)


class BackendOutput(BaseModel):
    text: str
    usage: UsageSummary = Field(default_factory=UsageSummary)
    stop_reason: str = ""
    transcript: str = ""


class WorkerBackend(Protocol):
    async def run(
        self,
        *,
        spec: WorkerSpec,
        workspace_dir: str,
        system_prompt: str,
        user_prompt: str,
        readonly_paths: Sequence[str],
        project: str | None,
        location: str,
    ) -> BackendOutput: ...


@functools.lru_cache(maxsize=1)
def load_worker_base_prompt() -> str:
    repo_candidate = Path(__file__).resolve().parents[2] / "prompts" / "worker_base.md"
    if repo_candidate.is_file():
        return repo_candidate.read_text(encoding="utf-8")
    pkg_candidate = importlib.resources.files("vfork").joinpath("_prompts/worker_base.md")
    return pkg_candidate.read_text(encoding="utf-8")


def _extract_usage(meta: UsageMetadata | None) -> UsageSummary:
    if meta is None:
        return UsageSummary()
    prompt = int(meta.prompt_token_count or 0)
    cached = int(meta.cached_content_token_count or 0)
    output = int(meta.candidates_token_count or 0)
    thought = int(meta.thoughts_token_count or 0)
    total = int(meta.total_token_count or (prompt + output + thought))
    ratio = round(cached / prompt, 4) if prompt > 0 else 0.0
    return UsageSummary(
        prompt_tokens=prompt,
        cached_tokens=cached,
        output_tokens=output,
        thought_tokens=thought,
        total_tokens=total,
        cache_hit_ratio=ratio,
    )


def build_readonly_guard_hook(workspace_dir: str, readonly_paths: Sequence[str]) -> Any:
    root = Path(workspace_dir).resolve()
    protected = [
        (Path(p) if Path(p).is_absolute() else root / p).resolve()
        for p in readonly_paths
        if p and p.strip()
    ]

    def _is_protected(candidate: str) -> bool:
        raw = Path(candidate)
        resolved = (raw if raw.is_absolute() else root / raw).resolve()
        return any(resolved == target or resolved.is_relative_to(target) for target in protected)

    @pre_tool_call_decide
    def guard_readonly_paths(tool_call: ToolCall) -> HookResult:
        name = (
            tool_call.name.value
            if isinstance(tool_call.name, BuiltinTools)
            else str(tool_call.name)
        )
        if name not in _WRITE_TOOLS:
            return HookResult(allow=True)

        candidates: list[str] = []
        if tool_call.canonical_path:
            candidates.append(tool_call.canonical_path)
        for key, val in (tool_call.args or {}).items():
            if key.lower() in _PATH_ARG_KEYS and isinstance(val, str) and val.strip():
                candidates.append(val)

        for candidate in candidates:
            if _is_protected(candidate):
                return HookResult(
                    allow=False,
                    message=f"Blocked by Oracle Isolation: {candidate!r} is inside readonly_paths.",
                )
        return HookResult(allow=True)

    return guard_readonly_paths


class AntigravityWorkerBackend:
    """Default worker backend powered by google.antigravity LocalAgentConfig + VertexEndpoint."""

    @staticmethod
    def build_config(
        *,
        spec: WorkerSpec,
        workspace_dir: str,
        system_prompt: str,
        readonly_paths: Sequence[str],
        project: str | None,
        location: str,
    ) -> LocalAgentConfig:
        resolved_project = (
            project
            or os.environ.get("GOOGLE_CLOUD_PROJECT")
            or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT")
            or os.environ.get("GCLOUD_PROJECT")
        )
        resolved_location = location or os.environ.get("GOOGLE_CLOUD_LOCATION") or "global"

        model_target = ModelTarget(
            name=spec.model,
            types=[ModelType.TEXT],
            endpoint=VertexEndpoint(
                project=resolved_project,
                location=resolved_location,
                options=GeminiModelOptions(thinking_level=EFFORT_TO_THINKING[spec.effort]),
            ),
        )

        disabled_tools = list(_ALWAYS_DISABLED_TOOLS)
        if spec.mode == "readonly":
            disabled_tools.extend([BuiltinTools.CREATE_FILE, BuiltinTools.EDIT_FILE])

        capabilities = CapabilitiesConfig(
            enable_subagents=False,
            disabled_tools=disabled_tools,
            tool_output_truncation_config=ToolOutputTruncationConfig(max_tokens=8000),
            run_command_config=RunCommandConfig(
                enable_daemons=False,
                timeout_seconds=min(120.0, max(1.0, float(spec.timeout_seconds))),
                enable_sandbox=spec.sandbox,
            ),
        )
        budget = BudgetConfig(
            max_model_calls=spec.max_model_calls,
            max_tool_calls=spec.max_tool_calls,
            max_total_tokens=spec.max_total_tokens,
        )
        retry_config = RetryConfig(
            api_retry=ModelAPIRetryConfig(
                max_retries=6,
                initial_sleep_duration_ms=1000,
                exponential_multiplier=2.0,
                jitter_range=0.25,
            )
        )
        hooks = (
            [build_readonly_guard_hook(workspace_dir, readonly_paths)]
            if spec.mode == "worktree" and readonly_paths
            else []
        )
        env: dict[str, str] = {
            "GOOGLE_GENAI_USE_VERTEXAI": "true",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if resolved_project:
            env["GOOGLE_CLOUD_QUOTA_PROJECT"] = resolved_project
            env["GOOGLE_CLOUD_PROJECT"] = resolved_project
            env["GOOGLE_CLOUD_LOCATION"] = resolved_location

        return LocalAgentConfig(
            system_instructions=system_prompt,
            workspaces=[workspace_dir],
            model=model_target,
            vertex=True,
            project=resolved_project,
            location=resolved_location,
            capabilities=capabilities,
            policies=[policy.allow_all(), *policy.workspace_only([workspace_dir])],
            hooks=hooks,
            budget_config=budget,
            retry_config=retry_config,
            env=env,
        )

    async def run(
        self,
        *,
        spec: WorkerSpec,
        workspace_dir: str,
        system_prompt: str,
        user_prompt: str,
        readonly_paths: Sequence[str],
        project: str | None,
        location: str,
    ) -> BackendOutput:
        config = self.build_config(
            spec=spec,
            workspace_dir=workspace_dir,
            system_prompt=system_prompt,
            readonly_paths=readonly_paths,
            project=project,
            location=location,
        )

        async with Agent(config) as agent:
            response = await agent.chat(user_prompt)
            try:
                chunks = await asyncio.wait_for(response.resolve(), timeout=spec.timeout_seconds)
            except asyncio.TimeoutError:
                await response.cancel()
                raise
            text = await response.text()
            usage = _extract_usage(response.usage_metadata)
            stop_reason = (
                response.stop_reason.value
                if hasattr(response.stop_reason, "value")
                else str(response.stop_reason)
            )
            transcript = "\n".join(repr(c) for c in chunks)
            return BackendOutput(
                text=text,
                usage=usage,
                stop_reason=stop_reason,
                transcript=transcript,
            )


def _parse_bullets(block: str) -> list[str]:
    items: list[str] = []
    for line in block.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        cleaned = re.sub(r"^[-*•]\s+|\d+\.\s+", "", stripped)
        if cleaned:
            items.append(cleaned)
    return items


def parse_worker_output(text: str) -> tuple[Verdict, str, list[str], list[str]]:
    sections: dict[str, list[str]] = {}
    current_key: str | None = None
    for line in text.splitlines():
        m = _SECTION_RE.match(line.strip())
        if m:
            raw_key = re.sub(r"\s+", " ", m.group(1).upper())
            current_key = raw_key
            sections.setdefault(current_key, [])
            inline = m.group(2).strip().strip("*").strip()
            if inline:
                sections[current_key].append(inline)
        elif current_key is not None:
            sections[current_key].append(line)

    verdict_raw = " ".join(sections.get("VERDICT", [])).upper()
    verdict: Verdict = "ISSUES"
    for candidate in ("PASS", "ISSUES", "BLOCKED"):
        if re.search(rf"\b{candidate}\b", verdict_raw):
            verdict = candidate  # type: ignore[assignment]
            break

    summary = "\n".join(sections.get("SUMMARY", [])).strip()
    if not summary:
        summary = text.strip()[:600] or "Worker returned empty output."
    evidence = _parse_bullets("\n".join(sections.get("EVIDENCE", [])))
    decisions = _parse_bullets("\n".join(sections.get("DECISIONS & TRADEOFFS", [])))
    return verdict, summary, evidence, decisions


def _build_user_prompt(
    spec: WorkerSpec,
    workspace_dir: str,
    artifact_dir: Path | None,
) -> str:
    parts = [
        f"Mode: {spec.mode}",
        f"Workspace: {workspace_dir}",
    ]
    if spec.label:
        parts.append(f"Label: {spec.label}")
    if spec.readonly_paths:
        parts.append("Readonly paths (DO NOT MODIFY): " + ", ".join(spec.readonly_paths))
    if spec.verify_cmd:
        parts.append(f"Verification command: `{spec.verify_cmd}`")
    if artifact_dir is not None:
        parts.append(f"Artifact directory (optional verbose trace): {artifact_dir}")
    parts.append("\n## Task Brief\n" + spec.brief.strip())
    return "\n".join(parts)


async def run_verify_cmd(
    cwd: str,
    verify_cmd: str,
    timeout_seconds: float = 180.0,
) -> tuple[int, str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = await asyncio.create_subprocess_shell(
        verify_cmd,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, f"Command timed out after {timeout_seconds}s: {verify_cmd}"
    output = stdout.decode("utf-8", errors="replace") if stdout else ""
    return (proc.returncode if proc.returncode is not None else -1), output


async def run_worker_task(
    spec: WorkerSpec,
    *,
    job_id: str | None = None,
    branch_name: str | None = None,
    worktree_root: str | None = None,
    store: JobStore | None = None,
    project: str | None = None,
    location: str = "global",
    backend: WorkerBackend | None = None,
) -> WorkerReport:
    t0 = time.monotonic()
    jid = job_id or f"wk-{uuid.uuid4().hex[:10]}"
    artifact_dir = store.artifact_dir(jid) if store is not None else None
    active_backend = backend or AntigravityWorkerBackend()
    system_prompt = load_worker_base_prompt()

    wt_branch: str | None = None
    wt_path: str | None = None
    base_commit = spec.base_ref
    baseline_hashes: dict[str, str] = {}

    if spec.mode == "worktree":
        branch = branch_name or f"vfork/{jid}"
        wt = create_worktree(
            spec.repo_path,
            branch,
            base_ref=spec.base_ref,
            worktree_root=worktree_root,
        )
        wt_branch = wt.branch
        wt_path = wt.path
        base_commit = wt.base_commit
        workspace_dir = wt.path
        baseline_hashes = snapshot_readonly_hashes(workspace_dir, spec.readonly_paths)
    else:
        workspace_dir = str(Path(spec.repo_path).resolve())

    user_prompt = _build_user_prompt(spec, workspace_dir, artifact_dir)

    verdict: Verdict = "BLOCKED"
    summary = ""
    evidence: list[str] = []
    decisions: list[str] = []
    usage = UsageSummary()
    error: str | None = None
    raw_text = ""
    transcript = ""
    stop_reason = ""

    try:
        out = await active_backend.run(
            spec=spec,
            workspace_dir=workspace_dir,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            readonly_paths=spec.readonly_paths,
            project=project,
            location=location,
        )
        raw_text = out.text
        transcript = out.transcript
        stop_reason = out.stop_reason
        usage = out.usage
        verdict, summary, evidence, decisions = parse_worker_output(raw_text)
    except asyncio.TimeoutError:
        error = f"Worker timed out after {spec.timeout_seconds}s"
        verdict = "BLOCKED"
        summary = error
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        verdict = "BLOCKED"
        summary = error

    oracle_tampered: list[str] = []
    diff_stat = ""
    verify_exit_code: int | None = None
    verify_output = ""

    if spec.mode == "worktree" and wt_path is not None:
        oracle_tampered = detect_oracle_tampering(wt_path, baseline_hashes, spec.readonly_paths)
        if oracle_tampered:
            verdict = "BLOCKED"
            tamper_msg = f"Oracle Isolation violated; tampered readonly_paths: {', '.join(oracle_tampered)}"
            error = f"{error}; {tamper_msg}" if error else tamper_msg
            summary = f"{tamper_msg}. {summary}".strip()
        else:
            # Commit worker edits before verify_cmd so verification artifacts (.pyc, caches) never pollute commits.
            # Never commit when Oracle Isolation was violated, so tampered diffs cannot be cherry-picked.
            commit_all(wt_path, f"vfork: {spec.label or jid}")
        diff_stat = get_diff_stat(wt_path, base_commit)

    if spec.verify_cmd and not oracle_tampered and error is None:
        verify_exit_code, verify_output = await run_verify_cmd(
            workspace_dir,
            spec.verify_cmd,
            timeout_seconds=min(spec.timeout_seconds, 180.0),
        )
        if verify_exit_code != 0 and verdict == "PASS":
            verdict = "ISSUES"

    log_path = ""
    if store is not None:
        log_body = "\n".join(
            [
                f"job_id: {jid}",
                f"label: {spec.label}",
                f"mode: {spec.mode}",
                f"model: {spec.model} (effort={spec.effort})",
                f"workspace: {workspace_dir}",
                f"worktree_branch: {wt_branch}",
                f"verdict: {verdict}",
                f"stop_reason: {stop_reason}",
                f"oracle_tampered: {oracle_tampered}",
                f"verify_exit_code: {verify_exit_code}",
                f"error: {error}",
                "\n=== WORKER RESPONSE ===\n",
                raw_text,
                "\n=== VERIFY OUTPUT ===\n",
                verify_output,
                "\n=== TRANSCRIPT ===\n",
                transcript,
            ]
        )
        log_path = str(store.write_artifact(jid, "worker.log", log_body))

    return WorkerReport(
        job_id=jid,
        label=spec.label,
        verdict=verdict,
        summary=summary,
        evidence=evidence,
        decisions=decisions,
        diff_stat=diff_stat,
        worktree_branch=wt_branch,
        worktree_path=wt_path,
        verify_exit_code=verify_exit_code,
        verify_output_tail=verify_output[-4000:] if verify_output else "",
        oracle_tampered=oracle_tampered,
        log_path=log_path,
        usage=usage,
        elapsed_seconds=round(time.monotonic() - t0, 3),
        error=error,
    )
