### Hillclimb

**You own the metric and the experiment's integrity. Supervise and review. Delegate the attempts.** For sustained, iterative improvement of one measurable thing against a target. A one-off fix is Bug fix or Perf issue. This is the loop.

Core discipline: one verified change, one measurement, keep or revert. Never stack untested changes, never claim a win from code inspection (**principle-prove-it-works**), and never let an optimizing worker edit the ruler (**principle-oracle-isolation**).

1. Ground the workload and architecture before choosing the metric. Trace the target, name the realistic workload dimensions that move the result (data size, history, state, concurrency), and select a case that reproduces the symptom. Fix one metric, the direction that counts as better, and a checkable stop predicate that pairs a target with a floor on attempts so a lucky early win cannot end the run.
2. Build the measurement harness, prove its sensitivity, then freeze it (**principle-build-the-lever**). Vet it with **benchmark-checklist** before freezing it behind `readonly_paths`, and make it print its error count and work count. Once frozen, one repeatable `verify_cmd` runs both the regression gate and the metric, sampled enough to clear noise (median of N). Record the baseline metric and green gate before any change.
3. Open the decision log via **show-me-your-work** (`decision.tsv`, gitignored). Read it before each attempt.
4. Ground each hypothesis in the architecture model from step 1 so it names a specific mechanism ("fuse the two reduction passes to cut HBM traffic"), not "try optimizing something".
5. Loop, one hypothesis per iteration:
   - Delegate each isolated hypothesis via `vfork` **`run_worker`** (or fan out independent hypotheses concurrently via **`run_batch`**) with `mode="worktree"`, `model="gemini-4-neon"`, `verify_cmd`, and frozen `readonly_paths` (**principle-guard-the-context-window**, **principle-separate-before-serializing-shared-state**).
   - Accept only when `oracle_tampered` is empty, the regression gate stays green, and the metric clears noise. Inspect via `apply_worktree(action="patch")`, land via `apply_worktree(action="cherry_pick")` (one commit per accepted win), and clean up temporary branches via `apply_worktree(action="cleanup")`. Log every attempt in `decision.tsv`.
6. Push past the first plateau. On a stall or repeated rejects, run **principle-attack-the-premise** to write down and test the shared assumption, pivot hypothesis category, or re-read the source fresh before concluding the hill is climbed. Correctness and simplicity outrank the number (**principle-laziness-protocol**).
7. Stop when the predicate is met, or when remaining ideas are marginal and not worth their cost. Do not relax the predicate to meet it, and surface a genuine dead end instead of spinning.
8. Run **Opening a PR** with the accepted commits stacked in the order they landed.

**Reply:** the metric and target, baseline to final with percent delta, iterations run (kept vs reverted), each accepted win on one line, the `decision.tsv` path, and the best idea to try next if pushed further.
