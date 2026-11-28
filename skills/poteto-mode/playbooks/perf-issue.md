### Perf issue

**You own the measurement story. Plan, review, verify the numbers.** Tie every fix to a measurement, do not read source instead of measuring.

1. Capture a baseline trace on the real workload. Vet the baseline, and each later number, with the **benchmark-checklist** skill and **principle-explain-the-number**.
2. Trace the code to ground hypotheses. Do not claim a perf ceiling without running it first.
   Try the performance mantras in order, cheapest first:
   1. Do not do it. Stop work whose result nothing uses rather than cheapening it.
   2. Do it, but do not do it again.
   3. Do it less.
   4. Do it later.
   5. Do it when they are not looking.
   6. Do it concurrently.
   7. Do it cheaper.

   When an earlier mantra meets the target, stop.
3. Plan the fix from the trace. If it crosses a function boundary, run **architect** first. Delegate implementation via `run_worker` (`model="gemini-4-neon"`, `effort="high"`, `mode="worktree"`, `readonly_paths` locking the benchmark harness and tests). Review the diff via `apply_worktree(action="patch")`, land via `apply_worktree(action="cherry_pick")`, clean up via `apply_worktree(action="cleanup")`, and capture a post-fix trace.
   Apply **principle-sequence-verifiable-units**, verifying each attempt before trying the next.
4. Parse and compare the artifacts (JSON to sqlite, diff). "Inconclusive" or wrong-surface is not a pass. Flag it.
5. Cite the measurement in the PR.
6. Run **Opening a PR**.

For sustained improvement against a metric rather than a one-off fix, use the Hillclimb playbook (`playbooks/hillclimb.md`).

**Reply:** baseline number, post-fix number, delta, artifact path.
