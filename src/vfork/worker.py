"""Gemini 4 Neon/Hydrogen worker execution with Oracle Isolation and prefix-cache discipline."""

from __future__ import annotations

import asyncio
import functools
import json
import importlib.resources
import os
import re
import subprocess
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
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
from google.antigravity.hooks import on_compaction, policy, post_tool_call, pre_tool_call_decide
from google.antigravity.types import (
    BudgetConfig,
    CompactionConfig,
    HookResult,
    ModelAPIRetryConfig,
    RetryConfig,
    RunCommandConfig,
    ToolCall,
    ToolOutputTruncationConfig,
)
from pydantic import BaseModel, Field

from vfork.models import EffortLevel, UsageSummary, Verdict, WorkerReport, WorkerSpec, estimate_cost_usd
from vfork.store import JobStore, vfork_home
from vfork.worktree import (
    status_snapshot,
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


def resolve_thinking_level(model: str, effort: EffortLevel) -> ThinkingLevel:
    """Clamp effort to Vertex AI Gemini 4 model-supported thinking levels to prevent HTTP 400."""
    m = (model or "").lower()
    if "gemini-4-" in m:
        if effort == "minimal":
            return ThinkingLevel.LOW
        if ("argon" in m or "carbon" in m) and effort == "xhigh":
            return ThinkingLevel.HIGH
    return EFFORT_TO_THINKING[effort]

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


def _describe_tool_call(tool_call: ToolCall, workspace_dir: str) -> str:
    name = (
        tool_call.name.value
        if isinstance(tool_call.name, BuiltinTools)
        else str(tool_call.name)
    )
    args = tool_call.args or {}
    root = Path(workspace_dir).resolve()

    def _short_path(raw: str) -> str:
        try:
            p = Path(raw).resolve()
            if p.is_relative_to(root):
                return p.relative_to(root).as_posix()
        except Exception:  # noqa: BLE001
            pass
        return Path(raw).name or raw

    if name == "run_command":
        cmd = str(args.get("command") or args.get("CommandLine") or args.get("cmd") or "").strip()
        short_cmd = cmd.splitlines()[0][:64] if cmd else "shell command"
        return f"Running {short_cmd}"
    if name in _WRITE_TOOLS:
        target = tool_call.canonical_path or next(
            (str(v) for k, v in args.items() if k.lower() in _PATH_ARG_KEYS and isinstance(v, str) and v.strip()),
            "",
        )
        return f"Editing {_short_path(target)}" if target else f"Running {name}"
    if name in {"view_file", "read_file"}:
        target = tool_call.canonical_path or next(
            (str(v) for k, v in args.items() if k.lower() in _PATH_ARG_KEYS and isinstance(v, str) and v.strip()),
            "",
        )
        return f"Reading {_short_path(target)}" if target else "Reading file"
    if name in {"search_directory", "find_file", "list_directory"}:
        q = str(args.get("query") or args.get("pattern") or args.get("path") or "").strip()[:48]
        return f"Searching {q}" if q else "Searching workspace"
    return f"Tool {name}"


WRAP_UP_MESSAGE = (
    "Stop: this worker has reached its {why}. Do not call any more tools. Write your final report now, with the "
    "five required headings, from what you have found so far; verify each plan item you claim and list what is "
    "unfinished under DECISIONS & TRADEOFFS."
)
CHECKPOINT_TOOL = "record_progress"
CHECKPOINT_MESSAGE = (
    "Checkpoint due (this is not a stop; carry on right after it): call record_progress(done, findings, next_steps, "
    "plan) with your plan "
    "checklist ([ ] todo, [x] done, [!] failed, [~] partial), what is finished (with evidence), what you have learned "
    "that matters for the report, and what remains. If this run stops early, the next attempt continues from it."
)
# Soft tool-call budget by task size, from finished vfork workers on 11-28 (successful high runs used 25-81 tool
# calls, xhigh 41-67): S for a focused check, M for a typical task, L for a broad audit. A worker whose checkpoint
# keeps moving gets up to MAX_EXTENSIONS extensions of half its initial budget, never beyond max_tool_calls.
SIZE_BUDGET = {"S": 40, "M": 80, "L": 150}
MAX_EXTENSIONS = 2
# Hard time ceiling when the caller gives none. A backstop against hung runs, not a measure of the work: stuck runs
# are caught by the progress checks, so the ceiling stays generous (Temporal: start-to-close >= longest legit run).
EFFORT_CEILING_S = {"minimal": 1200.0, "low": 1200.0, "medium": 1800.0, "high": 2700.0, "xhigh": 3600.0}
_FAILED_RE = re.compile(r"timed out|timeout|exit code:?\s*[1-9]|exited with code [1-9]|non-zero exit", re.I)


def wrap_up_margin(timeout_seconds: float) -> float:
    """Time kept back for the final report: 15% of the limit (at least 90 s), never more than 30% of it."""
    return min(max(90.0, 0.15 * timeout_seconds), 0.3 * timeout_seconds)


def time_ceiling(spec: WorkerSpec) -> float:
    return float(spec.timeout_seconds) if spec.timeout_seconds else EFFORT_CEILING_S.get(spec.effort, 2700.0)


def _progress_mark(plan: str, done: str) -> tuple[str, int]:
    return re.sub(r"\s+", " ", done).strip().lower(), len(re.findall(r"\[x\]", plan, re.I))


class RunControl:
    """Budget and progress control of one worker run, applied before and after each tool call.

    - Soft tool-call budget sized by task (S/M/L), extended while the checkpoint shows progress (dynamic turn
      control); a generous hard ceiling on time and calls is only a backstop.
    - Progress checkpoint (record_progress) required every `every_calls` calls or `every_seconds`; each one returns
      the budget status, so the worker knows what it has left (budget awareness). Budget news only ever arrives as a
      tool result: a refused call reads as "stop" to the model, so nothing but the checkpoint request, a flagged
      failing command and the final wrap-up refuses a call.
    - Stagnation: a checkpoint without new progress asks the worker to change approach; a second one in a row, or a
      run past its budget without progress, ends the run with a report. A command that fails or times out twice is
      flagged so the worker stops retrying it.
    - Reasoning effort is never changed: only the number of steps is governed.
    """

    def __init__(self, *, soft_budget: int, hard_cap: int, total_seconds: float, every_seconds: float,
                 every_calls: int, checkpoint_path: Path | None = None, clock: Any = time.time,
                 log: Any = None) -> None:
        self.clock, self.log = clock, log or (lambda text, kind: None)
        self.start = clock()
        self.total_seconds = total_seconds
        self.deadline = self.start + total_seconds - wrap_up_margin(total_seconds)
        self.hard = hard_cap
        self.reserve = max(2, hard_cap // 20)
        self.initial = self.soft = max(1, min(soft_budget, hard_cap - self.reserve))
        self.every_seconds, self.every_calls = every_seconds, every_calls
        self.path = checkpoint_path
        self.calls = self.calls_since_cp = self.saves = self.strikes = self.extensions = 0
        self.last_cp_at = self.start
        self.marks: list[tuple[str, int]] = []
        self.mark_at_extension: tuple[str, int] | None = None
        self.stuck = False
        self.wrapped = ""
        self.failures: dict[str, int] = {}
        self.call_cmds: dict[str, str] = {}
        self.warned: set[str] = set()
        self.pending: str | None = None

    def status(self) -> str:
        used = (self.clock() - self.start) / 60
        return (f"Budget: {self.calls} of {self.soft} tool calls used; the budget grows automatically while your "
                f"checkpoints show progress (hard cap {self.hard}); {used:.0f} of {self.total_seconds / 60:.0f} minutes.")

    # -- checkpoint tool ------------------------------------------------------------------------------------
    def record(self, done: str, findings: str, next_steps: str, plan: str = "") -> str:
        text = (f"## Plan\n{plan.strip()}\n\n## Done\n{done.strip()}\n\n## Findings\n{findings.strip()}\n\n"
                f"## Next\n{next_steps.strip()}\n")
        if self.path is not None:
            self.path.write_text(text, encoding="utf-8")
        mark = _progress_mark(plan, done)
        progressed = not self.marks or mark != self.marks[-1]
        self.marks.append(mark)
        self.saves += 1
        self.last_cp_at, self.calls_since_cp = self.clock(), 0
        reply = ["Checkpoint saved. Keep working.", self.status()]
        if not plan.strip():
            reply.append("Include your plan checklist ([ ] todo, [x] done, [!] failed, [~] partial) next time.")
        if progressed:
            self.strikes = 0
        else:
            self.strikes += 1
            if self.strikes == 1:
                self.log("No new progress since the previous checkpoint; asked the worker to change approach", "warning")
                reply.append("No new progress since your previous checkpoint: change approach (another hypothesis, file "
                             "or tool) instead of repeating it; if you are blocked, write your final report.")
            else:
                self.stuck = True
                self.log("Stuck: no new progress in two checkpoints in a row", "warning")
        return " ".join(reply)

    def tool(self) -> Any:
        def record_progress(done: str, findings: str, next_steps: str, plan: str = "") -> str:
            """Save your progress checkpoint; returns your remaining budget.

            done: what is finished, with file:line or command evidence.
            findings: what you have learned so far that matters for the final report.
            next_steps: what remains, in order.
            plan: your plan as a checklist, one item per line: [ ] todo, [x] done, [!] failed, [~] partial.
            """
            return self.record(done, findings, next_steps, plan)

        return record_progress

    # -- decisions ------------------------------------------------------------------------------------------
    def _progressed_since_extension(self) -> bool:
        return bool(self.marks) and self.marks[-1] != self.mark_at_extension

    def _wrap(self, why: str) -> HookResult:
        if not self.wrapped:
            self.wrapped = why
            self.log(f"Wrapping up ({why}); asked the worker to write its report", "warning")
        return HookResult(allow=False, message=WRAP_UP_MESSAGE.format(why=why))

    def decide(self, name: str, command: str = "", call_id: str | None = None) -> HookResult:
        if name == CHECKPOINT_TOOL:
            return HookResult(allow=True)
        self.calls += 1
        self.calls_since_cp += 1
        if self.stuck:
            return self._wrap("no new progress in two checkpoints")
        if self.clock() >= self.deadline:
            return self._wrap("time limit")
        if self.calls > self.hard - self.reserve:
            return self._wrap("hard tool-call cap")
        if self.calls > self.soft:
            if self.extensions < MAX_EXTENSIONS and self._progressed_since_extension():
                add = max(10, self.initial // 2)
                new = min(self.soft + add, self.hard - self.reserve)
                if new > self.soft:
                    self.soft, self.extensions = new, self.extensions + 1
                    self.mark_at_extension = self.marks[-1]
                    self.log(f"Budget extended to {self.soft} tool calls (extension {self.extensions}): checkpoint shows progress", "info")
                    return HookResult(allow=True)  # silent: the next checkpoint reply carries the new budget
            return self._wrap("tool-call budget without new progress since the last extension"
                              if self.extensions else "tool-call budget without recorded progress")
        if command and call_id:
            self.call_cmds[call_id] = command
        if self.pending:
            message, self.pending = self.pending, None
            return HookResult(allow=False, message=message)
        if self.calls_since_cp > self.every_calls or self.clock() - self.last_cp_at >= self.every_seconds:
            self.log("Checkpoint due; asked the worker to record progress", "info")
            return HookResult(allow=False, message=f"{CHECKPOINT_MESSAGE} {self.status()}")
        return HookResult(allow=True)

    def observe(self, result: Any) -> None:
        cmd = self.call_cmds.pop(getattr(result, "id", None) or "", None)
        if not cmd:
            return
        output = str(getattr(result, "result", "") or "")[:3000]
        if not (getattr(result, "error", None) or _FAILED_RE.search(output)):
            return
        key = re.sub(r"\s+", " ", cmd).strip()[:300]
        self.failures[key] = self.failures.get(key, 0) + 1
        if self.failures[key] >= 2 and key not in self.warned:
            self.warned.add(key)
            self.log(f"Repeated failing command: {key[:80]}", "warning")
            self.pending = (f"The command `{key[:160]}` has failed or timed out {self.failures[key]} times. Do not run "
                            "it again: shell commands are capped at 120 s, so long jobs belong outside this worker. "
                            "Change approach, or say in your report what it needs.")

    def hooks(self) -> list[Any]:
        @pre_tool_call_decide
        def control_pre(tool_call: ToolCall) -> HookResult:
            name = tool_call.name.value if isinstance(tool_call.name, BuiltinTools) else str(tool_call.name)
            args = tool_call.args or {}
            command = str(args.get("command") or args.get("CommandLine") or args.get("cmd") or "") if name == "run_command" else ""
            return self.decide(name, command, tool_call.id)

        @post_tool_call
        def control_post(result: Any) -> None:
            try:
                self.observe(result)
            except Exception:  # noqa: BLE001 - observation must never break the run
                pass

        return [control_pre, control_post]


def build_telemetry_hooks(store: JobStore, job_id: str, workspace_dir: str) -> list[Any]:
    @pre_tool_call_decide
    def log_tool_start(tool_call: ToolCall) -> HookResult:
        try:
            store.append_event(job_id, _describe_tool_call(tool_call, workspace_dir), kind="tool")
        except Exception:  # noqa: BLE001
            pass
        return HookResult(allow=True)

    @on_compaction
    def log_compaction(_data: Any = None) -> None:
        try:
            store.append_event(job_id, "Compacted conversation context", kind="info")
        except Exception:  # noqa: BLE001
            pass

    return [log_tool_start, log_compaction]


class WorkerTimedOut(asyncio.TimeoutError):
    """Hard time limit hit; carries the partial work log so the run can still be reported and continued."""

    def __init__(self, message: str, *, transcript: str = "", usage: UsageSummary | None = None) -> None:
        super().__init__(message)
        self.transcript = transcript
        self.usage = usage or UsageSummary()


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
        store: JobStore | None = None,
        job_id: str | None = None,
        allow_tools: bool = True,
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
                options=GeminiModelOptions(
                    thinking_level=resolve_thinking_level(spec.model, spec.effort),
                ),
            ),
        )

        disabled_tools = list(_ALWAYS_DISABLED_TOOLS)
        if not allow_tools:
            disabled_tools = list(BuiltinTools)
        elif spec.mode == "readonly":
            disabled_tools.extend([BuiltinTools.CREATE_FILE, BuiltinTools.EDIT_FILE])
        if spec.offline:
            for web_tool_name in ("SEARCH_WEB", "READ_URL_CONTENT"):
                web_tool = getattr(BuiltinTools, web_tool_name, None)
                if web_tool is not None and web_tool not in disabled_tools:
                    disabled_tools.append(web_tool)

        capabilities = CapabilitiesConfig(
            enable_subagents=False,
            disabled_tools=disabled_tools,
            tool_output_truncation_config=ToolOutputTruncationConfig(max_tokens=8000),
            run_command_config=RunCommandConfig(
                enable_daemons=False,
                timeout_seconds=min(120.0, max(1.0, time_ceiling(spec))),
                enable_sandbox=spec.sandbox,
            ),
        )
        # The tool-call budget (size + extensions, hard cap max_tool_calls) is what paces a worker and asks it to
        # report; the model-call cap must never cut in first (11-28: a size-L worker made 196 tool calls in 120 model
        # calls and was hard-stopped). Keep it above the tool cap.
        model_calls = max(spec.max_model_calls, spec.max_tool_calls + 50) if allow_tools else spec.max_model_calls
        budget = BudgetConfig(
            max_model_calls=model_calls,
            max_tool_calls=spec.max_tool_calls,
            max_total_tokens=spec.max_total_tokens,
        )
        compaction = (
            CompactionConfig(token_threshold=spec.compaction_threshold)
            if spec.compaction_threshold and spec.compaction_threshold > 0
            else None
        )
        retry_config = RetryConfig(
            api_retry=ModelAPIRetryConfig(
                max_retries=6,
                initial_sleep_duration_ms=1000,
                exponential_multiplier=2.0,
                jitter_range=0.25,
            )
        )
        hooks: list[Any] = []
        tools: list[Any] = []
        if spec.mode == "worktree" and readonly_paths:
            hooks.append(build_readonly_guard_hook(workspace_dir, readonly_paths))
        if allow_tools:
            def _log(text: str, kind: str) -> None:
                if store is not None and job_id:
                    try:
                        store.append_event(job_id, text, kind=kind)
                    except Exception:  # noqa: BLE001
                        pass

            control = RunControl(
                soft_budget=SIZE_BUDGET[spec.size or "M"],
                hard_cap=spec.max_tool_calls,
                total_seconds=time_ceiling(spec),
                every_seconds=spec.checkpoint_every_seconds,
                every_calls=spec.checkpoint_every_calls,
                checkpoint_path=store.artifact_dir(job_id) / "progress.md" if (store is not None and job_id) else None,
                log=_log,
            )
            tools.append(control.tool())
            hooks.extend(control.hooks())
        if store is not None and job_id:
            hooks.extend(build_telemetry_hooks(store, job_id, workspace_dir))

        worker_tmpdir = (
            store.artifact_dir(job_id) / "tmp"
            if (store is not None and job_id)
            else vfork_home() / "tmp" / (job_id or "default")
        )
        worker_tmpdir.mkdir(parents=True, exist_ok=True)
        env: dict[str, str] = {
            "GOOGLE_GENAI_USE_VERTEXAI": "true",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "TMPDIR": str(worker_tmpdir),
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
            tools=tools,
            budget_config=budget,
            compaction_config=compaction,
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
        store: JobStore | None = None,
        job_id: str | None = None,
        allow_tools: bool = True,
    ) -> BackendOutput:
        config = self.build_config(
            spec=spec,
            workspace_dir=workspace_dir,
            system_prompt=system_prompt,
            readonly_paths=readonly_paths,
            project=project,
            location=location,
            store=store,
            job_id=job_id,
            allow_tools=allow_tools,
        )

        async with Agent(config) as agent:
            response = await agent.chat(user_prompt)
            resolve_task = asyncio.create_task(response.resolve())
            cancel_watcher: asyncio.Task[None] | None = None
            if store is not None and job_id:
                async def _watch_cancel() -> None:
                    while not resolve_task.done():
                        if store.is_cancel_requested(job_id):
                            await response.cancel()
                            resolve_task.cancel()
                            return
                        await asyncio.sleep(0.5)

                cancel_watcher = asyncio.create_task(_watch_cancel())
            try:
                chunks = await asyncio.wait_for(resolve_task, timeout=time_ceiling(spec))
            except asyncio.TimeoutError:
                # Keep what streamed in before the cut (thoughts, tool calls, tool results) for the salvage report.
                partial = list(getattr(response, "_buffered_chunks", None) or [])
                await response.cancel()
                raise WorkerTimedOut(
                    f"Worker timed out after {time_ceiling(spec):.0f}s",
                    transcript="\n".join(repr(c) for c in partial),
                    usage=_extract_usage(response.usage_metadata),
                ) from None
            except asyncio.CancelledError:
                await response.cancel()
                raise
            finally:
                if cancel_watcher is not None and not cancel_watcher.done():
                    cancel_watcher.cancel()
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
    # Keep task brief / shared headers FIRST so parallel workers share an identical
    # prefix for Vertex AI implicit caching; put per-worker dynamic paths at the end.
    parts = ["## Task Brief\n" + spec.brief.strip(), "\n## Worker Environment"]
    parts.append(f"Mode: {spec.mode}")
    parts.append(f"Workspace: {workspace_dir}")
    if spec.label:
        parts.append(f"Label: {spec.label}")
    if spec.readonly_paths:
        parts.append("Readonly paths (DO NOT MODIFY): " + ", ".join(spec.readonly_paths))
    if spec.verify_cmd:
        parts.append(f"Verification command: `{spec.verify_cmd}`")
    if spec.offline:
        parts.append("Network policy: offline (web tools disabled).")
    if artifact_dir is not None:
        parts.append(f"Artifact directory (optional verbose trace): {artifact_dir}")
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


SALVAGE_LOG_CHARS = 60_000
_REPORT_RE = re.compile(r"(?im)^\W*VERDICT\b")


def _has_report(text: str) -> bool:
    return bool(_REPORT_RE.search(text or ""))


def _salvage_prompt(brief: str, transcript: str, stop_reason: str, checkpoint: str = "") -> str:
    why = "its time limit" if stop_reason == "TIMEOUT" else f"its budget limit ({stop_reason})"
    return (
        f"You are finishing a worker run that stopped at {why} before writing its report.\n\n"
        f"## Original brief\n{brief.strip()}\n\n"
        + (f"## Its last progress checkpoint\n{checkpoint.strip()}\n\n" if checkpoint.strip() else "")
        + f"## Work log of the stopped run (thoughts and tool calls, newest last; older parts may be cut)\n"
        f"{transcript[-SALVAGE_LOG_CHARS:] or '(none captured)'}\n\n"
        "## Now\nDo not call any tool. Write the final report from the checkpoint and work log only, with the five "
        "required headings. Start SUMMARY with: 'Stopped before the run finished.' List under DECISIONS & "
        "TRADEOFFS what was not finished or not verified."
    )


def _add_usage(a: UsageSummary, b: UsageSummary) -> UsageSummary:
    prompt = a.prompt_tokens + b.prompt_tokens
    cached = a.cached_tokens + b.cached_tokens
    return UsageSummary(
        prompt_tokens=prompt,
        cached_tokens=cached,
        output_tokens=a.output_tokens + b.output_tokens,
        thought_tokens=a.thought_tokens + b.thought_tokens,
        total_tokens=a.total_tokens + b.total_tokens,
        cache_hit_ratio=round(cached / prompt, 4) if prompt > 0 else 0.0,
    )


async def _salvage_report(
    backend: Any, run_kwargs: dict[str, Any], spec: WorkerSpec, transcript: str, stop_reason: str,
    checkpoint: str = "",
) -> BackendOutput | None:
    """A run that hits its budget or time limit mid-task ends with no text, and the harness will not continue it.
    One extra call with tools off turns its checkpoint and work log into a report, so the spend is not lost."""
    small = spec.model_copy(update={"max_model_calls": 3, "max_tool_calls": 1, "max_total_tokens": 400_000,
                                    "timeout_seconds": 300.0})
    kwargs = {**run_kwargs, "spec": small,
              "user_prompt": _salvage_prompt(spec.brief, transcript, stop_reason, checkpoint)}
    if isinstance(backend, AntigravityWorkerBackend):
        kwargs["allow_tools"] = False
    try:
        out = await asyncio.wait_for(backend.run(**kwargs), timeout=300)
    except Exception:  # noqa: BLE001 - salvage is best effort; the caller reports the original stop
        return None
    return out if _has_report(out.text) else None


MAX_ATTEMPTS = 3


@dataclass
class Continuation:
    attempt: int
    root_brief: str
    spec: WorkerSpec
    refused: str = ""


def _artifact_text(store: JobStore, job_id: str | None, name: str) -> str:
    if not job_id:
        return ""
    try:
        return (store.artifact_dir(job_id) / name).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return ""


def _read_checkpoint(store: JobStore | None, job_id: str) -> str:
    return _artifact_text(store, job_id, "progress.md") if store is not None else ""


def _was_wrapped_up(store: JobStore | None, job_id: str) -> bool:
    """True when the harness told the worker to stop early (near its time or tool budget): the report exists but
    the task did not finish, so the run can be continued."""
    if store is None:
        return False
    return _events_starting(store, job_id, ("Near the ", "Wrapping up (")) > 0


def _events_starting(store: JobStore | None, job_id: str, prefixes: tuple[str, ...]) -> int:
    if store is None:
        return 0
    return sum(1 for e in store.read_events(job_id, limit=1000) if e.get("text", "").startswith(prefixes))


def _same_progress(a: str, b: str) -> bool:
    return re.sub(r"\s+", " ", a).strip() == re.sub(r"\s+", " ", b).strip()


def plan_continuation(store: JobStore | None, spec: WorkerSpec) -> Continuation:
    """Turn `continue_from=<job>` into a fresh worker that picks up the prior attempt's checkpoint, report and branch
    (pstack: fresh workers by default, carrying the original brief, later directives, prior report and branch).
    Deterministic guards: the prior run must be finished, at most MAX_ATTEMPTS attempts per task, and a run whose
    checkpoint did not move since the attempt before it is not continued again; such a task should be split."""
    prior_id = spec.continue_from or ""
    if store is None:
        return Continuation(1, spec.brief, spec, refused="continue_from needs the vfork job store")
    prior = store.get_job(prior_id)
    if prior is None:
        return Continuation(1, spec.brief, spec, refused=f"Unknown job {prior_id!r} in continue_from")
    prior_report = json.loads(prior.result_json) if prior.result_json else {}
    if prior_report.get("stuck") and not spec.brief.strip():
        return Continuation(1, spec.brief, spec, refused=(
            f"{prior_id} got stuck (no new progress in two checkpoints); give new directives in brief, or split the task"))
    if prior.status in {"queued", "running"}:
        return Continuation(1, spec.brief, spec, refused=f"{prior_id} is still {prior.status}; continue it after it ends")
    attempt = (prior.attempt or 1) + 1
    root = _artifact_text(store, prior_id, "root_brief.txt") or _artifact_text(store, prior_id, "brief.txt")
    if attempt > MAX_ATTEMPTS:
        return Continuation(attempt, root, spec, refused=(
            f"{prior_id} was attempt {prior.attempt} of {MAX_ATTEMPTS}; split the task into smaller units instead"))
    checkpoint = _artifact_text(store, prior_id, "progress.md")
    if prior.continues and _same_progress(checkpoint, _artifact_text(store, prior.continues, "progress.md")):
        return Continuation(attempt, root, spec, refused=(
            f"No new progress between {prior.continues} and {prior_id} (same checkpoint); split the task instead"))
    report = json.loads(prior.result_json) if prior.result_json else {}
    base_branch = ""
    branch = prior.branch or report.get("worktree_branch")
    if spec.mode == "worktree" and branch and subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", branch], cwd=spec.repo_path, capture_output=True
    ).returncode == 0:
        base_branch = branch
    stop = report.get("stop_reason") or prior.status
    extra = spec.brief.strip()
    evidence = "\n".join(f"- {e}" for e in (report.get("evidence") or [])[:8])
    parts = [
        root.strip(),
        f"\n## Continuation: attempt {attempt} of at most {MAX_ATTEMPTS}",
        f"The previous attempt ({prior_id}) stopped ({stop}) before finishing. Continue from its checkpoint and "
        "report: do not redo finished items, and re-check anything you rely on before building on it.",
    ]
    if base_branch:
        parts.append(f"Your worktree starts from its branch {base_branch}, so its edits are already in place.")
    parts += [f"### Its checkpoint\n{checkpoint.strip() or '(none recorded)'}",
              f"### Its report\n{(report.get('summary') or prior.summary or '(none)').strip()}" + (f"\n{evidence}" if evidence else "")]
    if extra and not _same_progress(extra, root):
        parts.append(f"### New directives\n{extra}")
    update: dict[str, Any] = {"brief": "\n\n".join(parts)}
    if base_branch:
        update["base_ref"] = base_branch
    return Continuation(attempt, root, spec.model_copy(update=update))


