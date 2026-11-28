"""SQLite WAL job store, live event stream, decision log, and per-job artifacts."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Literal

from vfork.models import DecisionRecord, JobRecord

def vfork_home() -> Path:
    """Root of the job database, artifacts and worktrees: $VFORK_HOME, else ~/.cache/vfork.
    Point it at node-local disk when the home directory is a network filesystem shared by several hosts."""
    return Path(os.environ.get("VFORK_HOME") or Path.home() / ".cache" / "vfork").expanduser()
JobKind = Literal["worker", "batch"]
JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
DecisionKind = Literal["success", "warning", "error", "info"]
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
    error TEXT,
    parent_id TEXT,
    label TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    effort TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT '',
    branch TEXT,
    phase TEXT NOT NULL DEFAULT '',
    last_event TEXT NOT NULL DEFAULT '',
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    tokens_total INTEGER NOT NULL DEFAULT 0,
    cache_hit_ratio REAL NOT NULL DEFAULT 0.0,
    cost_usd REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON jobs(updated_at DESC);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    job_id TEXT NOT NULL DEFAULT '',
    repo_path TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'info'
);
CREATE INDEX IF NOT EXISTS idx_decisions_ts ON decisions(ts DESC);
"""

_MIGRATION_COLUMNS: list[tuple[str, str]] = [
    ("parent_id", "TEXT"),
    ("label", "TEXT NOT NULL DEFAULT ''"),
    ("model", "TEXT NOT NULL DEFAULT ''"),
    ("effort", "TEXT NOT NULL DEFAULT ''"),
    ("mode", "TEXT NOT NULL DEFAULT ''"),
    ("branch", "TEXT"),
    ("phase", "TEXT NOT NULL DEFAULT ''"),
    ("last_event", "TEXT NOT NULL DEFAULT ''"),
    ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
    ("tokens_total", "INTEGER NOT NULL DEFAULT 0"),
    ("cache_hit_ratio", "REAL NOT NULL DEFAULT 0.0"),
    ("cost_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("session_id", "TEXT NOT NULL DEFAULT ''"),
    ("attempt", "INTEGER NOT NULL DEFAULT 1"),
    ("continues", "TEXT"),
    ("seen_at", "REAL"),
    ("resolved_at", "REAL"),
    ("resolution", "TEXT"),
]


class JobStore:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else vfork_home() / "jobs.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_root = self.db_path.parent / "artifacts"
        self.artifacts_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            self._ensure_columns(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection) -> None:
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(jobs);").fetchall()}
        for col, ddl in _MIGRATION_COLUMNS:
            if col not in existing:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl};")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_parent_id ON jobs(parent_id);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_branch ON jobs(branch);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_session_id ON jobs(session_id);")

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> JobRecord:
        branches = json.loads(row["worktree_branches"]) if row["worktree_branches"] else []
        keys = set(row.keys())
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
            parent_id=row["parent_id"] if "parent_id" in keys else None,
            label=row["label"] if "label" in keys and row["label"] is not None else "",
            model=row["model"] if "model" in keys and row["model"] is not None else "",
            effort=row["effort"] if "effort" in keys and row["effort"] is not None else "",
            mode=row["mode"] if "mode" in keys and row["mode"] is not None else "",
            branch=row["branch"] if "branch" in keys else None,
            phase=row["phase"] if "phase" in keys and row["phase"] is not None else "",
            last_event=row["last_event"] if "last_event" in keys and row["last_event"] is not None else "",
            cancel_requested=bool(row["cancel_requested"]) if "cancel_requested" in keys else False,
            tokens_total=int(row["tokens_total"] or 0) if "tokens_total" in keys else 0,
            cache_hit_ratio=float(row["cache_hit_ratio"] or 0.0) if "cache_hit_ratio" in keys else 0.0,
            cost_usd=float(row["cost_usd"] or 0.0) if "cost_usd" in keys else 0.0,
            session_id=(row["session_id"] or "") if "session_id" in keys else "",
            attempt=int(row["attempt"] or 1) if "attempt" in keys else 1,
            continues=row["continues"] if "continues" in keys else None,
            seen_at=row["seen_at"] if "seen_at" in keys else None,
            resolved_at=row["resolved_at"] if "resolved_at" in keys else None,
            resolution=row["resolution"] if "resolution" in keys else None,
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
        parent_id: str | None = None,
        label: str = "",
        model: str = "",
        effort: str = "",
        mode: str = "",
        branch: str | None = None,
        phase: str = "",
        last_event: str = "",
        session_id: str = "",
    ) -> JobRecord:
        now = time.time()
        branches = list(worktree_branches or [])
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, kind, status, created_at, updated_at,
                    repo_path, summary, result_json, worktree_branches, error,
                    parent_id, label, model, effort, mode, branch, phase, last_event,
                    cancel_requested, tokens_total, cache_hit_ratio, cost_usd, session_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0.0, 0.0, ?)
                """,
                (
                    job_id,
                    kind,
                    status,
                    now,
                    now,
                    repo_path,
                    summary,
                    json.dumps(branches),
                    parent_id,
                    label,
                    model,
                    effort,
                    mode,
                    branch,
                    phase,
                    last_event,
                    session_id,
                ),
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
            parent_id=parent_id,
            label=label,
            model=model,
            effort=effort,
            mode=mode,
            branch=branch,
            phase=phase,
            last_event=last_event,
            session_id=session_id,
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
        branch: str | None | object = _UNSET,
        phase: str | object = _UNSET,
        last_event: str | object = _UNSET,
        cancel_requested: bool | object = _UNSET,
        tokens_total: int | object = _UNSET,
        cache_hit_ratio: float | object = _UNSET,
        cost_usd: float | object = _UNSET,
        attempt: int | object = _UNSET,
        continues: str | None | object = _UNSET,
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
        if branch is not _UNSET:
            updates["branch"] = branch
        if phase is not _UNSET:
            updates["phase"] = phase
        if last_event is not _UNSET:
            updates["last_event"] = last_event
        if cancel_requested is not _UNSET:
            updates["cancel_requested"] = 1 if cancel_requested else 0
        if tokens_total is not _UNSET:
            updates["tokens_total"] = int(tokens_total)  # type: ignore[arg-type]
        if cache_hit_ratio is not _UNSET:
            updates["cache_hit_ratio"] = float(cache_hit_ratio)  # type: ignore[arg-type]
        if cost_usd is not _UNSET:
            updates["cost_usd"] = float(cost_usd)  # type: ignore[arg-type]
        if attempt is not _UNSET:
            updates["attempt"] = int(attempt)  # type: ignore[arg-type]
        if continues is not _UNSET:
            updates["continues"] = continues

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

    def list_jobs(
        self,
        limit: int = 20,
        status: JobStatus | None = None,
        kind: JobKind | None = None,
    ) -> list[JobRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY updated_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def failed_rounds(self, session_id: str, family: str, pattern: re.Pattern[str]) -> list[str]:
        """Labels of this session's workers in one task family (``family`` or ``family-r<N>``) that did not pass."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT label, status, summary FROM jobs
                WHERE session_id = ? AND kind = 'worker' AND (label = ? OR label LIKE ?)
                ORDER BY created_at
                """,
                (session_id, family, f"{family}-r%"),
            ).fetchall()
        failed: list[str] = []
        for row in rows:
            if pattern.sub("", row["label"]) != family:
                continue
            summary = row["summary"] or ""
            if row["status"] == "failed" or summary.startswith(("[ISSUES]", "[BLOCKED]")):
                failed.append(row["label"])
        return failed

    def find_job_by_branch(self, repo_path: str, branch: str) -> JobRecord | None:
        resolved = str(Path(repo_path).resolve())
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE branch = ? AND (repo_path = ? OR repo_path = ?)
                ORDER BY updated_at DESC LIMIT 1
                """,
                (branch, repo_path, resolved),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE branch = ? ORDER BY updated_at DESC LIMIT 1",
                    (branch,),
                ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def request_cancel(self, job_id: str) -> list[str]:
        now = time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id FROM jobs WHERE job_id = ? OR parent_id = ?",
                (job_id, job_id),
            ).fetchall()
            ids = [r["job_id"] for r in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE jobs SET cancel_requested = 1, updated_at = ? WHERE job_id IN ({placeholders})",
                    [now, *ids],
                )
        return ids

    def request_cancel_all(self, repo_path: str | None = None) -> list[str]:
        now = time.time()
        with self._lock, self._connect() as conn:
            if repo_path:
                rows = conn.execute(
                    "SELECT job_id FROM jobs WHERE status IN ('queued', 'running') AND repo_path = ?",
                    (repo_path,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT job_id FROM jobs WHERE status IN ('queued', 'running')",
                ).fetchall()
            ids = [r["job_id"] for r in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE jobs SET cancel_requested = 1, updated_at = ? WHERE job_id IN ({placeholders})",
                    [now, *ids],
                )
        return ids

    def is_cancel_requested(self, job_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT cancel_requested, parent_id FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return False
            if row["cancel_requested"]:
                return True
            parent_id = row["parent_id"]
            if parent_id:
                parent = conn.execute(
                    "SELECT cancel_requested FROM jobs WHERE job_id = ?",
                    (parent_id,),
                ).fetchone()
                if parent is not None and parent["cancel_requested"]:
                    return True
        return False

    def append_event(
        self,
        job_id: str,
        text: str,
        *,
        kind: str = "step",
        phase: str | None = None,
    ) -> None:
        now = time.time()
        entry = {"ts": now, "kind": kind, "text": text}
        try:
            events_file = self.artifact_dir(job_id) / "events.jsonl"
            with events_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

        with self._lock, self._connect() as conn:
            if phase is not None:
                conn.execute(
                    "UPDATE jobs SET last_event = ?, phase = ?, updated_at = ? WHERE job_id = ?",
                    (text, phase, now, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET last_event = ?, updated_at = ? WHERE job_id = ?",
                    (text, now, job_id),
                )

    def try_start(self, job_id: str, session_id: str, cap: int, stale_after: float = 1800.0) -> bool:
        """Atomically move a queued worker to running if its session has fewer than `cap` live running workers.
        One UPDATE under SQLite's write lock, so concurrent vfork-mcp processes cannot overshoot the cap.
        Running rows untouched for `stale_after` seconds do not count (their server is gone)."""
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs SET status = 'running', updated_at = ?
                WHERE job_id = ? AND status = 'queued'
                  AND (SELECT COUNT(*) FROM jobs
                       WHERE kind = 'worker' AND status = 'running' AND session_id = ? AND updated_at > ?) < ?
                """,
                (now, job_id, session_id, now - stale_after, cap),
            )
            return cur.rowcount == 1

    def fail_orphans(self, session_id: str) -> list[str]:
        """Mark this session's queued/running jobs failed. Called when a session's vfork-mcp starts: only one server
        runs per session, so anything still marked active belongs to a server that died with its workers."""
        if not session_id:
            return []
        now = time.time()
        with self._lock, self._connect() as conn:
            ids = [r["job_id"] for r in conn.execute(
                "SELECT job_id FROM jobs WHERE session_id = ? AND status IN ('queued', 'running')", (session_id,)
            ).fetchall()]
            conn.execute(
                """UPDATE jobs SET status = 'failed', phase = 'attention', updated_at = ?,
                       last_event = 'Orphaned: its vfork-mcp server exited', error = 'orphaned'
                   WHERE session_id = ? AND status IN ('queued', 'running')""",
                (now, session_id),
            )
        return ids

    def mark_seen(self, job_id: str) -> None:
        """Record that the orchestrating session looked at a finished job (and, for a batch, its workers)."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET seen_at = ? WHERE (job_id = ? OR parent_id = ?) AND seen_at IS NULL "
                "AND status NOT IN ('queued', 'running')",
                (time.time(), job_id, job_id),
            )

    def resolve(self, job_id: str, note: str) -> list[str]:
        """Close a job the session has dealt with (re-dispatched, moved elsewhere, accepted), with a one-line note.
        For a batch, closes its workers too. Returns the ids it closed."""
        now = time.time()
        with self._lock, self._connect() as conn:
            ids = [r["job_id"] for r in conn.execute(
                "SELECT job_id FROM jobs WHERE (job_id = ? OR parent_id = ?) AND resolved_at IS NULL", (job_id, job_id)
            ).fetchall()]
            conn.execute(
                "UPDATE jobs SET resolved_at = ?, resolution = ?, seen_at = COALESCE(seen_at, ?) "
                "WHERE (job_id = ? OR parent_id = ?) AND resolved_at IS NULL",
                (now, note.strip()[:300], now, job_id, job_id),
            )
        return ids

    def count_tool_calls(self, job_id: str) -> int:
        """Tool calls a worker has made so far, from its telemetry events (live, unlike token usage)."""
        try:
            events_file = self.artifact_dir(job_id) / "events.jsonl"
            with events_file.open(encoding="utf-8", errors="replace") as fh:
                return sum(1 for line in fh if '"kind": "tool"' in line)
        except (OSError, ValueError):
            return 0

    def read_events(self, job_id: str, limit: int = 100) -> list[dict[str, Any]]:
        try:
            events_file = self.artifact_dir(job_id) / "events.jsonl"
        except ValueError:
            return []
        if not events_file.is_file():
            return []
        items: list[dict[str, Any]] = []
        try:
            lines = events_file.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in lines[-limit:]:
                line = line.strip()
                if line:
                    items.append(json.loads(line))
        except Exception:  # noqa: BLE001
            return items
        return items

    def record_decision(
        self,
        job_id: str,
        repo_path: str,
        task: str,
        why: str,
        outcome: str,
        kind: DecisionKind = "info",
    ) -> DecisionRecord:
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO decisions (ts, job_id, repo_path, task, why, outcome, kind)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, job_id, repo_path, task, why, outcome, kind),
            )
            row_id = int(cur.lastrowid or 0)
        return DecisionRecord(
            id=row_id,
            ts=now,
            job_id=job_id,
            repo_path=repo_path,
            task=task,
            why=why,
            outcome=outcome,
            kind=kind,
        )

    def list_decisions(
        self,
        limit: int = 100,
        repo_path: str | None = None,
    ) -> list[DecisionRecord]:
        with self._lock, self._connect() as conn:
            if repo_path:
                rows = conn.execute(
                    "SELECT * FROM decisions WHERE repo_path = ? ORDER BY ts DESC LIMIT ?",
                    (repo_path, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM decisions ORDER BY ts DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            DecisionRecord(
                id=int(r["id"]),
                ts=float(r["ts"]),
                job_id=r["job_id"],
                repo_path=r["repo_path"],
                task=r["task"],
                why=r["why"],
                outcome=r["outcome"],
                kind=r["kind"],
            )
            for r in rows
        ]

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
