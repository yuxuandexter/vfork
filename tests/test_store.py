"""Tests for SQLite WAL-backed JobStore persistence, ordering, and artifacts."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from vfork.models import JobRecord
from vfork.store import JobStore


def test_store_create_get_update_and_missing(temp_store: JobStore, tmp_path: Path) -> None:
    repo_str = str(tmp_path / "repo")
    created = temp_store.create_job(
        "job-alpha",
        "worker",
        repo_str,
        status="queued",
        summary="initial queued job",
    )
    assert isinstance(created, JobRecord)
    assert created.job_id == "job-alpha"
    assert created.kind == "worker"
    assert created.status == "queued"
    assert created.repo_path == repo_str

    fetched = temp_store.get_job("job-alpha")
    assert fetched is not None
    assert fetched.job_id == "job-alpha"
    assert fetched.status == "queued"
    assert fetched.result_json is None

    payload = json.dumps({"verdict": "PASS", "winner_score": 4.25})
    updated = temp_store.update_job(
        "job-alpha",
        status="completed",
        summary="[PASS] finished",
        result_json=payload,
        worktree_branches=["vfork/job-alpha"],
    )
    assert updated.status == "completed"
    assert updated.summary == "[PASS] finished"
    assert updated.result_json == payload
    assert updated.worktree_branches == ["vfork/job-alpha"]
    assert updated.updated_at >= created.created_at

    reloaded = temp_store.get_job("job-alpha")
    assert reloaded is not None
    assert reloaded.status == "completed"
    assert json.loads(reloaded.result_json or "{}")["winner_score"] == 4.25

    assert temp_store.get_job("nonexistent-job-id-404") is None
    with pytest.raises(KeyError):
        temp_store.update_job("nonexistent-job-id-404", status="failed")


def test_store_list_jobs_ordering_and_filtering(temp_store: JobStore, tmp_path: Path) -> None:
    repo_str = str(tmp_path / "repo")
    ids = ["job-0", "job-1", "job-2"]
    for idx, jid in enumerate(ids):
        temp_store.create_job(jid, "worker", repo_str, status="queued", summary=f"job {idx}")
        time.sleep(0.015)

    # list_jobs orders by updated_at DESC (most recently updated/created first).
    listed = temp_store.list_jobs()
    assert [j.job_id for j in listed] == ["job-2", "job-1", "job-0"]

    # Touch job-0 via update_job -> moves to top of updated_at DESC ordering.
    time.sleep(0.015)
    temp_store.update_job("job-0", status="completed", summary="done first")
    after_update = temp_store.list_jobs()
    assert [j.job_id for j in after_update] == ["job-0", "job-2", "job-1"]

    top_two = temp_store.list_jobs(limit=2)
    assert [j.job_id for j in top_two] == ["job-0", "job-2"]

    completed_only = temp_store.list_jobs(status="completed")
    assert [j.job_id for j in completed_only] == ["job-0"]


def test_store_wal_persistence_across_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "jobs.db"
    repo_str = str(tmp_path / "repo")

    store_1 = JobStore(db_path)
    assert db_path.exists()
    with sqlite3.connect(str(db_path)) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(journal_mode).lower() == "wal"

    store_1.create_job("job-wal-persist", "batch", repo_str, status="running")
    store_1.update_job(
        "job-wal-persist",
        status="completed",
        summary="winner score 3.75",
        result_json=json.dumps({"winner_score": 3.75, "winner_branch": "exp/r2-arm1"}),
        worktree_branches=["exp/r1-arm0", "exp/r2-arm1"],
    )
    del store_1

    store_2 = JobStore(db_path)
    reloaded = store_2.get_job("job-wal-persist")
    assert reloaded is not None
    assert reloaded.job_id == "job-wal-persist"
    assert reloaded.kind == "batch"
    assert reloaded.status == "completed"
    assert reloaded.worktree_branches == ["exp/r1-arm0", "exp/r2-arm1"]
    data = json.loads(reloaded.result_json or "{}")
    assert data["winner_score"] == 3.75
    assert data["winner_branch"] == "exp/r2-arm1"
    assert len(store_2.list_jobs()) == 1


def test_store_write_artifact(temp_store: JobStore, tmp_path: Path) -> None:
    temp_store.create_job("job-artifact", "batch", str(tmp_path / "repo"))
    content = "round\tarm\tscore\tstatus\n1\t0\t1.5\tPASS\n1\t1\t2.5\tPASS\n"

    artifact_path = temp_store.write_artifact("job-artifact", "decision.tsv", content)
    assert isinstance(artifact_path, Path)
    assert artifact_path.is_file()
    assert artifact_path.name == "decision.tsv"
    assert artifact_path.read_text(encoding="utf-8") == content

    with pytest.raises(ValueError):
        temp_store.write_artifact("job-artifact", "../escape.txt", "blocked")
