"""Git worktree lifecycle, oracle SHA-256 tamper detection, and branch application."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from vfork.store import vfork_home

_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[str, threading.Lock] = {}


def _repo_lock(repo: Path) -> threading.Lock:
    key = str(repo.resolve())
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[key] = lock
        return lock
_FALLBACK_IDENTITY_ARGS = [
    "-c",
    "user.name=vfork",
    "-c",
    "user.email=vfork@local",
]


def _identity_args(cwd: str | Path) -> list[str]:
    """Commit as the repository's own configured author; fall back to vfork only when none is configured."""
    name = _run_git(cwd, ["config", "user.name"], check=False).stdout.strip()
    email = _run_git(cwd, ["config", "user.email"], check=False).stdout.strip()
    return [] if name and email else list(_FALLBACK_IDENTITY_ARGS)


class WorktreeHandle(BaseModel):
    repo_path: str
    branch: str
    path: str
    base_commit: str


def _run_git(
    cwd: str | Path,
    args: Sequence[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        cmd = "git " + " ".join(args)
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"Command failed ({proc.returncode}): {cmd}: {err}")
    return proc


def _sanitize_slug(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")
    return slug or "wt"


def _repo_slug(repo: Path) -> str:
    digest = hashlib.sha1(str(repo).encode("utf-8")).hexdigest()[:8]
    return f"{_sanitize_slug(repo.name)}-{digest}"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def create_worktree(
    repo_path: str,
    branch_name: str,
    base_ref: str = "HEAD",
    worktree_root: str | None = None,
) -> WorktreeHandle:
    repo = Path(repo_path).resolve()
    root = (
        Path(worktree_root).resolve()
        if worktree_root
        else vfork_home() / "worktrees" / _repo_slug(repo)
    )
    root.mkdir(parents=True, exist_ok=True)
    wt_path = root / _sanitize_slug(branch_name)
    with _repo_lock(repo):
        base_commit = _run_git(repo, ["rev-parse", "--verify", base_ref]).stdout.strip()
        _run_git(repo, ["worktree", "add", "-b", branch_name, str(wt_path), base_ref])
    return WorktreeHandle(
        repo_path=str(repo),
        branch=branch_name,
        path=str(wt_path.resolve()),
        base_commit=base_commit,
    )


def snapshot_readonly_hashes(
    root_dir: str,
    readonly_paths: Sequence[str],
) -> dict[str, str]:
    root = Path(root_dir).resolve()
    hashes: dict[str, str] = {}
    for rel in readonly_paths:
        if not rel or not rel.strip():
            continue
        raw = Path(rel)
        target = (raw if raw.is_absolute() else root / raw).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"readonly_path escapes workspace root: {rel!r}")
        if not target.exists():
            continue
        if target.is_file():
            key = target.relative_to(root).as_posix()
            hashes[key] = _sha256_file(target)
        elif target.is_dir():
            for child in sorted(target.rglob("*")):
                if child.is_file():
                    parts = child.relative_to(root).parts
                    if ".git" in parts or "__pycache__" in parts or ".pytest_cache" in parts:
                        continue
                    key = child.relative_to(root).as_posix()
                    hashes[key] = _sha256_file(child)
    return dict(sorted(hashes.items()))


def detect_oracle_tampering(
    root_dir: str,
    baseline_hashes: dict[str, str],
    readonly_paths: Sequence[str],
) -> list[str]:
    if not readonly_paths and not baseline_hashes:
        return []
    current = snapshot_readonly_hashes(root_dir, readonly_paths)
    all_keys = set(baseline_hashes) | set(current)
    tampered = [k for k in all_keys if baseline_hashes.get(k) != current.get(k)]
    return sorted(tampered)


def commit_all(worktree_path: str, message: str) -> str | None:
    wt = Path(worktree_path).resolve()
    status = _run_git(wt, ["status", "--porcelain"]).stdout.strip()
    if not status:
        return None
    _run_git(
        wt,
        [
            "add",
            "-A",
            "--",
            ".",
            ":(exclude)__pycache__",
            ":(exclude)**/__pycache__",
            ":(exclude)*.pyc",
            ":(exclude).pytest_cache",
            ":(exclude)**/.pytest_cache",
        ],
    )
    if _run_git(wt, ["diff", "--cached", "--quiet"], check=False).returncode == 0:
        return None
    _run_git(wt, [*_identity_args(wt), "commit", "-m", message])
    return _run_git(wt, ["rev-parse", "HEAD"]).stdout.strip()


def status_snapshot(repo_path: str) -> set[str] | None:
    """`git status --porcelain` lines (tracked changes and untracked files), or None outside a git work tree.
    Comparing two snapshots shows what a run created or changed; a path already dirty before the run and
    edited again keeps the same line, so it is not reported."""
    proc = _run_git(repo_path, ["status", "--porcelain=v1", "--untracked-files=normal"], check=False)
    if proc.returncode != 0:
        return None
    return {line for line in proc.stdout.splitlines() if line.strip()}


def get_diff_stat(worktree_path: str, base_ref: str) -> str:
    return _run_git(worktree_path, ["diff", "--stat", base_ref]).stdout.strip()


def get_diff_patch(worktree_path: str, base_ref: str) -> str:
    return _run_git(worktree_path, ["diff", base_ref]).stdout


def _find_worktree_for_branch(repo: Path, branch: str) -> str | None:
    out = _run_git(repo, ["worktree", "list", "--porcelain"], check=False).stdout
    current_wt: str | None = None
    target_ref = f"refs/heads/{branch}"
    for line in out.splitlines():
        if line.startswith("worktree "):
            current_wt = line.split(" ", 1)[1].strip()
        elif line.startswith("branch ") and line.split(" ", 1)[1].strip() == target_ref:
            return current_wt
        elif not line.strip():
            current_wt = None
    return None


def remove_worktree(
    repo_path: str,
    worktree_path: str,
    branch: str | None = None,
    delete_branch: bool = False,
) -> None:
    repo = Path(repo_path).resolve()
    wt = Path(worktree_path)
    with _repo_lock(repo):
        if wt.exists():
            proc = _run_git(repo, ["worktree", "remove", "--force", str(wt)], check=False)
            if proc.returncode != 0 and wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
                _run_git(repo, ["worktree", "prune"], check=False)
        else:
            _run_git(repo, ["worktree", "prune"], check=False)
        if delete_branch and branch:
            _run_git(repo, ["branch", "-D", branch], check=False)


def _run_gate_verify_cmd(
    cwd: Path,
    verify_cmd: str,
    timeout_seconds: float = 180.0,
) -> tuple[int, str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        proc = subprocess.run(
            verify_cmd,
            shell=True,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout_seconds,
        )
        return proc.returncode, proc.stdout or ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="replace") if exc.stdout else "")
        return -1, f"{out}\nCommand timed out after {timeout_seconds}s: {verify_cmd}".strip()


