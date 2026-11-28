"""MCP server exposing the 5 vfork tools over stdio or streamable-http."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import re
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer

    _MCP_V2 = True
except ImportError:  # pragma: no cover - fallback for mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

    _MCP_V2 = False

from vfork.models import (
    BatchResult,
    EffortLevel,
    WorkerMode,
    WorkerReport,
    WorkerSpec,
    estimate_cost_usd,
)
from vfork.store import JobStore
from vfork.worker import WorkerBackend, run_worker_task
from vfork.worktree import apply_worktree_changes

# Fix rounds of one task share a label and add -r2, -r3, ... (optionally a letter: -r5b).
_ROUND_SUFFIX = re.compile(r"-r\d+[a-z]?$")


async def _invoke_runner(
    runner: Callable[..., Awaitable[WorkerReport]],
    spec: WorkerSpec,
    **kwargs: Any,
) -> WorkerReport:
    sig = inspect.signature(runner)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    filtered = kwargs if has_var_kw else {k: v for k, v in kwargs.items() if k in params}
    return await runner(spec, **filtered)


def detect_session_id(max_depth: int = 6) -> str:
    """Claude Code session that owns this server: $VFORK_SESSION_ID, else the nearest ancestor process that has a
    ~/.claude/sessions/<pid>.json registry file (Claude Code starts stdio MCP servers as its own children)."""
    explicit = os.environ.get("VFORK_SESSION_ID", "").strip()
    if explicit:
        return explicit
    registry = Path.home() / ".claude" / "sessions"
    pid = os.getppid()
    for _ in range(max_depth):
        if pid <= 1:
            break
        entry = registry / f"{pid}.json"
        if entry.is_file():
            try:
                return str(json.loads(entry.read_text(encoding="utf-8")).get("sessionId") or "")
            except (OSError, json.JSONDecodeError):
                return ""
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            try:
                proc = subprocess.run(
                    ["ps", "-o", "ppid=", "-p", str(pid)],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if proc.returncode != 0 or not proc.stdout.strip():
                    break
                pid = int(proc.stdout.strip())
            except (OSError, ValueError, subprocess.SubprocessError):
                break
    return ""


def create_server(
    default_project: str | None = None,
    default_location: str = "global",
    store: JobStore | None = None,
    runner: Callable[..., Any] | None = None,
    session_id: str | None = None,
) -> Any:
    job_store = store or JobStore()
    owner_session = detect_session_id() if session_id is None else session_id
    # Cap on running workers per session, enforced across all batches and vfork-mcp processes of that session.
    max_running = max(1, int(os.environ.get("VFORK_MAX_RUNNING", "12")))
    if owner_session:
        # One server per session: anything still active under this session died with the previous server.
        job_store.fail_orphans(owner_session)
    active_tasks: dict[str, asyncio.Task[Any]] = {}
    server = _MCPServer("vfork")

    async def _claim_slot(job_id: str) -> None:
        waiting = False
        while True:
            if job_store.is_cancel_requested(job_id):
                raise asyncio.CancelledError("Cancelled while queued")
            if job_store.try_start(job_id, owner_session, max_running):
                break
            if not waiting:
                job_store.update_job(job_id, last_event=f"Waiting for a free slot ({max_running} running in this session)")
                waiting = True
            await asyncio.sleep(2.0)
        job_store.update_job(job_id, last_event="Starting worker...")

    backend: WorkerBackend | None = runner if (runner is not None and hasattr(runner, "run")) else None
    custom_fn: Callable[..., Awaitable[WorkerReport]] | None = (
        runner if (runner is not None and backend is None and callable(runner)) else None
    )

    async def _run_one(spec: WorkerSpec, *, job_id: str, branch_name: str | None = None) -> WorkerReport:
        if custom_fn is not None:
            return await _invoke_runner(
                custom_fn,
                spec,
                job_id=job_id,
                branch_name=branch_name,
                store=job_store,
                project=default_project,
                location=default_location,
            )
        return await run_worker_task(
            spec,
            job_id=job_id,
            branch_name=branch_name,
            store=job_store,
            project=default_project,
            location=default_location,
            backend=backend,
        )

    def _premise_check(spec: WorkerSpec) -> tuple[WorkerSpec, str | None]:
        """Third round of a task whose earlier rounds failed: ask the worker to test the shared premise first."""
        family = _ROUND_SUFFIX.sub("", spec.label.strip())
        if not family or not owner_session:
            return spec, None
        failed = job_store.failed_rounds(owner_session, family, _ROUND_SUFFIX)
        if len(failed) < 2:
            return spec, None
        note = (
            f"Rounds {', '.join(failed[-4:])} of this task did not pass. Before another fix, write down the premise those "
            "rounds shared and test it directly (principle-attack-the-premise); if the test refutes it, change direction "
            "and say so in the report instead of patching again."
        )
        return spec.model_copy(update={"brief": f"{spec.brief.rstrip()}\n\nNOTE FROM VFORK: {note}"}), note

    def _spawn_background(job_id: str, coro: Awaitable[Any]) -> dict[str, str]:
        task = asyncio.create_task(coro, name=f"vfork-{job_id}")
        active_tasks[job_id] = task
        task.add_done_callback(lambda _t, jid=job_id: active_tasks.pop(jid, None))
        return {"job_id": job_id, "status": "running"}

    def _terminal_phase(spec: WorkerSpec, report: WorkerReport) -> tuple[str, str]:
        if report.oracle_tampered:
            return "attention", f"Blocked · touched readonly {', '.join(report.oracle_tampered)}"
        if report.stuck:
            return "attention", "Stuck: no new progress in two checkpoints · re-scope (new brief) or split before continuing"
        stop_upper = (report.stop_reason or "").upper()
        if report.resumable and not (stop_upper.startswith("MAX_") or stop_upper == "TIMEOUT"):
            return "attention", f"Wrapped up early near its limit · resumable: continue_from={report.job_id}"
        if report.resumable:
            what = "Timed out" if stop_upper == "TIMEOUT" else f"Budget hit ({report.stop_reason})"
            how = "report salvaged" if report.salvaged else "no report"
            return "attention", f"{what} · {how} · resumable: continue_from={report.job_id}"
        if report.readonly_changes:
            return "attention", f"Readonly run changed {len(report.readonly_changes)} file(s)"
        if report.verdict == "BLOCKED":
            return "attention", report.error or "Blocked"
        if report.verdict == "ISSUES":
            if report.verify_exit_code is not None and report.verify_exit_code != 0:
                return "attention", f"Verify failed (exit {report.verify_exit_code})"
            return "attention", "Finished with issues"
        if spec.mode == "readonly":
            return "landed", "Readonly check passed"
        if report.verify_exit_code == 0:
            return "ready", "Tests passed · ready to land"
        return "ready", "Ready to land"

    @server.tool()
    async def run_worker(
        brief: str,
        repo_path: str,
        mode: WorkerMode = "readonly",
        model: str = "gemini-4-neon",
        effort: EffortLevel = "high",
        verify_cmd: str | None = None,
        readonly_paths: list[str] | None = None,
        base_ref: str = "HEAD",
        max_model_calls: int = 400,
        max_tool_calls: int = 250,
        max_total_tokens: int = 10_000_000,
        compaction_threshold: int = 160_000,
        timeout_seconds: float | None = None,
        offline: bool = False,
        sandbox: bool = False,
        label: str = "",
        async_run: bool = False,
        continue_from: str | None = None,
        size: Literal["S", "M", "L"] | None = None,
    ) -> dict[str, Any]:
        """Run a single isolated Gemini 4 Neon/Hydrogen worker in readonly or git-worktree mode.

        continue_from=<job_id>: start a fresh worker that continues an earlier attempt which stopped at its time or
        budget limit (report.resumable). It gets the original brief, the prior checkpoint and report, and (worktree
        mode) the prior branch as its base; brief adds new directives. At most 3 attempts per task, and a task whose
        checkpoint stopped moving is refused: split it instead.

        size: S / M / L sets the worker's soft tool-call budget (40 / 80 / 150; default M). It is extended (up to twice,
        by half each time) while the worker's checkpoint shows progress, and never lowers reasoning effort. Size the
        task, not the effort: hard work keeps xhigh. timeout_seconds is a backstop: None or any smaller value uses the effort
        ceiling (high 45 min, xhigh 60 min); only a longer value changes it. Stuck runs are stopped by progress checks."""
        spec = WorkerSpec(
            brief=brief,
            repo_path=repo_path,
            mode=mode,
            model=model,
            effort=effort,
            verify_cmd=verify_cmd,
            readonly_paths=list(readonly_paths or []),
            base_ref=base_ref,
            max_model_calls=max_model_calls,
            max_tool_calls=max_tool_calls,
            max_total_tokens=max_total_tokens,
            compaction_threshold=compaction_threshold,
            timeout_seconds=timeout_seconds,
            offline=offline,
            sandbox=sandbox,
            label=label,
            continue_from=continue_from,
            size=size,
        )
        spec, premise_note = _premise_check(spec)
        job_id = f"wk-{uuid.uuid4().hex[:10]}"
        title = label or brief.strip().splitlines()[0][:80]
        job_store.create_job(
            job_id,
            "worker",
            repo_path,
            status="queued",
            summary=title,
            label=title,
            model=model,
            effort=effort,
            mode=mode,
            phase="running",
            last_event="Queued...",
            session_id=owner_session,
        )
        if premise_note:
            job_store.append_event(job_id, f"Premise check requested: {premise_note}")

        async def _execute() -> dict[str, Any]:
            try:
                await _claim_slot(job_id)
                report = await _run_one(spec, job_id=job_id)
                branches = [report.worktree_branch] if report.worktree_branch else []
                payload = report.model_dump()
                phase, last_ev = _terminal_phase(spec, report)
                job_store.update_job(
                    job_id,
                    status="completed",
                    summary=f"[{report.verdict}] {report.summary[:200]}",
                    result_json=json.dumps(payload),
                    worktree_branches=branches,
                    branch=report.worktree_branch,
                    phase=phase,
                    last_event=last_ev,
                    tokens_total=report.usage.total_tokens,
                    cache_hit_ratio=report.usage.cache_hit_ratio,
                    cost_usd=estimate_cost_usd(spec.model, report.usage),
                    error=report.error,
                )
                return payload
            except asyncio.CancelledError:
                job_store.update_job(
                    job_id,
                    status="cancelled",
                    phase="attention",
                    last_event="Stopped by user",
                    error="Job cancelled",
                )
                raise
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
                job_store.update_job(
                    job_id,
                    status="failed",
                    phase="attention",
                    last_event=err[:120],
                    error=err,
                )
                raise

        if async_run:
            launched: dict[str, Any] = _spawn_background(job_id, _execute())
            if premise_note:
                launched["note"] = premise_note
            return launched
        result = await _execute()
        job_store.mark_seen(job_id)  # returned straight to the caller
        if premise_note:
            result["note"] = premise_note
        return result

    @server.tool()
    async def run_batch(
        workers: list[dict[str, Any]],
        max_concurrency: int = 12,
        async_run: bool = False,
    ) -> dict[str, Any]:
        """Fan out up to 12+ independent worker specs concurrently (each with its own model & effort).

        Label fix rounds of one task <label>, <label>-r2, <label>-r3: from the third round after two failed ones, vfork
        adds a premise check to the brief and returns it under "notes" (run_worker: "note")."""
        if not workers:
            raise ValueError("workers list must not be empty")
        checked = [_premise_check(WorkerSpec.model_validate(item)) for item in workers]
        specs = [spec for spec, _ in checked]
        job_id = f"batch-{uuid.uuid4().hex[:10]}"
        premise_notes = {f"{job_id}-w{i}": note for i, (_, note) in enumerate(checked) if note}
        repo_path = specs[0].repo_path
        job_store.create_job(
            job_id,
            "batch",
            repo_path,
            status="running",
            summary=f"Batch of {len(specs)} workers",
            label=f"Wave ({len(specs)} tasks)",
            phase="running",
            last_event=f"Running {len(specs)} workers...",
            session_id=owner_session,
        )

        async def _execute() -> dict[str, Any]:
            sem = asyncio.Semaphore(max(1, max_concurrency))

            async def _bounded(idx: int, spec: WorkerSpec) -> WorkerReport:
                sub_id = f"{job_id}-w{idx}"
                title = spec.label or spec.brief.strip().splitlines()[0][:80]
                job_store.create_job(
                    sub_id,
                    "worker",
                    spec.repo_path,
                    status="queued",
                    summary=title,
                    parent_id=job_id,
                    label=title,
                    model=spec.model,
                    effort=spec.effort,
                    mode=spec.mode,
                    phase="running",
                    last_event="Queued in batch...",
                    session_id=owner_session,
                )
                if sub_id in premise_notes:
                    job_store.append_event(sub_id, f"Premise check requested: {premise_notes[sub_id]}")
                async with sem:
                    child: asyncio.Task[WorkerReport] | None = None
                    try:
                        await _claim_slot(sub_id)
                        # Own task per worker, so job_status can stop this one worker and the rest of the batch goes on.
                        child = asyncio.create_task(_run_one(spec, job_id=sub_id), name=f"vfork-{sub_id}")
                        active_tasks[sub_id] = child
                        child.add_done_callback(lambda _t, jid=sub_id: active_tasks.pop(jid, None))
                        report = await child
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        batch_stopping = current is not None and current.cancelling() > 0
                        if not batch_stopping and (child is None or child.cancelled()):
                            # Only this worker was stopped (job_status on its id, running or still queued).
                            job_store.update_job(
                                sub_id,
                                status="cancelled",
                                phase="attention",
                                last_event="Stopped via job_status",
                                error="Cancelled via job_status",
                            )
                            return WorkerReport(
                                job_id=sub_id,
                                label=title,
                                verdict="BLOCKED",
                                summary="Cancelled via job_status before it finished.",
                                stop_reason="CANCELLED",
                                error="Cancelled via job_status",
                            )
                        job_store.update_job(
                            sub_id,
                            status="cancelled",
                            phase="attention",
                            last_event="Stopped by user",
                            error="Job cancelled",
                        )
                        raise
                    except Exception as exc:  # noqa: BLE001
                        err = f"{type(exc).__name__}: {exc}"
                        job_store.update_job(
                            sub_id,
                            status="failed",
                            phase="attention",
                            last_event=err[:120],
                            error=err,
                        )
                        raise
                    phase, last_ev = _terminal_phase(spec, report)
                    branches = [report.worktree_branch] if report.worktree_branch else []
                    job_store.update_job(
                        sub_id,
                        status="completed",
                        summary=f"[{report.verdict}] {report.summary[:200]}",
                        result_json=json.dumps(report.model_dump()),
                        worktree_branches=branches,
                        branch=report.worktree_branch,
                        phase=phase,
                        last_event=last_ev,
                        tokens_total=report.usage.total_tokens,
                        cache_hit_ratio=report.usage.cache_hit_ratio,
                        cost_usd=estimate_cost_usd(spec.model, report.usage),
                        error=report.error,
                    )
                    return report

            try:
                reports = list(await asyncio.gather(*[_bounded(i, s) for i, s in enumerate(specs)]))
                total_tokens = sum(r.usage.total_tokens for r in reports)
                cached_tokens = sum(r.usage.cached_tokens for r in reports)
                prompt_tokens = sum(r.usage.prompt_tokens for r in reports)
                avg_cache_hit = round(cached_tokens / prompt_tokens, 4) if prompt_tokens > 0 else 0.0
                total_cost = round(
                    sum(estimate_cost_usd(s.model, r.usage) for s, r in zip(specs, reports)),
                    4,
                )
                result = BatchResult(
                    job_id=job_id,
                    total=len(reports),
                    passed=sum(1 for r in reports if r.verdict == "PASS"),
                    issues=sum(1 for r in reports if r.verdict == "ISSUES"),
                    blocked=sum(1 for r in reports if r.verdict == "BLOCKED"),
                    total_tokens=total_tokens,
                    cached_tokens=cached_tokens,
                    avg_cache_hit_ratio=avg_cache_hit,
                    reports=reports,
                )
                branches = [r.worktree_branch for r in reports if r.worktree_branch]
                payload = result.model_dump()
                if premise_notes:
                    payload["notes"] = premise_notes
                job_store.update_job(
                    job_id,
                    status="completed",
                    summary=f"Batch done: {result.passed}/{result.total} PASS, {result.issues} ISSUES, {result.blocked} BLOCKED",
                    result_json=json.dumps(payload),
                    worktree_branches=branches,
                    phase="landed" if result.blocked == 0 and result.issues == 0 else "attention",
                    last_event=f"{result.passed}/{result.total} passed",
                    tokens_total=total_tokens,
                    cache_hit_ratio=avg_cache_hit,
                    cost_usd=total_cost,
                )
                return payload
            except asyncio.CancelledError:
                job_store.update_job(
                    job_id,
                    status="cancelled",
                    phase="attention",
                    last_event="Batch stopped",
                    error="Job cancelled",
                )
                raise
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
                job_store.update_job(
                    job_id,
                    status="failed",
                    phase="attention",
                    last_event=err[:120],
                    error=err,
                )
                raise

        if async_run:
            launched: dict[str, Any] = _spawn_background(job_id, _execute())
            if premise_notes:
                launched["notes"] = premise_notes
            return launched
        result = await _execute()
        job_store.mark_seen(job_id)  # returned straight to the caller
        return result

    @server.tool()
    async def job_status(
        job_id: str | None = None,
        limit: int = 20,
        cancel: bool = False,
        resolve: str | None = None,
    ) -> dict[str, Any]:
        """Inspect status of one job, list recent jobs, or cancel an active async job (a batch id stops the whole batch;
        a worker id such as <batch>-w2 stops only that worker and the rest of the batch goes on).

        resolve="<one line>": close a failed, stopped or stuck job you have dealt with (for example "re-dispatched as
        <id>", "moved to a tmux chain", "result accepted"). The monitoring board then stops asking the user about it.
        A batch id closes all its workers."""
        if job_id is not None:
            rec = job_store.get_job(job_id)
            if rec is None:
                return {"error": f"Job not found: {job_id}"}
            if resolve:
                closed = job_store.resolve(job_id, resolve)
                for jid in closed:
                    job_store.append_event(jid, f"Resolved by the session: {resolve.strip()[:200]}")
                rec = job_store.get_job(job_id) or rec
            elif rec.status not in {"queued", "running"}:
                job_store.mark_seen(job_id)
            if cancel:
                job_store.request_cancel(job_id)
                task = active_tasks.get(job_id)
                if task is not None and not task.done():
                    task.cancel()
                    rec = job_store.update_job(
                        job_id,
                        status="cancelled",
                        phase="attention",
                        last_event="Stopped via job_status",
                        error="Cancelled via job_status",
                    )
                    data = rec.model_dump(exclude={"result_json"})
                    data["has_result"] = rec.result_json is not None
                    data["active"] = False
                    data["cancelled"] = True
                    return data
                data = rec.model_dump(exclude={"result_json"})
                data["has_result"] = rec.result_json is not None
                data["active"] = False
                data["cancelled"] = False
                return data
            data = rec.model_dump(exclude={"result_json"})
            data["has_result"] = rec.result_json is not None
            data["active"] = job_id in active_tasks
            return data
        records = job_store.list_jobs(limit=limit)
        return {
            "jobs": [
                {
                    **r.model_dump(exclude={"result_json"}),
                    "has_result": r.result_json is not None,
                    "active": r.job_id in active_tasks,
                }
                for r in records
            ]
        }

    @server.tool()
    async def job_collect(
        job_id: str,
        wait: bool = False,
        timeout_seconds: float = 600.0,
    ) -> dict[str, Any]:
        """Collect the structured result of a job, optionally waiting for an async task to finish."""
        task = active_tasks.get(job_id)
        if wait and task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                return {"job_id": job_id, "status": "running", "error": f"Timed out waiting after {timeout_seconds}s"}
            except Exception:
                pass

        rec = job_store.get_job(job_id)
        if rec is None:
            return {"error": f"Job not found: {job_id}"}
        if rec.status not in {"queued", "running"}:
            job_store.mark_seen(job_id)
        out: dict[str, Any] = {
            "job_id": rec.job_id,
            "kind": rec.kind,
            "status": rec.status,
            "summary": rec.summary,
            "worktree_branches": rec.worktree_branches,
            "error": rec.error,
        }
        if rec.result_json is not None:
            out["result"] = json.loads(rec.result_json)
        return out

    @server.tool()
    async def apply_worktree(
        repo_path: str,
        branch: str,
        action: Literal["patch", "cherry_pick", "cleanup"] = "patch",
        worktree_path: str | None = None,
        verify_cmd: str | None = None,
        readonly_paths: list[str] | None = None,
        expected_branch: str | None = None,
    ) -> dict[str, Any]:
        """Inspect diff patch, transactionally cherry-pick onto HEAD with optional verify/readonly gate, or clean up.
        Pass expected_branch with cherry_pick to refuse landing when repo_path's HEAD is on another branch."""
        result = await asyncio.to_thread(
            apply_worktree_changes,
            repo_path=repo_path,
            branch=branch,
            action=action,
            worktree_path=worktree_path,
            verify_cmd=verify_cmd,
            readonly_paths=readonly_paths,
            expected_branch=expected_branch,
        )
        matched = job_store.find_job_by_branch(repo_path, branch)
        task_name = (matched.label or matched.summary or branch) if matched else branch
        jid = matched.job_id if matched else ""

        if action == "cherry_pick":
            if result.get("landed"):
                why = "Passed merge gate on HEAD" if verify_cmd else "Cherry-picked onto HEAD"
                job_store.record_decision(jid, repo_path, task_name, why, "Landed", kind="success")
                if matched:
                    job_store.update_job(matched.job_id, phase="landed", last_event="Landed on main")
                    job_store.append_event(matched.job_id, why)
            else:
                reason = str(result.get("reason") or "merge_failed")
                is_oracle = reason == "oracle_tampered"
                why = (
                    f"Modified readonly paths: {', '.join(result.get('oracle_tampered', []))}"
                    if is_oracle
                    else f"Post-merge verification failed (exit {result.get('verify_exit_code')}); rolled back"
                )
                job_store.record_decision(
                    jid,
                    repo_path,
                    task_name,
                    why,
                    "Blocked" if is_oracle else "Rolled back",
                    kind="error" if is_oracle else "warning",
                )
                if matched:
                    job_store.update_job(
                        matched.job_id,
                        phase="attention",
                        last_event="Blocked · readonly tampered" if is_oracle else "Rolled back · failed after merge",
                    )
                    job_store.append_event(matched.job_id, why, kind="error")
        elif action == "cleanup" and matched:
            job_store.update_job(matched.job_id, branch=None, worktree_branches=[])
            job_store.append_event(matched.job_id, "Worktree cleaned up")

        return result

    server._vfork_store = job_store
    server._vfork_tasks = active_tasks
    return server


def parse_cpu_list(text: str) -> set[int]:
    """'0-3,8,10-11' -> {0, 1, 2, 3, 8, 10, 11}."""
    cpus: set[int] = set()
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        cpus.update(range(int(lo), int(hi or lo) + 1))
    if not cpus:
        raise ValueError(f"empty CPU list: {text!r}")
    return cpus


def apply_process_limits() -> None:
    """$VFORK_CPUS pins this server, its workers and every shell command they run (all inherit it) to those CPUs;
    $VFORK_NICE lowers their scheduling priority. Use them to keep workers off cores a measurement is using."""
    cpus = os.environ.get("VFORK_CPUS", "").strip()
    if cpus and hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, parse_cpu_list(cpus))
    nice = os.environ.get("VFORK_NICE", "").strip()
    if nice:
        os.nice(int(nice))


def main(argv: list[str] | None = None) -> None:
    apply_process_limits()
    parser = argparse.ArgumentParser(description="Run the vfork MCP server.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for streamable-http.")
    parser.add_argument("--port", type=int, default=8765, help="Bind port for streamable-http.")
    parser.add_argument("--project", default=None, help="Default GCP project for Vertex AI.")
    parser.add_argument("--location", default="global", help="Default Vertex AI location.")
    args = parser.parse_args(argv)

    server = create_server(default_project=args.project, default_location=args.location)
    if args.transport == "streamable-http":
        if _MCP_V2:
            server.run(transport="streamable-http", host=args.host, port=args.port)
        else:  # pragma: no cover - mcp 1.x fallback
            server.settings.host = args.host
            server.settings.port = args.port
            server.run(transport="streamable-http")
    else:
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
