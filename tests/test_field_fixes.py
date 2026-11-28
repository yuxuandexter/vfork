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


def test_wrap_up_hook_denies_tools_near_the_time_limit_and_tool_budget(temp_store: JobStore) -> None:
    from google.antigravity.types import ToolCall

    from vfork.worker import build_wrap_up_hook, wrap_up_margin

    now = {"t": 1000.0}
    temp_store.create_job("wrap", "worker", "/r", status="running")
    hook = build_wrap_up_hook(deadline=1100.0, max_tool_calls=40, store=temp_store, job_id="wrap", clock=lambda: now["t"])
    call = ToolCall(name="run_command", args={"command": "ls"})

    def decide(h):
        r = h(call)
        return asyncio.run(r) if asyncio.iscoroutine(r) else r

    assert decide(hook).allow  # well before the deadline
    now["t"] = 1100.0
    res = decide(hook)
    assert not res.allow and "time limit" in res.message and "final report" in res.message
    decide(hook)
    assert [e["text"] for e in temp_store.read_events("wrap") if e["kind"] == "warning"] == [
        "Near the time limit; asked the worker to write its report"]  # logged once

    budget = build_wrap_up_hook(deadline=10**12, max_tool_calls=10, clock=lambda: 0.0)
    results = [decide(budget).allow for _ in range(10)]
    assert results == [True] * 8 + [False, False]  # last 2 calls held back for the report

    assert wrap_up_margin(1800) == 270 and wrap_up_margin(600) == 90 and wrap_up_margin(40) == 12
