### Worktree cleanup

1. Snapshot and audit. Record `df -h /`, then run `scripts/worktree-audit.sh [-b <pr-base-ref>] [repo-path]` (**principle-build-the-lever**). Without `-b` it checks `MERGED` against `origin/HEAD`, so pass `-b origin/<branch>` when PRs target another branch. It reads paths from `git worktree list`, never hand-typed (**principle-encode-lessons-in-structure**). It classifies each worktree by size, age, merge state, uncommitted work, PR state, and the newest chat that touched it, then suggests a bucket.
2. Check active jobs first. For worktrees managed by `vfork`, inspect live jobs with `job_status` and clean completed temporary branches with `apply_worktree(action="cleanup")`.
3. The bucket is advice, not permission. Active chats and active jobs are the real artifact (**principle-prove-it-works**). Cross-check every `verify-recent-chat` row before deleting: delegate transcript scans to `run_worker` (`model="gemini-4-hydrogen"`, `mode="readonly"`) per **principle-guard-the-context-window**.
4. Pause on irreversible loss. `wip:N` is N tracked uncommitted edits. Show the diff and get a decision first, since removing a clean worktree is recoverable from its branch while uncommitted work is gone. `scratch:N` is untracked throwaway, safe to drop, but name the files. Per Autonomy, clean and merged and not-in-use proceeds; `wip` and in-use pause.
5. Prune the confirmed set. Per path, `git worktree remove --force <path>`. If the directory survives on ignored build artifacts, `rm -rf` it, then `git worktree prune`. Branch refs survive, so no commits are lost. Confirm with `df -h /` and re-list.
6. Reclaim stale caches when needed (old `vfork` job artifacts, build directories, or package caches like `uv`, `pip`, `cargo`, `brew`), touching only caches the user has not asked to keep.

This is the one playbook that deletes user state with no code review to catch a slip, so the gates above are the review.

**Reply:** `df -h /` before and after with space reclaimed, the worktrees pruned, and a one-line reason for each held back (in-use by which chat/job, or uncommitted work).
