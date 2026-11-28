"""Tests for the minimal human-only vfork-board web app, Decision Log, and cross-process controls."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Sequence

from starlette.testclient import TestClient

from vfork.board import create_board_app
from vfork.models import UsageSummary, WorkerSpec
from vfork.server import create_server
from vfork.store import JobStore
from vfork.worker import BackendOutput


class EditingBackend:
    """Deterministic backend that edits app.py inside the assigned worktree."""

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
        if spec.mode == "worktree":
            app_path = Path(workspace_dir) / "app.py"
            app_path.write_text(
                app_path.read_text(encoding="utf-8").replace("MULTIPLIER = 1.0", "MULTIPLIER = 4.0"),
                encoding="utf-8",
            )
        return BackendOutput(
            text="VERDICT: PASS\n\nSUMMARY:\nUpdated multiplier to 4.0.\n",
            usage=UsageSummary(prompt_tokens=1000, cached_tokens=700, output_tokens=200, total_tokens=1200, cache_hit_ratio=0.7),
            stop_reason="end_turn",
        )


def test_board_renders_four_columns_diff_decision_log_and_cleanup(
    temp_git_repo: Path, temp_store: JobStore
) -> None:
    server = create_server(store=temp_store, runner=EditingBackend())
    app = create_board_app(temp_store)
    client = TestClient(app)

    # 1. Board HTML serves cleanly with zero external CDN dependencies.
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Task Board" in resp.text
    assert "Decision Log" in resp.text
    assert "http://" not in resp.text and "https://" not in resp.text

    # 2. Run a 2-worker batch (1 worktree + 1 readonly) -> appears as individual task cards.
    async def _run_wave() -> tuple[str, str]:
        batch = await server.call_tool(
            "run_batch",
            {
                "workers": [
                    {
                        "brief": "Raise multiplier cleanly",
                        "repo_path": str(temp_git_repo),
                        "mode": "worktree",
                        "model": "gemini-4-neon",
                        "effort": "xhigh",
                        "verify_cmd": f"{sys.executable} tests/test_app.py",
                        "readonly_paths": ["tests"],
                        "label": "Raise multiplier",
                    },
                    {
                        "brief": "Readonly audit of app.py",
                        "repo_path": str(temp_git_repo),
                        "mode": "readonly",
                        "model": "gemini-4-hydrogen",
                        "effort": "medium",
                        "label": "Audit app.py",
                    },
                ],
                "max_concurrency": 2,
                "async_run": False,
            },
        )
        # Extract worktree job_id and branch via store.
        workers = temp_store.list_jobs(limit=10, kind="worker")
        wt_job = next(w for w in workers if w.mode == "worktree")
        assert wt_job.branch is not None
        return wt_job.job_id, wt_job.branch

    wt_job_id, wt_branch = asyncio.run(_run_wave())

    snap = client.get("/api/state").json()
    assert snap["counts"]["ready"] == 1
    assert snap["counts"]["landed"] == 1
    assert snap["counts"]["running"] == 0
    assert snap["counts"]["attention"] == 0

    # 3. Detail endpoint exposes goal, steps, and real unified diff.
    detail = client.get(f"/api/task/{wt_job_id}").json()
    assert detail["title"] == "Raise multiplier"
    assert "Raise multiplier cleanly" in detail["brief"]
    assert "+MULTIPLIER = 4.0" in detail["diff"]
    assert len(detail["steps"]) >= 1

    # 4. Landing via apply_worktree moves card from ready -> landed and logs Decision Log row.
    asyncio.run(
        server.call_tool(
            "apply_worktree",
            {
                "repo_path": str(temp_git_repo),
                "branch": wt_branch,
                "action": "cherry_pick",
                "verify_cmd": f"{sys.executable} tests/test_app.py",
                "readonly_paths": ["tests"],
            },
        )
    )
    snap2 = client.get("/api/state").json()
    assert snap2["counts"]["ready"] == 0
    assert snap2["counts"]["landed"] == 2
    assert len(snap2["decisions"]) == 1
    assert snap2["decisions"][0]["outcome"] == "Landed"

    # 5. Cleanup button removes worktree and clears branch cleanly.
    cleanup_resp = client.post(f"/api/task/{wt_job_id}/cleanup")
    assert cleanup_resp.status_code == 200
    assert cleanup_resp.json()["cleaned"] is True
    detail_after = client.get(f"/api/task/{wt_job_id}").json()
    assert detail_after["branch"] is None


def test_board_cross_process_cancel_and_stop_all(temp_git_repo: Path, temp_store: JobStore) -> None:
    app = create_board_app(temp_store)
    client = TestClient(app)

    temp_store.create_job(
        "wk-running-1",
        "worker",
        str(temp_git_repo),
        status="running",
        label="Long running task",
        model="gemini-4-neon",
        effort="xhigh",
        mode="worktree",
        phase="running",
        last_event="Running pytest...",
    )
    temp_store.create_job(
        "wk-running-2",
        "worker",
        str(temp_git_repo),
        status="running",
        label="Another running task",
        model="gemini-4-neon",
        effort="high",
        mode="readonly",
        phase="running",
        last_event="Reading file...",
    )

    temp_store.create_job(
        "wk-queued-3",
        "worker",
        str(temp_git_repo),
        status="queued",
        label="Queued task",
        model="gemini-4-neon",
        effort="high",
        mode="readonly",
        phase="running",
        last_event="Waiting for a free slot",
    )

    assert client.get("/api/state").json()["counts"]["running"] == 3

    res1 = client.post("/api/task/wk-running-1/cancel")
    assert res1.status_code == 200
    assert temp_store.is_cancel_requested("wk-running-1") is True
    assert client.get("/api/state").json()["counts"]["running"] == 2
    assert client.get("/api/state").json()["counts"]["attention"] == 1

    res2 = client.post("/api/stop-all")
    assert res2.status_code == 200
    assert temp_store.is_cancel_requested("wk-running-2") is True
    assert temp_store.is_cancel_requested("wk-queued-3") is True
    assert client.get("/api/state").json()["counts"]["running"] == 0

    temp_store.update_job("wk-running-1", status="failed", phase="attention", error="boom")
    assert client.get("/api/state").json()["counts"]["attention"] == 3
    temp_store.resolve("wk-running-1", "re-dispatched as wk-retry")
    snap = client.get("/api/state").json()
    resolved_card = next(t for t in snap["tasks"] if t["id"] == "wk-running-1")
    assert resolved_card["col"] == "landed"
    assert resolved_card["status_line"] == "Resolved · re-dispatched as wk-retry"


def test_session_tabs_tag_jobs_by_owner_session_and_fall_back_to_repo(
    temp_git_repo: Path, temp_store: JobStore, tmp_path: Path, monkeypatch
) -> None:
    import json as _json

    import vfork.board as board_mod

    # Isolate the Claude registry/transcript lookups from the real home directory.
    claude_home = tmp_path / "claude-home"
    (claude_home / "sessions").mkdir(parents=True)
    (claude_home / "projects" / "-proj").mkdir(parents=True)
    monkeypatch.setattr(board_mod, "CLAUDE_HOME", claude_home)
    board_mod._session_info_cache.clear()
    transcript = claude_home / "projects" / "-proj" / "sess-A.jsonl"
    transcript.write_text(
        "\n".join(
            _json.dumps(e)
            for e in [
                {"type": "assistant", "timestamp": "2026-11-28T01:00:00Z", "message": {"content": [{"type": "text", "text": "old note"}]}},
                {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "sub-agent chatter"}]}},
                {"type": "assistant", "timestamp": "2026-11-28T02:00:00Z", "message": {"content": [{"type": "text", "text": "Round-1 scoring done"}, {"type": "tool_use", "name": "Bash"}]}},
                {"type": "user", "message": {"content": "ok"}},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Session A is live: a registry entry whose pid exists (this test process).
    import os as _os

    (claude_home / "sessions" / f"{_os.getpid()}.json").write_text(
        _json.dumps({"pid": _os.getpid(), "sessionId": "sess-A"}), encoding="utf-8"
    )
    (temp_store.db_path.parent / "sessions.json").write_text(
        _json.dumps(
            {
                "sessions": [
                    {"id": "sess-A", "label": "Formal research", "repos": []},
                    {"id": "sess-B", "label": "AFD-DCP", "repos": [str(temp_git_repo)]},
                ]
            }
        ),
        encoding="utf-8",
    )

    tagged = create_server(store=temp_store, runner=EditingBackend(), session_id="sess-A")
    untagged = create_server(store=temp_store, runner=EditingBackend(), session_id="")

    async def _run() -> None:
        await tagged.call_tool("run_worker", {"brief": "A audit", "repo_path": str(temp_git_repo), "label": "A audit"})
        await untagged.call_tool("run_worker", {"brief": "B audit", "repo_path": str(temp_git_repo), "label": "B audit"})

    asyncio.run(_run())
    rows = {j.label: j.session_id for j in temp_store.list_jobs(limit=10, kind="worker")}
    assert rows == {"A audit": "sess-A", "B audit": ""}

    client = TestClient(create_board_app(temp_store))
    assert 'id="sessionTabs"' in client.get("/").text

    snap = client.get("/api/state").json()
    tabs = {s["id"]: s for s in snap["sessions"]}
    assert [s["id"] for s in snap["sessions"]] == ["sess-A", "sess-B"]
    assert tabs["sess-A"]["total"] == 1 and tabs["sess-A"]["alive"] is True
    assert tabs["sess-B"]["total"] == 1 and tabs["sess-B"]["alive"] is False
    assert snap["session_info"] is None and len(snap["tasks"]) == 2

    a = client.get("/api/state", params={"session": "sess-A"}).json()
    assert [t["title"] for t in a["tasks"]] == ["A audit"]
    assert a["session_info"]["label"] == "Formal research"
    assert a["session_info"]["alive"] is True
    assert a["session_info"]["last_message"] == "Round-1 scoring done"
    assert a["session_info"]["last_message_at"] == "2026-11-28T02:00:00Z"

    # The untagged job is attributed to sess-B through its repo prefix.
    b = client.get("/api/state", params={"session": "sess-B"}).json()
    assert [t["title"] for t in b["tasks"]] == ["B audit"]
    assert b["tasks"][0]["session_label"] == "AFD-DCP"


def test_detect_session_id_prefers_env_then_parent_registry(monkeypatch, tmp_path: Path) -> None:
    import json as _json
    import os as _os

    import vfork.server as server_mod

    monkeypatch.setenv("VFORK_SESSION_ID", "from-env")
    assert server_mod.detect_session_id() == "from-env"

    monkeypatch.delenv("VFORK_SESSION_ID")
    monkeypatch.setattr(server_mod.Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".claude" / "sessions").mkdir(parents=True)
    (tmp_path / ".claude" / "sessions" / f"{_os.getppid()}.json").write_text(
        _json.dumps({"pid": _os.getppid(), "sessionId": "from-parent"}), encoding="utf-8"
    )
    assert server_mod.detect_session_id() == "from-parent"
