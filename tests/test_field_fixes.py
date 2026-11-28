"""Behaviour added after the first live use: budget salvage, readonly write detection, repo-owned commit identity,
expected-branch landing, $VFORK_HOME, the per-session running cap, orphan cleanup, CPU pinning and live progress."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Sequence

import pytest

from vfork import board
from vfork.models import UsageSummary, WorkerSpec
from vfork.server import create_server, parse_cpu_list
from vfork.store import JobStore, vfork_home
from vfork.worker import BackendOutput, run_worker_task
from vfork.worktree import apply_worktree_changes, create_worktree


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class ScriptedBackend:
    """Returns the queued outputs in order and records every user prompt it was given."""

    def __init__(self, outputs: list[BackendOutput], write_file: str | None = None) -> None:
        self.outputs = list(outputs)
        self.prompts: list[str] = []
        self.write_file = write_file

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
        self.prompts.append(user_prompt)
        if self.write_file:
            (Path(workspace_dir) / self.write_file).write_text("written by a readonly worker\n", encoding="utf-8")
        return self.outputs.pop(0)


def _out(text: str, stop: str = "", transcript: str = "", total: int = 100) -> BackendOutput:
    return BackendOutput(text=text, stop_reason=stop, transcript=transcript,
                         usage=UsageSummary(prompt_tokens=total, total_tokens=total))


def test_budget_stop_without_report_is_salvaged_from_the_work_log(temp_git_repo: Path, temp_store: JobStore) -> None:
    backend = ScriptedBackend([
        _out("", stop="MAX_TOTAL_TOKENS_EXCEEDED", transcript="Thought: app.py multiplies by MULTIPLIER", total=900),
        _out("VERDICT: PASS\n\nSUMMARY:\nBudget hit before the run finished. MULTIPLIER is 1.0.\n", total=50),
    ])
    spec = WorkerSpec(brief="Audit app.py", repo_path=str(temp_git_repo))
    report = asyncio.run(run_worker_task(spec, job_id="wk-salvage", store=temp_store, backend=backend))

    assert len(backend.prompts) == 2
    assert "stopped at its budget limit (MAX_TOTAL_TOKENS_EXCEEDED)" in backend.prompts[1]
    assert "app.py multiplies by MULTIPLIER" in backend.prompts[1]
    assert report.salvaged is True
    assert report.stop_reason == "MAX_TOTAL_TOKENS_EXCEEDED"
    assert report.verdict == "ISSUES"  # a salvaged report never passes on its own word
    assert report.summary.startswith("Budget hit before the run finished")
    assert report.usage.total_tokens == 950


def test_budget_stop_with_failed_salvage_says_why_there_is_no_report(temp_git_repo: Path, temp_store: JobStore) -> None:
    backend = ScriptedBackend([_out("", stop="MAX_TOOL_CALLS_EXCEEDED"), _out("")])
    spec = WorkerSpec(brief="Audit app.py", repo_path=str(temp_git_repo))
    report = asyncio.run(run_worker_task(spec, job_id="wk-nosalvage", store=temp_store, backend=backend))
    assert report.salvaged is False
    assert "MAX_TOOL_CALLS_EXCEEDED" in report.summary


def test_finished_run_is_not_salvaged(temp_git_repo: Path, temp_store: JobStore) -> None:
    backend = ScriptedBackend([_out("VERDICT: PASS\n\nSUMMARY:\nDone.\n", stop="MAX_TOTAL_TOKENS_EXCEEDED")])
    spec = WorkerSpec(brief="Audit app.py", repo_path=str(temp_git_repo))
    report = asyncio.run(run_worker_task(spec, job_id="wk-done", store=temp_store, backend=backend))
    assert len(backend.prompts) == 1 and report.verdict == "PASS" and report.salvaged is False


def test_readonly_worker_that_writes_is_flagged(temp_git_repo: Path, temp_store: JobStore) -> None:
    server = create_server(store=temp_store, runner=ScriptedBackend(
        [_out("VERDICT: PASS\n\nSUMMARY:\nRead only.\n")], write_file="scratch.txt"), session_id="s1")

    async def _run():
        return await server.call_tool("run_worker", {"brief": "look", "repo_path": str(temp_git_repo), "label": "look"})

    asyncio.run(_run())
    rec = temp_store.list_jobs(limit=1, kind="worker")[0]
    result = json.loads(rec.result_json)
    assert result["readonly_changes"] == ["?? scratch.txt"]
    assert result["verdict"] == "ISSUES"
    assert rec.last_event == "Readonly run changed 1 file(s)"


def test_worker_commits_use_the_repository_identity(temp_git_repo: Path, temp_store: JobStore) -> None:
    class Edit(ScriptedBackend):
        async def run(self, **kw):  # type: ignore[override]
            (Path(kw["workspace_dir"]) / "app.py").write_text("MULTIPLIER = 2.0\n", encoding="utf-8")
            return _out("VERDICT: PASS\n\nSUMMARY:\nEdited.\n")

    spec = WorkerSpec(brief="edit", repo_path=str(temp_git_repo), mode="worktree")
    report = asyncio.run(run_worker_task(spec, job_id="wk-ident", store=temp_store, backend=Edit([]),
                                         worktree_root=str(temp_store.db_path.parent / "wt")))
    assert _git(temp_git_repo, "log", "-1", "--format=%an <%ae>", report.worktree_branch) == "Neon Pstack Test <test@vfork.local>"

    landed = apply_worktree_changes(str(temp_git_repo), report.worktree_branch, "cherry_pick", expected_branch="main")
    assert landed["landed"] and landed["target_branch"] == "main"
    assert _git(temp_git_repo, "log", "-1", "--format=%cn", "main") == "Neon Pstack Test"


def test_cherry_pick_refuses_an_unexpected_branch(temp_git_repo: Path, tmp_path: Path) -> None:
    wt = create_worktree(str(temp_git_repo), "vfork/x", worktree_root=str(tmp_path / "wt"))
    (Path(wt.path) / "app.py").write_text("MULTIPLIER = 3.0\n", encoding="utf-8")
    _git(Path(wt.path), "commit", "-qam", "edit")
    with pytest.raises(RuntimeError, match="expected 'release'"):
        apply_worktree_changes(str(temp_git_repo), "vfork/x", "cherry_pick", expected_branch="release")
    assert _git(temp_git_repo, "log", "-1", "--format=%s") == "Initial commit"


def test_vfork_home_moves_the_database_and_worktrees(temp_git_repo: Path, tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "local-disk"
    monkeypatch.setenv("VFORK_HOME", str(home))
    assert vfork_home() == home
    assert JobStore().db_path == home / "jobs.db"
    wt = create_worktree(str(temp_git_repo), "vfork/home-check")
    assert Path(wt.path).is_relative_to(home / "worktrees")


def test_running_cap_is_per_session_and_ignores_stale_rows(temp_store: JobStore) -> None:
    for jid, sid in (("a1", "A"), ("a2", "A"), ("b1", "B")):
        temp_store.create_job(jid, "worker", "/r", status="queued", session_id=sid)
    assert temp_store.try_start("a1", "A", cap=1)
    assert not temp_store.try_start("a2", "A", cap=1)  # A is full
    assert temp_store.try_start("b1", "B", cap=1)  # B has its own cap
    temp_store.update_job("a1", status="completed")
    assert temp_store.try_start("a2", "A", cap=1)

    temp_store.create_job("a3", "worker", "/r", status="queued", session_id="A")
    with temp_store._connect() as conn:  # a2's server died long ago
        conn.execute("UPDATE jobs SET updated_at = ? WHERE job_id = 'a2'", (time.time() - 7200,))
    assert temp_store.try_start("a3", "A", cap=1)


def test_batch_waits_for_a_free_slot(temp_git_repo: Path, temp_store: JobStore, monkeypatch) -> None:
    monkeypatch.setenv("VFORK_MAX_RUNNING", "1")
    peak = {"now": 0, "max": 0}

    class Slow(ScriptedBackend):
        async def run(self, **kw):  # type: ignore[override]
            peak["now"] += 1
            peak["max"] = max(peak["max"], peak["now"])
            await asyncio.sleep(0.2)
            peak["now"] -= 1
            return _out("VERDICT: PASS\n\nSUMMARY:\nok\n")

    server = create_server(store=temp_store, runner=Slow([]), session_id="cap")
    workers = [{"brief": f"w{i}", "repo_path": str(temp_git_repo)} for i in range(3)]
    asyncio.run(server.call_tool("run_batch", {"workers": workers, "max_concurrency": 3}))
    assert peak["max"] == 1
    assert all(j.status == "completed" for j in temp_store.list_jobs(limit=10, kind="worker"))


def test_new_server_marks_its_sessions_active_jobs_orphaned(temp_store: JobStore) -> None:
    temp_store.create_job("old", "worker", "/r", status="running", session_id="S")
    temp_store.create_job("other", "worker", "/r", status="running", session_id="T")
    create_server(store=temp_store, session_id="S")
    assert temp_store.get_job("old").status == "failed"
    assert temp_store.get_job("other").status == "running"


def test_parse_cpu_list() -> None:
    assert parse_cpu_list("0-3,8, 10-11") == {0, 1, 2, 3, 8, 10, 11}
    with pytest.raises(ValueError):
        parse_cpu_list(",")


def test_board_shows_live_tool_call_progress(temp_store: JobStore) -> None:
    temp_store.create_job("live", "worker", "/r", status="running", session_id="S")
    temp_store.write_artifact("live", "spec.json", json.dumps({"max_tool_calls": 200}))
    for text in ("Reading app.py", "Running pytest"):
        temp_store.append_event("live", text, kind="tool")
    temp_store.append_event("live", "Created isolated worktree vfork/live")
    card = next(t for t in board._snapshot(temp_store)["tasks"] if t["id"] == "live")
    assert card["progress"] == "2/200 tool calls"


def test_hard_timeout_is_salvaged_from_checkpoint_and_partial_log(temp_git_repo: Path, temp_store: JobStore) -> None:
    from vfork.worker import WorkerTimedOut

    class TimesOut(ScriptedBackend):
        async def run(self, **kw):  # type: ignore[override]
            self.prompts.append(kw["user_prompt"])
            if len(self.prompts) == 1:
                temp_store.write_artifact("wk-to", "progress.md", "## Done\nread app.py\n## Next\nwrite tests\n")
                raise WorkerTimedOut("Worker timed out after 60s", transcript="Thought: app.py has MULTIPLIER")
            return _out("VERDICT: ISSUES\n\nSUMMARY:\nStopped before the run finished. Read app.py.\n")

    backend = TimesOut([])
    spec = WorkerSpec(brief="Audit app.py", repo_path=str(temp_git_repo), timeout_seconds=60)
    report = asyncio.run(run_worker_task(spec, job_id="wk-to", store=temp_store, backend=backend))
    assert "its time limit" in backend.prompts[1] and "read app.py" in backend.prompts[1]
    assert "app.py has MULTIPLIER" in backend.prompts[1]
    assert report.stop_reason == "TIMEOUT" and report.salvaged and report.resumable
    assert report.verdict == "ISSUES" and "read app.py" in report.checkpoint


def _finished(store: JobStore, jid: str, *, attempt: int = 1, continues: str | None = None,
              progress: str = "", branch: str | None = None) -> None:
    store.create_job(jid, "worker", "/r", status="completed")
    store.update_job(jid, attempt=attempt, continues=continues, branch=branch,
                     result_json=json.dumps({"summary": f"summary of {jid}", "stop_reason": "TIMEOUT",
                                             "evidence": [f"evidence {jid}"]}))
    store.write_artifact(jid, "root_brief.txt", "ROOT BRIEF: audit the parser")
    if progress:
        store.write_artifact(jid, "progress.md", progress)


def test_continue_from_carries_brief_checkpoint_report_and_counts_attempts(temp_git_repo: Path, temp_store: JobStore) -> None:
    _finished(temp_store, "a1", progress="## Done\nstep 1\n")
    backend = ScriptedBackend([_out("VERDICT: PASS\n\nSUMMARY:\nfinished\n")])
    spec = WorkerSpec(brief="also check the lexer", repo_path=str(temp_git_repo), continue_from="a1")
    temp_store.create_job("a2", "worker", str(temp_git_repo), status="running")
    report = asyncio.run(run_worker_task(spec, job_id="a2", store=temp_store, backend=backend))
    brief = backend.prompts[0]
    for part in ("ROOT BRIEF: audit the parser", "attempt 2 of at most 3", "step 1", "summary of a1",
                 "evidence a1", "also check the lexer"):
        assert part in brief, part
    assert report.attempt == 2 and report.continues == "a1"
    assert temp_store.get_job("a2").attempt == 2 and temp_store.get_job("a2").continues == "a1"
    assert (temp_store.artifact_dir("a2") / "root_brief.txt").read_text() == "ROOT BRIEF: audit the parser"


def test_continue_from_refuses_running_exhausted_and_stuck_chains(temp_git_repo: Path, temp_store: JobStore) -> None:
    def attempt_on(prior: str, jid: str):
        temp_store.create_job(jid, "worker", str(temp_git_repo), status="running")
        backend = ScriptedBackend([_out("VERDICT: PASS\n\nSUMMARY:\nx\n")])
        spec = WorkerSpec(brief="", repo_path=str(temp_git_repo), continue_from=prior)
        return asyncio.run(run_worker_task(spec, job_id=jid, store=temp_store, backend=backend)), backend

    temp_store.create_job("busy", "worker", "/r", status="running")
    report, backend = attempt_on("busy", "c-busy")
    assert report.verdict == "BLOCKED" and "still running" in report.error and not backend.prompts

    _finished(temp_store, "x3", attempt=3, progress="p")
    report, backend = attempt_on("x3", "c-x4")
    assert "split the task" in report.error and report.attempt == 4 and not backend.prompts

    _finished(temp_store, "s1", progress="## Done\nsame\n")
    _finished(temp_store, "s2", attempt=2, continues="s1", progress="## Done\n  same \n")
    report, backend = attempt_on("s2", "c-s3")
    assert "No new progress" in report.error and not backend.prompts


def test_worktree_continuation_starts_from_the_prior_branch(temp_git_repo: Path, temp_store: JobStore) -> None:
    class Edit(ScriptedBackend):
        async def run(self, **kw):  # type: ignore[override]
            self.prompts.append(kw["user_prompt"])
            ws = Path(kw["workspace_dir"])
            if len(self.prompts) == 1:
                (ws / "app.py").write_text("MULTIPLIER = 2.0  # attempt 1\n", encoding="utf-8")
            else:
                self.seen = (ws / "app.py").read_text(encoding="utf-8")
            return _out("VERDICT: PASS\n\nSUMMARY:\nok\n")

    backend = Edit([])
    wt_root = str(temp_store.db_path.parent / "wt")
    first = asyncio.run(run_worker_task(WorkerSpec(brief="edit", repo_path=str(temp_git_repo), mode="worktree"),
                                        job_id="w1", store=temp_store, backend=backend, worktree_root=wt_root))
    temp_store.create_job("w1", "worker", str(temp_git_repo), status="completed") if temp_store.get_job("w1") is None else None
    temp_store.update_job("w1", status="completed", branch=first.worktree_branch, result_json=first.model_dump_json())
    second = WorkerSpec(brief="", repo_path=str(temp_git_repo), mode="worktree", continue_from="w1")
    temp_store.create_job("w2", "worker", str(temp_git_repo), status="running")
    asyncio.run(run_worker_task(second, job_id="w2", store=temp_store, backend=backend, worktree_root=wt_root))
    assert "attempt 1" in backend.seen


def test_run_wrapped_up_by_the_harness_is_resumable(temp_git_repo: Path, temp_store: JobStore) -> None:
    class WrappedUp(ScriptedBackend):
        async def run(self, **kw):  # type: ignore[override]
            temp_store.append_event("wk-wrap", "Near the time limit; asked the worker to write its report", kind="warning")
            return _out("VERDICT: ISSUES\n\nSUMMARY:\nDid f1-f3 of f1-f6.\n")

    spec = WorkerSpec(brief="read six files", repo_path=str(temp_git_repo))
    report = asyncio.run(run_worker_task(spec, job_id="wk-wrap", store=temp_store, backend=WrappedUp([])))
    assert report.resumable and report.stop_reason == "" and report.verdict == "ISSUES"


# ---------------------------------------------------------------- 0.114: RunControl (budget, progress, stagnation)

def _ctl(**kw):
    from vfork.worker import RunControl

    clock = {"t": 0.0}
    events: list[tuple[str, str]] = []
    args = dict(soft_budget=20, hard_cap=250, total_seconds=3600, every_seconds=10**9, every_calls=10**9,
                clock=lambda: clock["t"], log=lambda text, kind: events.append((kind, text)))
    args.update(kw)
    return RunControl(**args), clock, events


def _allowed(ctl, n, name="view_file"):
    return [ctl.decide(name).allow for _ in range(n)]


def test_checkpoint_due_and_record_returns_budget(tmp_path: Path) -> None:
    ctl, clock, events = _ctl(every_calls=3, checkpoint_path=tmp_path / "progress.md")
    assert _allowed(ctl, 3) == [True, True, True]
    res = ctl.decide("view_file")
    assert not res.allow and "record_progress" in res.message and "Budget:" in res.message
    assert ctl.decide("record_progress").allow  # the checkpoint tool is never refused
    reply = ctl.tool()(done="read a.py", findings="bug at a.py:3", next_steps="fix", plan="[x] read\n[ ] fix")
    assert reply.startswith("Checkpoint saved.") and "of 20 tool calls" in reply
    assert "[x] read" in (tmp_path / "progress.md").read_text()
    assert ctl.decide("view_file").allow
    clock["t"] = 10**9  # time-based checkpoint
    ctl.every_seconds = 300
    assert not ctl.decide("view_file").allow


def test_budget_is_extended_while_progress_is_recorded_then_wraps_up() -> None:
    ctl, _, events = _ctl(soft_budget=20)
    assert _allowed(ctl, 20) == [True] * 20  # no low-budget refusals on the way
    ctl.record("step 1", "", "", plan="[x] a\n[ ] b")
    assert ctl.decide("view_file").allow  # call 21: over budget with progress -> silent extension
    assert ctl.extensions == 1 and ctl.soft == 30
    assert "of 30 tool calls" in ctl.record("step 2", "", "", plan="[x] a\n[x] b")
    ctl.mark_at_extension = ctl.marks[-1]  # pretend step 2 was the state at the extension
    assert _allowed(ctl, 9) == [True] * 9  # calls 22-30
    res = ctl.decide("view_file")  # call 31: over budget again, no new checkpoint since the extension
    assert not res.allow and "without new progress" in res.message
    assert any(t.startswith("Wrapping up (") for _, t in events)


def test_two_checkpoints_without_progress_mark_the_run_stuck() -> None:
    ctl, _, events = _ctl()
    ctl.record("read a.py", "", "", plan="[x] read")
    first = ctl.record("read a.py", "", "", plan="[x] read")
    assert "change approach" in first and not ctl.stuck
    ctl.record("  read   a.py ", "", "", plan="[x] read")
    assert ctl.stuck
    res = ctl.decide("view_file")
    assert not res.allow and "no new progress" in res.message
    assert any(t.startswith("Stuck:") for _, t in events)
    ctl2, _, _ = _ctl()
    ctl2.record("read a.py", "", "")
    ctl2.record("read a.py", "", "")
    ctl2.record("read a.py and b.py", "", "")  # progress resets the strikes
    assert not ctl2.stuck and ctl2.strikes == 0


def test_repeated_failing_command_is_flagged_once() -> None:
    from types import SimpleNamespace

    ctl, _, events = _ctl()
    for i in range(2):
        assert ctl.decide("run_command", "python long_sim.py", f"c{i}").allow
        ctl.observe(SimpleNamespace(id=f"c{i}", result="Command timed out after 120s", error=None))
    res = ctl.decide("run_command", "ls", "c3")
    assert not res.allow and "long_sim.py" in res.message and "Do not run it again" in res.message
    assert ctl.decide("run_command", "ls", "c4").allow
    assert sum(1 for _, t in events if t.startswith("Repeated failing command")) == 1


def test_budget_notices_and_hard_ceiling_by_effort() -> None:
    from vfork.worker import time_ceiling

    ctl, _, _ = _ctl(soft_budget=20)
    assert _allowed(ctl, 20) == [True] * 20  # budget news never arrives as a refused call
    assert time_ceiling(WorkerSpec(brief="x", repo_path="/r", effort="xhigh")) == 3600
    assert time_ceiling(WorkerSpec(brief="x", repo_path="/r", effort="high")) == 2700
    assert time_ceiling(WorkerSpec(brief="x", repo_path="/r", effort="high", timeout_seconds=600)) == 600


def test_stuck_run_is_not_resumable_and_needs_new_directives(temp_git_repo: Path, temp_store: JobStore) -> None:
    class Stuck(ScriptedBackend):
        async def run(self, **kw):  # type: ignore[override]
            temp_store.append_event("st1", "Stuck: no new progress in two checkpoints in a row", kind="warning")
            temp_store.append_event("st1", "Wrapping up (no new progress in two checkpoints); asked the worker to write its report", kind="warning")
            return _out("VERDICT: ISSUES\n\nSUMMARY:\nstuck on the build\n")

    temp_store.create_job("st1", "worker", str(temp_git_repo), status="running")
    report = asyncio.run(run_worker_task(WorkerSpec(brief="b", repo_path=str(temp_git_repo)), job_id="st1",
                                         store=temp_store, backend=Stuck([])))
    assert report.stuck and not report.resumable
    temp_store.update_job("st1", status="completed", result_json=report.model_dump_json())
    temp_store.create_job("st2", "worker", str(temp_git_repo), status="running")
    again = asyncio.run(run_worker_task(WorkerSpec(brief="", repo_path=str(temp_git_repo), continue_from="st1"),
                                        job_id="st2", store=temp_store, backend=ScriptedBackend([])))
    assert again.verdict == "BLOCKED" and "got stuck" in again.error


# ---------------------------------------------------------------- 0.115: seen / resolved, for the board

def test_sync_runs_and_collect_mark_seen_and_status_can_resolve(temp_git_repo: Path, temp_store: JobStore) -> None:
    server = create_server(store=temp_store, runner=ScriptedBackend(
        [_out("VERDICT: ISSUES\n\nSUMMARY:\nx\n"), _out("VERDICT: PASS\n\nSUMMARY:\ny\n")]), session_id="sv")

    async def go():
        await server.call_tool("run_worker", {"brief": "a", "repo_path": str(temp_git_repo), "label": "sync"})
        started = await server.call_tool("run_worker", {"brief": "b", "repo_path": str(temp_git_repo), "label": "bg", "async_run": True})
        await asyncio.sleep(0.3)
        return started

    asyncio.run(go())
    jobs = {j.label: j for j in temp_store.list_jobs(limit=10, kind="worker")}
    assert jobs["sync"].seen_at is not None  # result went straight back to the caller
    assert jobs["bg"].seen_at is None  # async: not seen until collected
    asyncio.run(server.call_tool("job_collect", {"job_id": jobs["bg"].job_id}))
    assert temp_store.get_job(jobs["bg"].job_id).seen_at is not None

    asyncio.run(server.call_tool("job_status", {"job_id": jobs["sync"].job_id, "resolve": "moved to a tmux chain"}))
    rec = temp_store.get_job(jobs["sync"].job_id)
    assert rec.resolved_at is not None and rec.resolution == "moved to a tmux chain"
    assert any(e["text"].startswith("Resolved by the session") for e in temp_store.read_events(rec.job_id))


def test_short_time_limit_is_raised_to_the_effort_ceiling(temp_git_repo: Path, temp_store: JobStore) -> None:
    for jid, effort, asked, want in (("wk-short", "xhigh", 1200, 3600), ("wk-long", "high", 5000, 5000), ("wk-none", "high", None, 2700)):
        spec = WorkerSpec(brief="x", repo_path=str(temp_git_repo), effort=effort, timeout_seconds=asked)
        asyncio.run(run_worker_task(spec, job_id=jid, store=temp_store, backend=ScriptedBackend([_out("VERDICT: PASS\n\nSUMMARY:\nok\n")])))
        saved = json.loads(temp_store.read_artifact(jid, "spec.json") if hasattr(temp_store, "read_artifact")
                           else (temp_store.artifact_dir(jid) / "spec.json").read_text())
        assert saved["timeout_seconds"] == want, (jid, saved["timeout_seconds"])
        raised = [e for e in temp_store.read_events(jid) if e["text"].startswith("Requested time limit")]
        assert bool(raised) == (jid == "wk-short")


def test_model_call_cap_never_cuts_in_before_the_tool_budget(temp_git_repo: Path) -> None:
    from vfork.worker import AntigravityWorkerBackend
    low = WorkerSpec(brief="x", repo_path=str(temp_git_repo), size="L", max_model_calls=120, max_tool_calls=250)
    cfg = AntigravityWorkerBackend.build_config(spec=low, workspace_dir=str(temp_git_repo), system_prompt="p",
                                                readonly_paths=[], project="hao-ai-lab-trc", location="global")
    budget = next(v for k, v in vars(cfg).items() if "budget" in k.lower() and v is not None)
    assert budget.max_model_calls >= 300  # tool cap 250 + margin, whatever was asked
    assert WorkerSpec(brief="x", repo_path="/r").max_model_calls == 400
