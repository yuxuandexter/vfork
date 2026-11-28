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

    assert client.get("/api/state").json()["counts"]["running"] == 2

    # Cancel single task -> sets cancel_requested=True and moves card to attention.
    res1 = client.post("/api/task/wk-running-1/cancel")
    assert res1.status_code == 200
    assert temp_store.is_cancel_requested("wk-running-1") is True
    assert client.get("/api/state").json()["counts"]["running"] == 1
    assert client.get("/api/state").json()["counts"]["attention"] == 1

    # Stop all remaining running tasks.
    res2 = client.post("/api/stop-all")
    assert res2.status_code == 200
    assert temp_store.is_cancel_requested("wk-running-2") is True
    assert client.get("/api/state").json()["counts"]["running"] == 0
