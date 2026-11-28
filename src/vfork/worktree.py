"""Git worktree lifecycle, oracle SHA-256 tamper detection, and branch application."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

DEFAULT_WORKTREE_BASE = Path.home() / ".cache" / "vfork" / "worktrees"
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
_GIT_IDENTITY_ARGS = [
    "-c",
    "user.name=vfork",
    "-c",
    "user.email=vfork@local",
]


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
        else DEFAULT_WORKTREE_BASE / _repo_slug(repo)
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
    _run_git(wt, [*_GIT_IDENTITY_ARGS, "commit", "-m", message])
    return _run_git(wt, ["rev-parse", "HEAD"]).stdout.strip()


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


def apply_worktree_changes(
    repo_path: str,
    branch: str,
    action: Literal["patch", "cherry_pick", "cleanup"],
    worktree_path: str | None = None,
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
        commits_raw = _run_git(repo, ["rev-list", "--reverse", f"HEAD..{branch}"]).stdout.strip()
        commits = [c for c in commits_raw.splitlines() if c]
        if not commits:
            return {
                "action": "cherry_pick",
                "branch": branch,
                "applied_commits": [],
                "head": _run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(),
            }
        proc = _run_git(repo, [*_GIT_IDENTITY_ARGS, "cherry-pick", *commits], check=False)
        if proc.returncode != 0:
            _run_git(repo, ["cherry-pick", "--abort"], check=False)
            err = (proc.stderr or proc.stdout).strip()
            raise RuntimeError(f"cherry-pick failed for branch {branch!r}: {err}")
        return {
            "action": "cherry_pick",
            "branch": branch,
            "applied_commits": commits,
            "head": _run_git(repo, ["rev-parse", "HEAD"]).stdout.strip(),
        }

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
