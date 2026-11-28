"""SQLite WAL job store and per-job artifact management."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Literal

from vfork.models import JobRecord

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "vfork"
JobKind = Literal["worker", "batch"]
JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
_UNSET = object()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    repo_path TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    result_json TEXT,
    worktree_branches TEXT NOT NULL DEFAULT '[]',
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON jobs(updated_at DESC);
"""


class JobStore:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_CACHE_DIR / "jobs.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_root = self.db_path.parent / "artifacts"
        self.artifacts_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> JobRecord:
        branches = json.loads(row["worktree_branches"]) if row["worktree_branches"] else []
        return JobRecord(
            job_id=row["job_id"],
            kind=row["kind"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            repo_path=row["repo_path"],
            summary=row["summary"],
            result_json=row["result_json"],
            worktree_branches=branches,
            error=row["error"],
        )

    def create_job(
        self,
        job_id: str,
        kind: JobKind,
        repo_path: str,
        *,
        status: JobStatus = "queued",
        summary: str = "",
        worktree_branches: list[str] | None = None,
    ) -> JobRecord:
        now = time.time()
        branches = list(worktree_branches or [])
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, kind, status, created_at, updated_at,
                    repo_path, summary, result_json, worktree_branches, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL)
                """,
                (job_id, kind, status, now, now, repo_path, summary, json.dumps(branches)),
            )
        return JobRecord(
            job_id=job_id,
            kind=kind,
            status=status,
            created_at=now,
            updated_at=now,
            repo_path=repo_path,
            summary=summary,
            worktree_branches=branches,
        )

    def update_job(
        self,
        job_id: str,
        *,
        status: JobStatus | object = _UNSET,
        summary: str | object = _UNSET,
        result_json: str | None | object = _UNSET,
        worktree_branches: list[str] | object = _UNSET,
        error: str | None | object = _UNSET,
    ) -> JobRecord:
        updates: dict[str, object] = {"updated_at": time.time()}
        if status is not _UNSET:
            updates["status"] = status
        if summary is not _UNSET:
            updates["summary"] = summary
        if result_json is not _UNSET:
            updates["result_json"] = result_json
        if worktree_branches is not _UNSET:
            updates["worktree_branches"] = json.dumps(list(worktree_branches))  # type: ignore[arg-type]
        if error is not _UNSET:
            updates["error"] = error

        assignments = ", ".join(f"{col} = ?" for col in updates)
        values = [*updates.values(), job_id]
        with self._lock, self._connect() as conn:
            cur = conn.execute(f"UPDATE jobs SET {assignments} WHERE job_id = ?", values)
            if cur.rowcount == 0:
                raise KeyError(f"Job not found: {job_id}")
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_record(row)

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_jobs(self, limit: int = 20, status: JobStatus | None = None) -> list[JobRecord]:
        with self._lock, self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def artifact_dir(self, job_id: str) -> Path:
        safe_id = Path(job_id).name
        target = (self.artifacts_root / safe_id).resolve()
        if not target.is_relative_to(self.artifacts_root.resolve()):
            raise ValueError(f"Invalid job_id for artifact directory: {job_id!r}")
        target.mkdir(parents=True, exist_ok=True)
        return target

    def write_artifact(self, job_id: str, filename: str, content: str) -> Path:
        base = self.artifact_dir(job_id)
        target = (base / filename).resolve()
        if not target.is_relative_to(base):
            raise ValueError(f"Artifact path escapes job directory: {filename!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target
