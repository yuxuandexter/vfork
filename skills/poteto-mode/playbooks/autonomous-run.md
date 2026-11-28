### Autonomous run

**You own the exit condition. Define done, then drive to it without stopping.**

1. State the exit condition as a checkable predicate before the first iteration (tests green, repro fixed, metric threshold crossed, all N units verified).
2. Pick the wake mechanism: `schedule` in Antigravity, `/loop` in Claude Code, or async `vfork` jobs polled with `job_status` (zero LLM cost). An event to watch (CI, long benchmark, batch job) gets a watcher or `job_status` poll with a long heartbeat fallback. No event gets a fixed-interval heartbeat sized to when the result is worth re-checking.
3. Each iteration makes the smallest change the evidence justifies via an isolated worker (`run_worker` or `run_batch`), verifies it against the predicate and frozen `readonly_paths` (**principle-oracle-isolation**), lands via `apply_worktree` if it advanced, and discards changes that did not help. Belt-and-suspenders that "might help" gets reverted, not left to ride.
   Sequence the work via **principle-sequence-verifiable-units**, verifying each unit before the next instead of batching checks at the end.
4. Mid-run discoveries that support the goal are yours. Address related bugs, flaky verifiers, tooling failures, and fixable drift yourself via `poteto-mode`. Do not park reversible work for the human or block on questions (**principle-never-block-on-the-human**). Surface only irreversible actions, genuine product or preference calls no experiment can settle, or a real dead end. Keep the predicate as the main drive, and return to it after each side fix.
5. Checkpoint every iteration via **show-me-your-work**, one row for what changed and whether the predicate moved.
6. Stop when the predicate is met. A plateau is not a stop: apply **principle-attack-the-premise** to test the shared assumption and push past it. Surface a genuine dead end rather than spinning, and never relax the predicate to declare victory.

**Reply:** the exit condition, iterations run, what landed, what was discarded, final predicate state.