def _refused_continuation(spec: WorkerSpec, jid: str, store: JobStore | None, cont: Continuation, t0: float) -> WorkerReport:
    if store is not None:
        store.write_artifact(jid, "brief.txt", spec.brief)
        store.append_event(jid, f"Continuation refused: {cont.refused}", kind="error")
        try:
            store.update_job(jid, attempt=cont.attempt, continues=spec.continue_from)
        except KeyError:
            pass
    return WorkerReport(
        job_id=jid, label=spec.label, verdict="BLOCKED", summary=f"Continuation refused: {cont.refused}",
        error=cont.refused, attempt=cont.attempt, continues=spec.continue_from,
        elapsed_seconds=round(time.monotonic() - t0, 3),
    )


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
    continuation = plan_continuation(store, spec) if spec.continue_from else None
    if continuation is not None and continuation.refused:
        return _refused_continuation(spec, jid, store, continuation, t0)
    if continuation is not None:
        spec = continuation.spec
    # USER rule (11-28): limits must not cut work short. A requested time limit below the effort ceiling is raised to it;
    # a longer one is kept. Measured on 11-28: half the workers given 20-30 min were cut off and had to be continued.
    requested = spec.timeout_seconds
    floor = EFFORT_CEILING_S.get(spec.effort, 2700.0)
    if requested is None or requested < floor:
        spec = spec.model_copy(update={"timeout_seconds": floor})
    if store is not None:
        # Written up front so monitors can show what a running worker is doing and with which budget.
        store.write_artifact(jid, "brief.txt", spec.brief)
        store.write_artifact(jid, "root_brief.txt", continuation.root_brief if continuation else spec.brief)
        store.write_artifact(jid, "spec.json", spec.model_dump_json(exclude={"brief"}, indent=2))
        if continuation is not None:
            try:
                store.update_job(jid, attempt=continuation.attempt, continues=spec.continue_from)
            except KeyError:
                pass
            store.append_event(jid, f"Continues {spec.continue_from} (attempt {continuation.attempt})")
        if requested is not None and requested < floor:
            store.append_event(jid, f"Requested time limit {requested / 60:.0f} min raised to the {spec.effort} ceiling "
                                    f"({floor / 60:.0f} min): limits must not cut work short")
        store.append_event(jid, f"Size {spec.size or 'M'}: soft budget {SIZE_BUDGET[spec.size or 'M']} tool calls; "
                                f"time ceiling {spec.timeout_seconds / 60:.0f} min; effort {spec.effort}")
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
        if store is not None:
            try:
                store.update_job(jid, branch=wt_branch)
            except KeyError:
                pass
            store.append_event(jid, f"Created isolated worktree {wt_branch}")
    else:
        workspace_dir = str(Path(spec.repo_path).resolve())
        if store is not None:
            store.append_event(jid, "Started readonly inspection")
    # Readonly mode only removes the file-edit tools; shell commands can still write. Snapshot to detect that.
    readonly_before = status_snapshot(workspace_dir) if spec.mode == "readonly" else None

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

    run_kwargs: dict[str, Any] = {
        "spec": spec,
        "workspace_dir": workspace_dir,
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
        "readonly_paths": spec.readonly_paths,
        "project": project,
        "location": location,
    }
    if isinstance(active_backend, AntigravityWorkerBackend):
        run_kwargs["store"] = store
        run_kwargs["job_id"] = jid

    salvaged = False
    try:
        try:
            out = await active_backend.run(**run_kwargs)
            raw_text, transcript, stop_reason, usage = out.text, out.transcript, out.stop_reason, out.usage
        except asyncio.TimeoutError as exc:
            # Hard limit hit mid-task. Keep the partial work log (if the backend captured one) for salvage.
            raw_text, stop_reason = "", "TIMEOUT"
            transcript = getattr(exc, "transcript", "")
            usage = getattr(exc, "usage", None) or UsageSummary()
            if store is not None:
                store.append_event(jid, f"Worker timed out after {spec.timeout_seconds}s", kind="error")
        checkpoint_text = _read_checkpoint(store, jid)
        stop_upper = (stop_reason or "").upper()
        stopped_early = stop_upper.startswith("MAX_") or stop_upper == "TIMEOUT"
        if stopped_early and not _has_report(raw_text):
            if store is not None:
                store.append_event(jid, f"Stopped early ({stop_reason}); writing the report from the checkpoint and work log", kind="warning")
            salvage_log = transcript
            if not salvage_log.strip() and store is not None:
                salvage_log = "\n".join(e.get("text", "") for e in store.read_events(jid, limit=60) if e.get("text"))
            rescue = await _salvage_report(active_backend, run_kwargs, spec, salvage_log, stop_reason, checkpoint_text)
            if rescue is not None:
                raw_text, salvaged = rescue.text, True
                usage = _add_usage(usage, rescue.usage)
        if not raw_text.strip() and stopped_early:
            error = (
                f"Worker timed out after {spec.timeout_seconds}s" if stop_upper == "TIMEOUT"
                else f"Budget exhausted ({stop_reason}); raise max_total_tokens/max_model_calls/max_tool_calls"
            )
            verdict = "BLOCKED"
            summary = error
            if store is not None:
                store.append_event(jid, error, kind="error")
        else:
            verdict, summary, evidence, decisions = parse_worker_output(raw_text)
            if salvaged and verdict == "PASS":
                verdict = "ISSUES"  # the run did not finish; never let a salvaged report pass on its own word
    except asyncio.CancelledError:
        if store is not None:
            store.append_event(jid, "Stopped manually", kind="warning")
        raise
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        verdict = "BLOCKED"
        summary = error
        if store is not None:
            store.append_event(jid, error, kind="error")

    readonly_changes: list[str] = []
    if readonly_before is not None:
        after = status_snapshot(workspace_dir)
        readonly_changes = sorted(after - readonly_before)[:50] if after is not None else []
        if readonly_changes:
            # Warning, not BLOCKED: another process may write the same live repo while the worker reads it.
            if verdict == "PASS":
                verdict = "ISSUES"
            if store is not None:
                store.append_event(
                    jid, f"Readonly run changed files: {', '.join(c[3:] for c in readonly_changes[:5])}", kind="warning"
                )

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
            if store is not None:
                store.append_event(jid, f"Blocked · touched readonly {', '.join(oracle_tampered)}", kind="error")
                store.record_decision(
                    jid,
                    spec.repo_path,
                    spec.label or spec.brief[:80],
                    f"Modified readonly path(s): {', '.join(oracle_tampered)}; commit skipped",
                    "Blocked",
                    kind="error",
                )
        else:
            # Commit worker edits before verify_cmd so verification artifacts (.pyc, caches) never pollute commits.
            # Never commit when Oracle Isolation was violated, so tampered diffs cannot be cherry-picked.
            commit_all(wt_path, f"vfork: {spec.label or jid}")
        diff_stat = get_diff_stat(wt_path, base_commit)

    if spec.verify_cmd and not oracle_tampered and error is None:
        if store is not None:
            store.append_event(jid, f"Verifying: {spec.verify_cmd[:64]}")
        verify_exit_code, verify_output = await run_verify_cmd(
            workspace_dir,
            spec.verify_cmd,
            timeout_seconds=min(spec.timeout_seconds, 180.0),
        )
        if verify_exit_code != 0 and verdict == "PASS":
            verdict = "ISSUES"
        if store is not None:
            store.append_event(
                jid,
                f"Verification {'passed' if verify_exit_code == 0 else f'failed (exit {verify_exit_code})'}",
                kind="step" if verify_exit_code == 0 else "error",
            )

    if store is not None:
        store.write_artifact(jid, "brief.txt", spec.brief)
        # Ensure cost_usd/tokens_total are available even for direct run_worker_task callers.
        try:
            store.update_job(
                jid,
                tokens_total=usage.total_tokens,
                cache_hit_ratio=usage.cache_hit_ratio,
                cost_usd=estimate_cost_usd(spec.model, usage),
            )
        except KeyError:
            pass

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
                f"salvaged: {salvaged}",
                f"readonly_changes: {readonly_changes}",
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
        stop_reason=stop_reason,
        elapsed_seconds=round(time.monotonic() - t0, 3),
        error=error,
        salvaged=salvaged,
        readonly_changes=readonly_changes,
        resumable=((stop_reason or "").upper().startswith("MAX_") or (stop_reason or "").upper() == "TIMEOUT" or _was_wrapped_up(store, jid))
        and not _events_starting(store, jid, ("Stuck:",)),
        stuck=_events_starting(store, jid, ("Stuck:",)) > 0,
        extensions=_events_starting(store, jid, ("Budget extended",)),
        checkpoint=_read_checkpoint(store, jid)[:4000],
        attempt=continuation.attempt if continuation else 1,
        continues=spec.continue_from,
    )