def apply_worktree_changes(
    repo_path: str,
    branch: str,
    action: Literal["patch", "cherry_pick", "cleanup"],
    worktree_path: str | None = None,
    verify_cmd: str | None = None,
    readonly_paths: Sequence[str] | None = None,
    verify_timeout_seconds: float = 180.0,
    expected_branch: str | None = None,
) -> dict[str, Any]:
    repo = Path(repo_path).resolve()

    if action == "patch":
        diff_stat = _run_git(repo, ["diff", "--stat", f"HEAD...{branch}"]).stdout.strip()
        patch = _run_git(repo, ["diff", f"HEAD...{branch}"]).stdout
        return {
            "action": "patch",
            "branch": branch,
            "diff_stat": diff_stat,
            "patch": patch,
        }

    if action == "cherry_pick":
        with _repo_lock(repo):
            current = _run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
            if expected_branch and current != expected_branch:
                raise RuntimeError(
                    f"Refusing cherry_pick: {repo} is on {current!r}, expected {expected_branch!r}."
                )
            dirty = _run_git(repo, ["status", "--porcelain", "--untracked-files=no"]).stdout.strip()
            if dirty:
                raise RuntimeError(
                    "Refusing cherry_pick on dirty working tree; commit or stash tracked edits first."
                )
            prev_head = _run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()
            commits_raw = _run_git(repo, ["rev-list", "--reverse", f"HEAD..{branch}"]).stdout.strip()
            commits = [c for c in commits_raw.splitlines() if c]
            if not commits:
                return {
                    "action": "cherry_pick",
                    "branch": branch,
                    "landed": True,
                    "applied_commits": [],
                    "head": prev_head,
                }
            protected = list(readonly_paths or [])
            baseline_hashes = (
                snapshot_readonly_hashes(str(repo), protected) if protected else {}
            )
            proc = _run_git(repo, [*_identity_args(repo), "cherry-pick", *commits], check=False)
            if proc.returncode != 0:
                _run_git(repo, ["cherry-pick", "--abort"], check=False)
                err = (proc.stderr or proc.stdout).strip()
                raise RuntimeError(f"cherry-pick failed for branch {branch!r}: {err}")

            if protected:
                tampered = detect_oracle_tampering(str(repo), baseline_hashes, protected)
                if tampered:
                    _run_git(repo, ["reset", "--hard", prev_head])
                    return {
                        "action": "cherry_pick",
                        "branch": branch,
                        "landed": False,
                        "reason": "oracle_tampered",
                        "oracle_tampered": tampered,
                        "applied_commits": [],
                        "head": prev_head,
                    }

            verify_exit_code: int | None = None
            verify_output = ""
            if verify_cmd:
                verify_exit_code, verify_output = _run_gate_verify_cmd(
                    repo,
                    verify_cmd,
                    timeout_seconds=verify_timeout_seconds,
                )
                if verify_exit_code != 0:
                    _run_git(repo, ["reset", "--hard", prev_head])
                    return {
                        "action": "cherry_pick",
                        "branch": branch,
                        "landed": False,
                        "reason": "verify_failed",
                        "verify_exit_code": verify_exit_code,
                        "verify_output_tail": verify_output[-4000:],
                        "applied_commits": [],
                        "head": prev_head,
                    }

            result: dict[str, Any] = {
                "action": "cherry_pick",
                "branch": branch,
                "landed": True,
                "applied_commits": commits,
                "head": _run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(),
                "target_branch": current,
            }
            if verify_cmd:
                result["verify_exit_code"] = verify_exit_code
                result["verify_output_tail"] = verify_output[-4000:]
            return result

    if action == "cleanup":
        wt_to_remove = worktree_path or _find_worktree_for_branch(repo, branch)
        if wt_to_remove:
            remove_worktree(str(repo), wt_to_remove, branch=branch, delete_branch=True)
        else:
            _run_git(repo, ["branch", "-D", branch], check=False)
        return {
            "action": "cleanup",
            "branch": branch,
            "removed_worktree": wt_to_remove,
            "deleted_branch": True,
        }

    raise ValueError(f"Unsupported action: {action!r}")
