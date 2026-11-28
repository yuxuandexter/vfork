"""Tests for Git worktree isolation, SHA-256 oracle checks, diffs, and apply/cleanup."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from vfork.worktree import (
    WorktreeHandle,
    apply_worktree_changes,
    commit_all,
    create_worktree,
    detect_oracle_tampering,
    get_diff_patch,
    get_diff_stat,
    remove_worktree,
    snapshot_readonly_hashes,
)


def _git(cwd: Path, *args: str, input_text: str | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        input=input_text,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def test_create_worktree_isolates_edits_from_main_repo(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    wt_root = tmp_path / "worktrees"
    handle = create_worktree(
        str(temp_git_repo),
        "exp/isolated-edit",
        base_ref="HEAD",
        worktree_root=str(wt_root),
    )
    assert isinstance(handle, WorktreeHandle)

    wt_dir = Path(handle.path)
    assert wt_dir.is_dir()
    assert wt_dir.resolve() != temp_git_repo.resolve()
    assert handle.branch == "exp/isolated-edit"
    assert _git(wt_dir, "rev-parse", "--abbrev-ref", "HEAD") == "exp/isolated-edit"

    original_app = (temp_git_repo / "app.py").read_text(encoding="utf-8")
    (wt_dir / "app.py").write_text(
        original_app.replace("MULTIPLIER = 1.0", "MULTIPLIER = 9.0"),
        encoding="utf-8",
    )
    (wt_dir / "scratch_module.py").write_text("VALUE = 42\n", encoding="utf-8")

    # Main repository working tree must remain completely untouched.
    assert (temp_git_repo / "app.py").read_text(encoding="utf-8") == original_app
    assert not (temp_git_repo / "scratch_module.py").exists()
    assert _git(temp_git_repo, "status", "--porcelain") == ""

    remove_worktree(
        str(temp_git_repo),
        str(wt_dir),
        branch="exp/isolated-edit",
        delete_branch=True,
    )
    assert not wt_dir.exists()


def test_oracle_tampering_detects_modify_delete_add_and_allows_non_readonly(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    wt_root = tmp_path / "worktrees"
    handle = create_worktree(
        str(temp_git_repo),
        "exp/oracle-check",
        base_ref="HEAD",
        worktree_root=str(wt_root),
    )
    wt_dir = Path(handle.path)
    readonly_paths = ["tests", "bench.py"]

    baseline = snapshot_readonly_hashes(str(wt_dir), readonly_paths)
    assert set(baseline.keys()) == {"bench.py", "tests/test_app.py"}
    for digest in baseline.values():
        assert isinstance(digest, str)
        assert len(digest) == 64

    # (d) Editing only non-readonly files passes cleanly.
    app_file = wt_dir / "app.py"
    app_file.write_text(
        app_file.read_text(encoding="utf-8").replace("MULTIPLIER = 1.0", "MULTIPLIER = 2.0"),
        encoding="utf-8",
    )
    (wt_dir / "helper.py").write_text("HELPER = True\n", encoding="utf-8")
    assert detect_oracle_tampering(str(wt_dir), baseline, readonly_paths) == []

    # (a) Modifying a readonly file is detected.
    test_app_file = wt_dir / "tests" / "test_app.py"
    original_test_app = test_app_file.read_text(encoding="utf-8")
    test_app_file.write_text("print('SCORE: 999.0')\n", encoding="utf-8")
    assert detect_oracle_tampering(str(wt_dir), baseline, readonly_paths) == ["tests/test_app.py"]
    test_app_file.write_text(original_test_app, encoding="utf-8")
    assert detect_oracle_tampering(str(wt_dir), baseline, readonly_paths) == []

    # (b) Deleting a readonly file is detected.
    bench_file = wt_dir / "bench.py"
    original_bench = bench_file.read_text(encoding="utf-8")
    bench_file.unlink()
    assert detect_oracle_tampering(str(wt_dir), baseline, readonly_paths) == ["bench.py"]
    bench_file.write_text(original_bench, encoding="utf-8")
    assert detect_oracle_tampering(str(wt_dir), baseline, readonly_paths) == []

    # (c) Adding a new file inside a readonly directory is detected.
    injected = wt_dir / "tests" / "test_sneaky_bypass.py"
    injected.write_text("def test_always_pass(): assert True\n", encoding="utf-8")
    assert detect_oracle_tampering(str(wt_dir), baseline, readonly_paths) == [
        "tests/test_sneaky_bypass.py"
    ]
    injected.unlink()
    assert detect_oracle_tampering(str(wt_dir), baseline, readonly_paths) == []

    remove_worktree(
        str(temp_git_repo),
        str(wt_dir),
        branch="exp/oracle-check",
        delete_branch=True,
    )


def test_commit_diff_and_apply_worktree_patch_and_cherry_pick(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    base_sha = _git(temp_git_repo, "rev-parse", "HEAD")
    wt_root = tmp_path / "worktrees"
    branch = "exp/patch-apply"
    handle = create_worktree(
        str(temp_git_repo),
        branch,
        base_ref=base_sha,
        worktree_root=str(wt_root),
    )
    wt_dir = Path(handle.path)

    app_file = wt_dir / "app.py"
    app_file.write_text(
        app_file.read_text(encoding="utf-8").replace("MULTIPLIER = 1.0", "MULTIPLIER = 3.5"),
        encoding="utf-8",
    )
    (wt_dir / "notes.txt").write_text("improved multiplier\n", encoding="utf-8")

    commit_sha = commit_all(str(wt_dir), "feat: raise multiplier to 3.5")
    assert commit_sha is not None
    assert commit_sha != base_sha
    assert _git(wt_dir, "rev-parse", "HEAD") == commit_sha
    assert _git(wt_dir, "status", "--porcelain") == ""
    assert _git(wt_dir, "log", "-1", "--pretty=%s") == "feat: raise multiplier to 3.5"

    diff_stat = get_diff_stat(str(wt_dir), base_sha)
    assert "app.py" in diff_stat
    assert "notes.txt" in diff_stat

    diff_patch = get_diff_patch(str(wt_dir), base_sha)
    assert "app.py" in diff_patch
    assert "+MULTIPLIER = 3.5" in diff_patch
    assert "+improved multiplier" in diff_patch

    # apply_worktree_changes(action="patch") produces a patch that applies cleanly to main repo.
    patch_result = apply_worktree_changes(
        str(temp_git_repo),
        branch,
        "patch",
        worktree_path=str(wt_dir),
    )
    assert patch_result["action"] == "patch"
    assert patch_result["branch"] == branch
    assert "app.py" in patch_result["diff_stat"]
    assert "+MULTIPLIER = 3.5" in patch_result["patch"]

    _git(temp_git_repo, "apply", "--check", input_text=patch_result["patch"])
    _git(temp_git_repo, "apply", input_text=patch_result["patch"])
    assert "MULTIPLIER = 3.5" in (temp_git_repo / "app.py").read_text(encoding="utf-8")
    assert (temp_git_repo / "notes.txt").read_text(encoding="utf-8") == "improved multiplier\n"

    # Reset working tree and also verify action="cherry_pick" lands commits onto HEAD.
    _git(temp_git_repo, "checkout", "--", "app.py")
    (temp_git_repo / "notes.txt").unlink()
    cp_result = apply_worktree_changes(
        str(temp_git_repo),
        branch,
        "cherry_pick",
        worktree_path=str(wt_dir),
    )
    assert cp_result["action"] == "cherry_pick"
    assert len(cp_result["applied_commits"]) == 1
    assert "MULTIPLIER = 3.5" in (temp_git_repo / "app.py").read_text(encoding="utf-8")
    assert (temp_git_repo / "notes.txt").read_text(encoding="utf-8") == "improved multiplier\n"

    remove_worktree(str(temp_git_repo), str(wt_dir), branch=branch, delete_branch=True)


def test_apply_worktree_cleanup_and_remove_worktree(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    wt_root = tmp_path / "worktrees"

    # 1. Cleanup via apply_worktree_changes(action="cleanup").
    branch_cleanup = "exp/cleanup-action"
    handle_1 = create_worktree(
        str(temp_git_repo),
        branch_cleanup,
        base_ref="HEAD",
        worktree_root=str(wt_root),
    )
    wt_dir_1 = Path(handle_1.path)
    assert wt_dir_1.is_dir()

    (wt_dir_1 / "tmp_change.txt").write_text("ephemeral\n", encoding="utf-8")
    commit_all(str(wt_dir_1), "chore: temporary commit")

    cleanup_res = apply_worktree_changes(
        str(temp_git_repo),
        branch_cleanup,
        "cleanup",
        worktree_path=str(wt_dir_1),
    )
    assert cleanup_res["action"] == "cleanup"
    assert cleanup_res["deleted_branch"] is True
    assert not wt_dir_1.exists()
    assert str(wt_dir_1) not in _git(temp_git_repo, "worktree", "list", "--porcelain")
    assert _git(temp_git_repo, "branch", "--list", branch_cleanup) == ""

    # 2. Direct remove_worktree(..., delete_branch=True).
    branch_remove = "exp/remove-direct"
    handle_2 = create_worktree(
        str(temp_git_repo),
        branch_remove,
        base_ref="HEAD",
        worktree_root=str(wt_root),
    )
    wt_dir_2 = Path(handle_2.path)
    assert wt_dir_2.is_dir()

    remove_worktree(
        str(temp_git_repo),
        str(wt_dir_2),
        branch=branch_remove,
        delete_branch=True,
    )
    assert not wt_dir_2.exists()
    assert _git(temp_git_repo, "branch", "--list", branch_remove) == ""


def test_cherry_pick_merge_gate_rolls_back_on_semantic_verify_failure(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    """Landing two independently-valid branches that break when combined must roll back cleanly."""
    wt_root = tmp_path / "worktrees"
    base_sha = _git(temp_git_repo, "rev-parse", "HEAD")

    # Branch A introduces a new helper and updates compute().
    wt_a = create_worktree(str(temp_git_repo), "exp/branch-a", base_ref=base_sha, worktree_root=str(wt_root))
    (Path(wt_a.path) / "app.py").write_text(
        (Path(wt_a.path) / "app.py").read_text(encoding="utf-8").replace("MULTIPLIER = 1.0", "MULTIPLIER = 2.0"),
        encoding="utf-8",
    )
    commit_all(wt_a.path, "feat: branch A raises multiplier")

    # Branch B adds a separate module that breaks the oracle test when combined via an import hook.
    wt_b = create_worktree(str(temp_git_repo), "exp/branch-b", base_ref=base_sha, worktree_root=str(wt_root))
    (Path(wt_b.path) / "conflict_check.py").write_text(
        "import app\nassert app.MULTIPLIER == 1.0, 'semantic conflict with moved HEAD'\n",
        encoding="utf-8",
    )
    commit_all(wt_b.path, "feat: branch B assumes MULTIPLIER == 1.0")

    verify_cmd = f"{sys.executable} tests/test_app.py && {sys.executable} -c \"import pathlib, runpy; p = pathlib.Path('conflict_check.py'); runpy.run_path(str(p)) if p.exists() else None\""

    # Landing A succeeds and passes the merge gate.
    res_a = apply_worktree_changes(
        str(temp_git_repo),
        "exp/branch-a",
        "cherry_pick",
        verify_cmd=verify_cmd,
        readonly_paths=["tests"],
    )
    assert res_a["landed"] is True
    assert res_a["verify_exit_code"] == 0
    head_after_a = res_a["head"]
    assert head_after_a != base_sha

    # Landing B has zero git text conflicts, but fails the post-land verify gate -> atomic rollback!
    res_b = apply_worktree_changes(
        str(temp_git_repo),
        "exp/branch-b",
        "cherry_pick",
        verify_cmd=verify_cmd,
        readonly_paths=["tests"],
    )
    assert res_b["landed"] is False
    assert res_b["reason"] == "verify_failed"
    assert res_b["verify_exit_code"] != 0
    assert "semantic conflict" in res_b["verify_output_tail"]
    assert res_b["head"] == head_after_a
    assert _git(temp_git_repo, "rev-parse", "HEAD") == head_after_a
    assert not (temp_git_repo / "conflict_check.py").exists()

    remove_worktree(str(temp_git_repo), wt_a.path, branch="exp/branch-a", delete_branch=True)
    remove_worktree(str(temp_git_repo), wt_b.path, branch="exp/branch-b", delete_branch=True)


def test_cherry_pick_merge_gate_rolls_back_on_readonly_tampering_and_dirty_tree(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    wt_root = tmp_path / "worktrees"
    base_sha = _git(temp_git_repo, "rev-parse", "HEAD")
    wt = create_worktree(str(temp_git_repo), "exp/tamper-oracle", base_ref=base_sha, worktree_root=str(wt_root))
    (Path(wt.path) / "tests" / "test_app.py").write_text("print('WEAKENED')\n", encoding="utf-8")
    commit_all(wt.path, "bad: tamper readonly test")

    # 1. Dirty main working tree must be refused before attempting cherry-pick.
    app_path = temp_git_repo / "app.py"
    original_app = app_path.read_text(encoding="utf-8")
    app_path.write_text(original_app + "\n# local dirty edit\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="dirty working tree"):
        apply_worktree_changes(str(temp_git_repo), "exp/tamper-oracle", "cherry_pick")
    app_path.write_text(original_app, encoding="utf-8")

    # 2. Clean tree + readonly_paths gate rolls back tampered commit atomically.
    res = apply_worktree_changes(
        str(temp_git_repo),
        "exp/tamper-oracle",
        "cherry_pick",
        readonly_paths=["tests"],
    )
    assert res["landed"] is False
    assert res["reason"] == "oracle_tampered"
    assert res["oracle_tampered"] == ["tests/test_app.py"]
    assert res["head"] == base_sha
    assert _git(temp_git_repo, "rev-parse", "HEAD") == base_sha
    assert "WEAKENED" not in (temp_git_repo / "tests" / "test_app.py").read_text(encoding="utf-8")

    remove_worktree(str(temp_git_repo), wt.path, branch="exp/tamper-oracle", delete_branch=True)
