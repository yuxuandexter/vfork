### Bug fix

**You own this task. Plan, review, verify.** Delegate investigation and the fix to `vfork` workers, stay in the lead. Match model and effort per the Subagents section.

Be scientific. Every shipped line traces to runtime evidence. Belt-and-suspenders that "might help" is a hypothesis, not a fix. It does not ship. When evidence refutes a hypothesis, revert what it motivated. The smallest change the evidence justifies ships, nothing more.

1. Reproduce the defect yourself on the real target (binary, service, CLI, or failing test). Ask the user only with a stated, specific reason your environment cannot reach the target, and only after driving it as far as it goes. If it does not reproduce directly, synthesize the trigger, tighten conditions, or instrument until it fires.
2. Binary-search the cause. Form candidate hypotheses, then rule them out until one survives. Seed them with a read-only trace (`run_worker`, `model="gemini-4-hydrogen"`, `mode="readonly"`) and the **why** skill for regression history. Each pass, take the split that cuts the most remaining problem space, get runtime evidence, eliminate. When program state is unclear, add instrumentation or logging and read it as the code runs. If two fixes sharing one premise fail the same check, apply **principle-attack-the-premise** before another attempt. Confirm the surviving *mechanism* with runtime evidence before step 3.
3. Plan the fix. If it crosses a function boundary, run **architect** first. Delegate implementation via `run_worker` (`model="gemini-4-neon"`, `effort="high"` or `"xhigh"` for subtle bugs, `mode="worktree"`, with `verify_cmd` set to the repro command and `readonly_paths` locking existing oracle tests per **principle-oracle-isolation**).
4. Review the worker diff via `apply_worktree(action="patch")`, land commits via `apply_worktree(action="cherry_pick")`, clean up via `apply_worktree(action="cleanup")`, and verify on the same real surface. The original repro now passes. "Inconclusive" or wrong-surface is not a pass. Flag it. Unit tests show branch behavior, not bug absence.
5. Stage commits so the failing repro lands before the fix in git history when the bug has a cheap local test path. This is the canonical **principle-sequence-verifiable-units** cadence: the failing test first and the fix on top.
6. Run **Opening a PR**.

**Reply:** what was broken, root cause, fix, how you verified. Paste failing-then-passing repro output verbatim.
