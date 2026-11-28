### Feature

**You own the design. Plan, review, verify.** Delegate implementation. Stay in the lead.

1. Trace the affected subsystem (use `run_worker` with `model="gemini-4-hydrogen"`, `mode="readonly"` for large trees).
2. Run **architect** for the shape.
3. Write the throughput checkpoint as four todo items. A dimension that genuinely does not apply (single file, no fan-out) keeps its item with `n/a: <reason>` rather than being dropped:
   - **Blocking first steps.** Gates run before fan-out.
   - **Independent workstreams.** Disjoint files, services, or layers parallelize. Shared writes serialize.
   - **Shared mutable state.** Default to splitting the target (**principle-separate-before-serializing-shared-state**). Serialize only for real invariants.
   - **Smallest safe decomposition.** If one worker is best, name why.
4. Delegate implementation via `vfork` `run_worker` (`model="gemini-4-neon"`, `effort="high"`, `mode="worktree"`, or `run_batch` for disjoint slices) with a specific scope: file paths, named data shape and organizing structure per **principle-model-the-domain** (state machine over scattered booleans, table/registry over branching, typed model over repeated shape assumptions), `verify_cmd`, and `readonly_paths` for frozen tests. When the implementation admits multiple valid shapes (error handling, abstraction layer, test structure), delegate via the **arena** skill instead so runners surface alternatives and a cross-judge guards the pick. Mandatory: no skip-with-reason escape, and Laziness Protocol does not override review separation. Inspect diffs via `apply_worktree(action="patch")`, land chosen worktrees via `apply_worktree(action="cherry_pick")`, and remove temporary branches via `apply_worktree(action="cleanup")`.
5. Verify on the real target surface. "Inconclusive" or wrong-surface is not a pass. Flag it.
6. Rebase into small, ordered commits. Stack follow-ups. Use **principle-sequence-verifiable-units**, building, verifying, and committing each small unit before the next.
7. If the design is contested, run **interrogate** before shipping.
8. Run **Opening a PR**.

Code-coupled work (one feature, one migration) goes to a single owner with the checkpoint inline. Parent-level fan-out is for slices that produce independent artifacts (audits, cross-subsystem investigations, competing experiments). Rewrite the checkpoint at phase boundaries. Spawn a fresh worker rather than chaining interrupts.

**Reply:** what you built, what you chose and why, the throughput checkpoint, open decisions. Tables for design alternatives.
